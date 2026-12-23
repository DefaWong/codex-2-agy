"""Read Antigravity's local SQLite/Protobuf history without opening any writer.

The step table is authoritative. Only join transcript data by explicit step
index, for model names and for fields removed by AGY's CLEARED operation.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import re
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID

from codex_2_agy.agy_proto import (
    OUTSIDE_OF_PROJECT_ID, ToolCallSpec, UsageStats, parse_annotations_pbtxt,
)
from codex_2_agy.protobuf_wire import decode_fields

# CortexStep.step -> body field number, including native CHECKPOINT (23).
_BODY = {14: 19, 15: 20, 17: 24, 23: 30, 101: 114, 132: 140}


def one(buf: bytes, n: int, default=b""):
    return next((v for k, _, v in decode_fields(buf) if k == n), default)


def many(buf: bytes, n: int) -> list:
    return [v for k, _, v in decode_fields(buf) if k == n]


def string(buf: bytes, n: int) -> str:
    return one(buf, n).decode("utf-8")


def _timestamp(buf: bytes) -> int | None:
    if not buf:
        return None
    sec, ns = one(buf, 1, 0), one(buf, 2, 0)
    if not 0 <= ns < 1_000_000_000 or not 0 < sec < 253402300800:
        raise ValueError("Invalid Antigravity protobuf timestamp")
    return sec * 1_000_000_000 + ns


def _sql_time(value: str) -> int | None:
    if not value or value.startswith("0001-01-01"):
        return None
    # Python datetime only carries microseconds. Parse GORM's fractional
    # seconds separately so a DB timestamp can be checked against raw protobuf.
    match = re.fullmatch(r"(.{19})(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)?", value)
    if not match:
        raise ValueError("Invalid Antigravity SQLite timestamp")
    whole, fraction, zone = match.groups()
    dt = datetime.fromisoformat(whole + (zone or "Z").replace("Z", "+00:00"))
    nanos = int((fraction or "").ljust(9, "0"))
    return calendar.timegm(dt.utctimetuple()) * 1_000_000_000 + nanos


def _local_path(uri: str) -> Path:
    parsed = urlsplit(uri)
    if parsed.scheme not in ("", "file") or parsed.netloc not in ("", "localhost"):
        raise ValueError("Expected a local Antigravity file URI")
    path = Path(unquote(parsed.path, errors="strict"))
    if not path.is_absolute() or ".." in path.parts or parsed.query or parsed.fragment:
        raise ValueError("Unsafe Antigravity file URI")
    return path


def _stamp(p: Path):
    try:
        s = p.lstat()
    except FileNotFoundError:
        return None
    if not (stat.S_ISREG(s.st_mode) or stat.S_ISDIR(s.st_mode)):
        raise ValueError(f"Unsafe source path: {p}")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


@dataclass
class _Source:
    stamps: dict[Path, tuple | None] = field(default_factory=dict)

    def track(self, path: Path, *, required: bool = True):
        stamp = _stamp(path)
        if stamp is None and required:
            raise ValueError(f"Missing Antigravity source: {path}")
        if self.stamps.setdefault(path, stamp) != stamp:
            raise ValueError(f"Antigravity source changed: {path}")
        return stamp

    @contextmanager
    def database(self, path: Path):
        self.track(path)
        # immutable=1 ignores WAL. Check first, then again at the commit barrier.
        for suffix in ("-wal", "-journal"):
            journal = self.track(Path(str(path) + suffix), required=False)
            if journal and journal[2]:
                raise ValueError(f"Nonempty {suffix} for {path.name}. Quit Antigravity and retry.")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only=ON")
            con.execute("PRAGMA trusted_schema=OFF")
            yield con
        self.track(path)

    def asset(self, uri: str, roots: tuple[Path, ...]) -> Path:
        path = _local_path(uri)
        root = next((r for r in roots if path.is_relative_to(r)), None)
        if root is None or path.resolve() != path:
            raise ValueError(f"Unexpected file outside Antigravity conversation: {path}")
        self.track(path)
        if not path.is_file():
            raise ValueError(f"Expected regular Antigravity asset: {path}")
        return path


@dataclass
class Media:
    path: Path | None
    data: bytes
    mime_type: str
    display_name: str
    uri: str


@dataclass(frozen=True)
class ArtifactComment:
    uri: str
    path: Path
    approved: bool
    comment: str


@dataclass
class Step:
    idx: int
    step_type: int
    status: int
    created_ns: int
    started_ns: int | None
    completed_ns: int | None
    text: str = ""
    thinking: str = ""
    error: str = ""
    media: list[Media] = field(default_factory=list)
    links: dict[str, Path] = field(default_factory=dict)
    calls: list[ToolCallSpec] = field(default_factory=list)
    call: ToolCallSpec | None = None
    child_id: str = ""
    tool_type: str = ""
    tool_payload: bytes = b""
    output_path: Path | None = None
    output_preview: str = ""
    model: str = ""
    usage: UsageStats = field(default_factory=UsageStats)
    payload: bytes = field(default=b"", repr=False)
    metadata: bytes = field(default=b"", repr=False)
    artifact_comments: list[ArtifactComment] = field(default_factory=list)
    missing_result_ids: set[str] = field(default_factory=set)
    recovery: str = ""


def _call(buf: bytes) -> ToolCallSpec:
    spec = ToolCallSpec(string(buf, 1), string(buf, 2), string(buf, 3))
    if not spec.id or not spec.name or not spec.arguments_json:
        raise ValueError("Incomplete Antigravity tool call")
    return spec


def _media(buf: bytes, asset) -> Media:
    uri, data = string(buf, 5), one(buf, 2)
    if not uri and not data:
        raise ValueError("Antigravity media has no source data")
    return Media(asset(uri) if uri else None, data, string(buf, 1), string(buf, 9), uri)


def _artifact_comment(buf: bytes, asset) -> ArtifactComment:
    # Only whole-document comments and explicit approvals have a known
    # representation. A range selection must never become a file approval.
    tags = [n for n, _, _ in decode_fields(buf)]
    if len(tags) != len(set(tags)) or set(tags) - {1, 4, 5, 7}:
        raise ValueError("Ambiguous Antigravity artifact comment")
    uri, comment, status = string(buf, 1), string(buf, 4), one(buf, 7, 0)
    if not uri or one(buf, 5, None) != b"" or status not in (0, 1) or (not status and not comment):
        raise ValueError("Unsupported Antigravity artifact comment or approval")
    return ArtifactComment(uri, asset(uri), status == 1, comment)


def _decode(row: sqlite3.Row, asset, model: str, record=None) -> Step:
    idx, ty, status = row["idx"], row["step_type"], row["status"]
    payload, meta = row["step_payload"], row["metadata"]
    cleared = status == 5
    if ty not in _BODY or row["step_format"] != 0 or status not in (3, 4, 5, 6, 7):
        raise ValueError(f"Unsupported or in-progress Antigravity step {idx}: {ty}/{status}")
    msg = {n: v for n, _, v in decode_fields(payload)}
    if ((msg.get(1), msg.get(4), msg.get(5)) != (ty, status, meta)
            or (not cleared and _BODY[ty] not in msg)):
        raise ValueError(f"Step {idx} does not match its SQLite row")
    body = msg.get(_BODY[ty], b"")
    created = _timestamp(one(meta, 1))
    if created is None:
        raise ValueError(f"Missing step creation time at {idx}")
    # Metadata 6/7 are viewable_at/finished_generating_at. Lifecycle uses 32/8.
    step = Step(idx, ty, status, created, _timestamp(one(meta, 32)), _timestamp(one(meta, 8)),
                payload=payload, metadata=meta, model=model)
    err = one(body, 3) if ty == 17 else msg.get(31, b"")
    step.error = string(err, 3) or string(err, 2) or string(err, 1)
    if ty == 14:
        step.text = string(body, 2)
        step.media = [_media(m, asset) for m in many(body, 9)]
        step.artifact_comments = [_artifact_comment(a, asset) for a in many(body, 7)]
    elif ty == 15:
        step.text = string(body, 8) or string(body, 1)
        step.thinking = string(body, 3)
        if not cleared:
            step.calls = [_call(c) for c in many(body, 7)]
        step.media = [_media(m, asset) for m in many(body, 20)]
        usage = one(meta, 9)
        step.usage = UsageStats(
            input_tokens=one(usage, 2, 0), output_tokens=one(usage, 3, 0),
            cache_read_tokens=one(usage, 5, 0), cache_write_tokens=one(usage, 4, 0),
            thinking_output_tokens=one(usage, 9, 0), response_output_tokens=one(usage, 10, 0),
            message_id=string(usage, 7), response_id=string(usage, 11),
        )
    elif ty == 17:
        step.text = step.error
    elif ty == 23:
        step.text = string(body, 5)
    elif ty == 101:
        step.text = string(body, 1)
        step.media = [_media(m, asset) for m in many(body, 6)]
    elif ty == 132:
        result = one(body, 2)
        if cleared:
            # A display card and detached logs do not establish a complete
            # tool pair. Only copy ordinary, directly readable results.
            call = one(meta, 4)
            if (not all(one(call, n) for n in (1, 2, 3))
                    or not any(one(result, n) for n in (1, 4, 7))
                    or not record or record.get("status") != "DONE"):
                step.recovery = "skipped"
                return step
            step.status = 3
        step.call = _call(one(meta, 4))
        step.output_preview = string(result, 1)
        step.text = step.output_preview
        uri = string(result, 7)
        if uri:
            step.output_path = asset(uri)
            # Explicit decode preserves CRLF, embedded NULs and trailing bytes.
            step.text = step.output_path.read_bytes().decode("utf-8")
        step.media = [_media(m, asset) for m in many(result, 4)]
        typed = one(result, 6)
        step.tool_type = string(typed, 1).rsplit(".", 1)[-1]
        step.tool_payload = one(typed, 2)
        if step.tool_type == "InvokeSubagent":
            step.child_id = string(one(step.tool_payload, 2), 1)
    if cleared:
        _cleared_message(step, body, record, asset)
    return step


def _cleared_message(step: Step, body: bytes, record, asset):
    """Keep readable messages. Never reconstruct commands from display fragments."""
    ty = step.step_type
    step.recovery = "database"
    if ty == 17:
        step.recovery = "database_error" if step.error else "skipped"
    elif ty == 101 and not step.text and not step.media:
        step.recovery = "skipped"
    if ty not in (14, 15, 23, 132):
        return
    if record:
        expected = {14: "USER_INPUT", 15: "PLANNER_RESPONSE", 23: "CHECKPOINT", 132: "GENERIC"}
        created = _sql_time(record.get("created_at"))
        if (record.get("type") != expected[ty] or not created
                or created // 10**9 != step.created_ns // 10**9):
            raise ValueError("Cleared transcript type or time mismatch")
    content = (record or {}).get("content") or ""
    if ty == 14:
        items = many(body, 3)
        text = string(items[0], 1) if len(items) == 1 else step.text
        if (not text or (step.text and step.text != text)
                or (content and f"<USER_REQUEST>\n{text}\n</USER_REQUEST>" not in content)):
            raise ValueError("Ambiguous cleared user input")
        step.text = text
        if not step.media:
            for m in (record or {}).get("media") or []:
                uri = m.get("uri")
                if not uri:
                    raise ValueError("Missing cleared user attachment")
                path = asset(uri)
                step.media.append(Media(path, b"", m.get("mime_type") or "", path.name, uri))
    elif ty == 15:
        if step.text and content and step.text != content:
            raise ValueError("Conflicting cleared reply")
        if not step.text and content:
            step.text, step.recovery = content, "transcript"
    elif ty == 23 and not step.text:
        if content.count("<summary>") != 1 or content.count("</summary>") != 1:
            raise ValueError("Ambiguous cleared checkpoint")
        start, end = content.index("<summary>"), content.index("</summary>")
        if end <= start + len("<summary>"):
            raise ValueError("Invalid cleared checkpoint")
        step.text = content[start:end + len("</summary>")]
        step.recovery = "checkpoint_summary"


def _cleared_calls(steps, records):
    # A single group may end in intact tool results outside the cleared prefix.
    # Each such result has the original call ID, name and full arguments.
    for planner in steps:
        if planner.step_type != 15 or not planner.recovery:
            continue
        calls = records.get(planner.idx, {}).get("tool_calls")
        if calls is None:
            calls = []
        elif not isinstance(calls, list):
            raise ValueError("Invalid cleared transcript tool calls")
        for i in range(planner.idx + 1, len(steps)):
            result = steps[i]
            if result.step_type != 132:
                break
            if result.call:
                pos = i - planner.idx - 1
                if pos < len(calls):
                    if calls[pos].get("name") != result.call.name:
                        raise ValueError("Cleared tool identity mismatch")
                    if calls[pos].get("args") != json.loads(result.call.arguments_json):
                        raise ValueError("Cleared tool arguments disagree with database")
                planner.calls.append(result.call)
        if not planner.text and not planner.calls:
            planner.recovery = "skipped"


@dataclass
class Project:
    id: str
    name: str
    roots: list[str]
    path: Path
    created_ns: int
    updated_ns: int


@dataclass
class Conversation:
    id: str
    parent_id: str
    project_id: str
    title: str
    preview: str
    created_ns: int
    updated_ns: int
    recency_ns: int
    step_count: int
    archived: bool
    pinned: bool
    db_path: Path
    brain_dir: Path
    annotation_path: Path
    agent_name: str
    cwd: str
    root_id: str = ""
    depth: int = 0
    agent_prompt: str = ""
    agent_role: str = ""
    git_branch: str = ""
    git_origin: str = ""
    termination: int = 0
    _source: _Source = field(default_factory=_Source, repr=False)
    _children: set[str] = field(default_factory=set, repr=False)
    _assets: set[Path] | None = field(default=None, repr=False)
    _step_hash: str = field(default="", repr=False)

    @property
    def transcript(self) -> Path:
        return self.brain_dir / ".system_generated/logs/transcript_full.jsonl"

    def _transcript_fields(self, cleared: set[int]) -> tuple[dict[int, str], dict[int, dict]]:
        models, records = {}, {}
        if self._source.track(self.transcript, required=False):
            if self.transcript.resolve() != self.transcript:
                raise ValueError(f"Unsafe transcript for {self.id}")
            with self.transcript.open("rb") as f:
                for line in f:
                    entry = json.loads(line)
                    if entry.get("step_index") in cleared:
                        idx = entry["step_index"]
                        if type(idx) is not int or idx in records:
                            raise ValueError(f"Ambiguous cleared transcript index at {self.id}/{idx}")
                        records[idx] = entry
                    if entry.get("model") and entry.get("type") == "PLANNER_RESPONSE":
                        idx = entry["step_index"]
                        if idx in models:
                            raise ValueError(f"Repeated transcript model at {self.id}/{idx}")
                        models[idx] = entry["model"]
        return models, records

    def steps(self) -> list[Step]:
        """Read a single trajectory. Never cache the entire corpus in memory."""
        if not all(str(UUID(cid)) == cid for cid in (self.id, self.parent_id, self.root_id) if cid):
            raise ValueError("Invalid Antigravity trajectory path identifier")
        roots = tuple(self.brain_dir.parent / cid for cid in
                      {self.id, self.root_id, self.parent_id} if cid)
        assets = set()

        def asset(uri: str) -> Path:
            path = self._source.asset(uri, roots)
            assets.add(path)
            return path

        digest = hashlib.sha256()
        steps: list[Step] = []
        pending: dict[str, ToolCallSpec] = {}
        seen: set[str] = set()
        children: set[str] = set()
        last_user = None
        with self._source.database(self.db_path) as con:
            if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError(f"Damaged Antigravity database: {self.id}")
            cleared = {r[0] for r in con.execute("SELECT idx FROM steps WHERE status=5")}
            models, records = self._transcript_fields(cleared)
            if cleared:
                digest.update(hashlib.sha256(json.dumps(records, sort_keys=True, allow_nan=False).encode()).digest())
            for row in con.execute("SELECT * FROM steps ORDER BY idx"):
                idx = len(steps)
                if row["idx"] != idx:
                    raise ValueError(f"Missing step at {self.id}/{idx}")
                try:
                    step = _decode(row, asset, models.pop(idx, "") if row["step_type"] == 15 else "", records.get(idx))
                except (IndexError, TypeError, AttributeError, UnicodeError, ValueError) as exc:
                    raise ValueError(f"Invalid Antigravity step at {self.id}/{idx}: {exc}") from exc
                if step.step_type == 14:
                    last_user = step.created_ns
                elif step.step_type == 15:
                    # The desktop projection can relocate links to local artifacts.
                    # Preserve the original URI, including any #L42 line reference.
                    for link in re.findall(r"\]\(([^)]+)\)", step.text):
                        if not link.startswith(("file://", "/")):
                            continue
                        uri = link.partition("#")[0]
                        try:
                            path = _local_path(uri)
                        except ValueError:
                            continue  # Unrelated prose or a non-file destination.
                        if path.is_relative_to(self.brain_dir) and path.is_file():
                            step.links[link] = asset(uri)
                if step.child_id:
                    if step.child_id in children:
                        raise ValueError(f"Duplicate child reference at {self.id}/{idx}")
                    children.add(step.child_id)
                digest.update(hashlib.sha256(step.payload).digest())
                digest.update(hashlib.sha256(step.model.encode()).digest())
                steps.append(step)
        if cleared:
            _cleared_calls(steps, records)
        for step in steps:
            for call in step.calls:
                if call.id in seen:
                    raise ValueError(f"Duplicate tool call at {self.id}/{step.idx}")
                pending[call.id] = call
                seen.add(call.id)
            if step.call and pending.pop(step.call.id, None) != step.call:
                raise ValueError(f"Unmatched tool result at {self.id}/{step.idx}")
        # A canceled or errored planner may have emitted calls for which AGY
        # never recorded results. Identify these only after checking the entire
        # sequence for genuine matches, duplicate IDs and conflicting results.
        if pending:
            for step in steps:
                if step.step_type == 15 and step.status in (6, 7):
                    for call in step.calls:
                        if pending.pop(call.id, None) is not None:
                            step.missing_result_ids.add(call.id)
        if models or len(steps) != self.step_count or pending:
            raise ValueError(f"Incomplete history for {self.id} (steps, models or tool pairs)")
        if children != self._children:
            raise ValueError(f"Child references disagree with summary for {self.id}")
        if not self.parent_id and last_user != self.recency_ns:
            raise ValueError(f"Last user input timestamp disagrees with summary for {self.id}")
        if any(max(s.created_ns, s.completed_ns or 0, s.started_ns or 0) > self.updated_ns for s in steps):
            raise ValueError(f"Stale summary timestamp for {self.id}")
        self._assets = assets
        self._step_hash = digest.hexdigest()
        return steps

    def dependencies(self) -> list[Path]:
        if self._assets is None:
            self.steps()
        files = [self.db_path, *sorted(self._assets)]
        return files + [p for p in (self.annotation_path, self.transcript) if p.exists()]

    def fingerprint(self) -> str:
        """Hash logical content and external bytes, ignoring reads and WAL maintenance."""
        if self._assets is None:
            self.steps()
        fields = [self.id, self.parent_id, self.root_id, self.project_id, self.title, self.preview,
                  self.created_ns, self.updated_ns, self.recency_ns, self.archived, self.pinned,
                  self.agent_name, self.agent_prompt, self.agent_role, self.cwd, self.git_branch,
                  self.git_origin, self.termination, self._step_hash]
        digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode())
        for path in sorted(self._assets):
            stamp = self._source.track(path)
            digest.update(stamp[3].to_bytes(8, "big", signed=True))
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()


@dataclass
class Inventory:
    conversations: dict[str, Conversation] = field(default_factory=dict)
    projects: dict[str, Project] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)
    sidecars: set[str] = field(default_factory=set)
    conflicts: list[str] = field(default_factory=list)
    _source: _Source = field(default_factory=_Source, repr=False)

    def verify_unchanged(self) -> None:
        for path, previous in self._source.stamps.items():
            if _stamp(path) != previous:
                raise ValueError(f"Antigravity changed during migration: {path}")


def _projects(inv: Inventory, folder: Path) -> None:
    if not inv._source.track(folder, required=False):
        return
    for path in sorted(folder.glob("*.json")):
        stamp = inv._source.track(path)
        raw = json.loads(path.read_bytes())
        pid = raw.get("id") or path.stem
        if pid != path.stem or str(UUID(pid)) != pid:
            raise ValueError(f"Unexpected Antigravity project identifier: {path.name}")
        if raw.get("sidecar"):
            inv.sidecars.add(pid)
            continue
        paths = []
        for res in (raw.get("projectResources") or {}).get("resources") or []:
            uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri")
            if not uri:
                raise ValueError(f"Unsupported project resource in {pid}")
            paths.append(str(_local_path(uri)))
        # AGY project JSON has no creation time. Prefer a historical lower bound
        # to a new creation timestamp when a project was renamed or rewritten.
        info = path.stat()
        created = getattr(info, "st_birthtime_ns", None)
        if created is None:
            btime = getattr(info, "st_birthtime", None)
            created = int(btime * 1_000_000_000) if btime else stamp[3]
        inv.projects[pid] = Project(pid, raw.get("name") or "", paths, path,
                                    min(created, stamp[3]), stamp[3])


def _conversation(inv: Inventory, path: Path, row: sqlite3.Row, con: sqlite3.Connection) -> Conversation:
    cid, agy = path.stem, path.parent.parent
    summary = row["raw_summary"]
    meta_row = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
    if not summary or not meta_row:
        raise ValueError(f"Missing Antigravity trajectory metadata: {cid}")
    meta = meta_row[0]
    parent_id, root_id, project_id = string(meta, 5), string(meta, 6), string(meta, 18)
    depth = one(meta, 17, 0)
    if (parent_id, depth, project_id) != (row["parent_conversation_id"], row["nesting_depth"], row["project_id"]):
        raise ValueError(f"Conflicting Antigravity project or parent metadata: {cid}")
    if project_id != OUTSIDE_OF_PROJECT_ID and project_id not in inv.projects:
        raise ValueError(f"No local Antigravity project for {cid}")
    if row["status"] != "CASCADE_RUN_STATUS_IDLE" or row["not_fully_idle"]:
        raise ValueError(f"Antigravity conversation still active: {cid}")
    if one(summary, 24) or row["battle_id"] or con.execute("SELECT 1 FROM parent_references LIMIT 1").fetchone():
        raise ValueError(f"Unsupported inherited Antigravity history: {cid}")
    created = _timestamp(one(meta, 2))
    updated = _timestamp(one(summary, 3))
    recent = _timestamp(one(summary, 10))
    if (not created or not updated or created > updated or _timestamp(one(summary, 7)) != created
            or updated != _sql_time(row["last_modified_time"])
            or recent != _sql_time(row["last_user_input_time"]) or not (parent_id or recent)):
        raise ValueError(f"Inconsistent Antigravity timestamps: {cid}")
    if not row["step_count"] or one(summary, 2) != row["step_count"]:
        raise ValueError(f"Missing or inconsistent step count: {cid}")
    brain = agy / "brain" / cid
    inv._source.track(brain, required=False)
    annotation = agy / "annotations" / f"{cid}.pbtxt"
    if inv._source.track(annotation, required=False):
        flags = parse_annotations_pbtxt(annotation.read_text(encoding="utf-8"))
        archived, pinned = flags.archived, flags.pinned
    else:
        flags_blob = one(summary, 15)
        archived, pinned = bool(one(flags_blob, 4)), bool(one(flags_blob, 12))
    workspace, spec = one(meta, 1), one(meta, 8)
    uri = string(workspace, 1)
    return Conversation(
        id=cid, parent_id=parent_id, root_id=root_id, depth=depth, project_id=project_id,
        title=row["title"], preview=row["preview"], created_ns=created, updated_ns=updated,
        recency_ns=recent or created, step_count=row["step_count"], archived=archived, pinned=pinned,
        db_path=path, brain_dir=brain, annotation_path=annotation, cwd=str(_local_path(uri)) if uri else "",
        agent_name=row["agent_name"] or string(spec, 1), agent_prompt=string(spec, 3),
        agent_role=string(spec, 2), git_branch=string(workspace, 4), git_origin=string(one(workspace, 3), 2),
        termination=one(summary, 28, 0), _source=inv._source,
    )


def discover(gemini_dir: Path, manifest: Path | None) -> Inventory:
    """Classify all databases, even those that predate the first forward import."""
    inv = Inventory()
    source = inv._source
    home = Path(gemini_dir).expanduser().resolve(strict=True)
    agy = home / "antigravity"
    databases = agy / "conversations"
    for p in (agy, databases):
        source.track(p)
    for p in (home / "config", agy / "annotations", agy / "brain"):
        source.track(p, required=False)
    _projects(inv, home / "config/projects")
    previous = {}
    if manifest is not None:
        manifest = Path(manifest).expanduser().absolute()
        source.track(manifest)
        data = json.loads(manifest.read_bytes())
        if data.get("version") != 1 or not isinstance(data.get("conversations"), dict):
            raise ValueError("Unsupported forward migration manifest")
        previous = data["conversations"]

    with source.database(agy / "conversation_summaries.db") as con:
        rows = {r["conversation_id"]: r for r in con.execute("SELECT * FROM conversation_summaries")}
    files = {p.stem: p for p in databases.glob("*.db")}
    for cid in sorted(files.keys() ^ rows.keys()):
        inv.conflicts.append(f"{cid}: missing Antigravity database or summary")
    # Temporary storage (e.g. brain/tempmediaStorage) has no conversation ID.
    related = {p.stem for p in (agy / "annotations").glob("*.pbtxt")}
    related.update(p.name for p in (agy / "brain").glob("*") if p.is_dir())
    for cid in sorted(related - files.keys()):
        if re.fullmatch(r"[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}", cid):
            inv.conflicts.append(f"{cid}: orphaned Antigravity annotation or brain directory")
    for cid in sorted(files.keys() & rows.keys()):
        if str(UUID(cid)) != cid:
            raise ValueError("Non-UUID Antigravity conversation filename")
        path, row = files[cid], rows[cid]
        with source.database(path) as con:
            check = con.execute("SELECT cascade_id FROM trajectory_meta").fetchall()
            if len(check) != 1 or check[0][0] != cid:
                raise ValueError(f"Antigravity cascade id mismatch: {cid}")
            if cid in previous:
                item = previous[cid]
                # A forward-generated DB has no native generation/executor records.
                # A resumed chat, including a same-length rewrite, needs separate review.
                counts = con.execute("""SELECT count(*), EXISTS(SELECT 1 FROM gen_metadata),
                                     EXISTS(SELECT 1 FROM executor_metadata) FROM steps""").fetchone()
                changed = (counts[0] != item["step_count"] or counts[0] != row["step_count"]
                           or counts[1] or counts[2] or item["project_id"] != row["project_id"]
                           or bool(item["is_subagent"]) != bool(row["parent_conversation_id"]))
                if changed:
                    inv.conflicts.append(f"{cid}: previously migrated conversation changed in Antigravity")
                else:
                    inv.skipped.add(cid)
                continue
            inv.conversations[cid] = _conversation(inv, path, row, con)

    for c in inv.conversations.values():
        if c.project_id in inv.projects:
            project = inv.projects[c.project_id]
            project.created_ns = min(project.created_ns, c.created_ns)
        if c.parent_id:
            parent = inv.conversations.get(c.parent_id)
            if (not parent or c.depth != parent.depth + 1 or c.root_id != parent.root_id
                    or c.project_id != parent.project_id):
                inv.conflicts.append(f"{c.id}: unresolved or inconsistent parent")
            else:
                parent._children.add(c.id)
        elif c.root_id != c.id or c.depth:
            inv.conflicts.append(f"{c.id}: inconsistent root")
    source.track(databases)
    inv.verify_unchanged()
    return inv
