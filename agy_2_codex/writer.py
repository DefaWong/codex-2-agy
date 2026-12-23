"""Codex 0.177 paginated storage. All writes here target disposable snapshots."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .desktop import compact, OUTSIDE
from .journal import DATABASES, snapshot_sqlite, stamp, workspace_root

STATE, HISTORY, GLOBAL, CATALOG = DATABASES
INDEX = "session_index.jsonl"
# SHA256 of ordered (version, hex(SQLx checksum), success) tuples.
MIGRATIONS = {
    STATE: (64, "a055450389ed941a470d6ccf12e6b64dbe4d2addbb91264114355a07aa9fac65"),
    HISTORY: (10, "7ed39390ed0c4bbafa4c64a337a9467244485380ad5df9ef3ab72a5583a606fb"),
}


def hash_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def iso(ns):
    seconds, frac = divmod(ns, 10**9)
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{frac:09d}Z"


def rollout_name(conv):
    local = datetime.fromtimestamp(conv.created_ns // 10**9).astimezone()
    folder = "archived_sessions" if conv.archived else local.strftime("sessions/%Y/%m/%d")
    return f"{folder}/rollout-{local:%Y-%m-%dT%H-%M-%S}-{conv.id}.jsonl"


def repository_url(value):
    """Keep normal Git remotes. Never surface embedded credentials in the UI."""
    if not value or any(c.isspace() for c in value):
        return None
    parsed = urlsplit(value)
    if parsed.password or parsed.query or parsed.fragment:
        return None
    if parsed.scheme in ("https", "http", "ssh", "git") and parsed.hostname:
        if parsed.username and parsed.scheme != "ssh":
            return None
        return value
    if re.fullmatch(r"[a-zA-Z0-9._-]+@[a-zA-Z0-9._-]+:[^@]+", value):
        return value
    return None


def write_new(path, data, mtime_ns):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(data)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    if path.stat().st_mtime_ns != mtime_ns:
        raise RuntimeError(f"Filesystem cannot preserve timestamps: {path.name}")


def snapshot(home, stage, *, plan=False):
    expected = {}
    for name in DATABASES:
        if name == HISTORY and plan:
            continue
        for retry in range(3):
            try:
                expected.update(snapshot_sqlite(home / name, stage / name))
                break
            except RuntimeError as exc:
                if retry == 2 or "changed since planning" not in str(exc):
                    raise
    path = home / INDEX
    expected[path] = stamp(path)
    if expected[path]:
        write_new(stage / INDEX, path.read_bytes(), path.stat().st_mtime_ns)
        if expected[path] != stamp(path):
            raise ValueError("Session index changed during snapshot")
    return expected


@contextmanager
def databases(stage, *, plan=False):
    with ExitStack() as stack:
        conns = []
        for name in DATABASES:
            if plan and name == HISTORY:
                conns.append(None)
                continue
            db = stack.enter_context(closing(sqlite3.connect((stage / name).as_uri()+"?mode=rw", uri=True)))
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if name in MIGRATIONS:
                records = [list(r) for r in db.execute(
                    "SELECT version,hex(checksum),success FROM _sqlx_migrations ORDER BY version")]
                version, signature = MIGRATIONS[name]
                if not records or hashlib.sha256(json.dumps(records).encode()).hexdigest() != signature:
                    raise ValueError(f"Unsupported {name} migrations (expected schema {version})")
            conns.append(db)
        yield tuple(conns)
        for db in conns:
            if db is not None:
                db.commit()


def insert(db, table, values):
    keys = list(values)
    # Keys are schema names produced by this package, never source-provided values.
    db.execute(f"INSERT INTO {table} ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
               tuple(values.values()))


def plan_projects(inventory, desktop, selected):
    desktop.prepare_standalone(selected)
    needed = {conv.project_id for conv in selected if conv.project_id != OUTSIDE}
    projects = [inventory.projects[key] for key in sorted(needed)]
    for project in sorted(projects, key=lambda p: (p.created_ns, p.id)):
        desktop.register(project)


def select(inventory, state, home, ledger, stage, *, excluded_roots=()):
    if inventory.conflicts:
        raise ValueError(f"Unresolved AGY conflicts: {inventory.conflicts[:5]}")
    existing = {r[0] for r in state.execute("SELECT id FROM threads")}
    indexed = set()
    if (stage / INDEX).exists():
        with (stage / INDEX).open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    indexed.add(json.loads(line)["id"])
    for folder in ("sessions", "archived_sessions", "removed_sessions"):
        for path in (home / folder).rglob("rollout-*.jsonl*"):
            indexed.add(path.name.split(".jsonl", 1)[0][-36:])
    ordered = sorted(inventory.conversations.values(), key=lambda c: (c.created_ns, c.id))
    selected = []
    kept = deleted = 0
    for conv in ordered:
        if excluded_roots and conv.root_id in excluded_roots:
            continue
        tid = conv.id
        if str(uuid.UUID(tid)) != tid or conv.parent_id and conv.parent_id not in inventory.conversations:
            raise ValueError(f"Invalid or unresolved conversation ID: {tid}")
        recorded = ledger["threads"].get(tid)
        if recorded:
            if tid not in existing:
                deleted += 1
            elif recorded["source_sha256"] != conv.fingerprint():
                raise ValueError(f"AGY history changed since import: {tid}. Keeping both sides intact.")
            else:
                kept += 1
        elif tid in existing or tid in indexed:
            raise ValueError(f"Untracked Codex ID collision: {tid}")
        else:
            selected.append(conv)
    ids = {c.id for c in selected}
    for conv in selected:
        if conv.parent_id and conv.parent_id not in ids:
            raise ValueError(f"Partial family update blocked: {conv.id}")
    return selected, kept, deleted


def location(desktop, conv):
    """Use the same workspace selection in plan and publication."""
    if conv.project_id == OUTSIDE:
        return str(desktop.standalone[conv.id]), None
    project = desktop.projects[conv.project_id]
    if conv.cwd and Path(conv.cwd).is_dir() and any(
            Path(conv.cwd).resolve().is_relative_to(Path(root).resolve()) for root in project.roots):
        return conv.cwd, project
    return project.roots[0], project


class Writer:
    def __init__(self, home, stage, conns, cli_version, desktop):
        self.home, self.stage = home, stage
        self.state, self.history, _, _ = conns
        self.desktop = desktop
        self.cli_version = cli_version
        # Use the destination profile, never AGY's permissions, credentials or agent settings.
        latest = desktop.profile
        self.model = latest["model"] if latest else None
        self.owner = {}
        if latest and latest["creator_user_id"] and latest["creator_account_id"]:
            self.owner = {k: latest[k] for k in ("creator_user_id", "creator_account_id")}
        self.index_entries = []

    def location(self, conv):
        return location(self.desktop, conv)

    def write(self, conv, mapped, cwd, project):
        tid = conv.id
        relative = rollout_name(conv)
        created, updated, recency = conv.created_ns, conv.updated_ns, conv.recency_ns
        if not 0 < created <= recency <= updated:
            raise ValueError(f"Time conflict in {tid}")
        title = conv.title or conv.agent_name or mapped.first_user or conv.preview
        if not title:
            raise ValueError(f"Missing thread title in {tid}")
        common = dict(id=tid, cli_version=self.cli_version, cwd=cwd, originator="Codex Desktop",
                      model_provider="openai", history_mode="paginated", thread_source="user", **self.owner)
        source = "vscode"
        meta = dict(session_id=tid, timestamp=iso(created), runtime_workspace_roots=list(project.roots) if project
                    else [str(workspace_root(self.home))],
                    context_window={"window_id": str(uuid.uuid5(uuid.UUID(tid), "window"))})
        if self.owner:
            meta["account_scoped"] = True
        if conv.parent_id:
            path = "/root/" + tid.replace("-", "")
            common.update(thread_source="subagent", agent_path=path, agent_nickname=conv.agent_name or title,
                          agent_role=conv.agent_role or None)
            source = {"subagent": {"thread_spawn": dict(parent_thread_id=conv.parent_id, depth=conv.depth,
                       agent_nickname=common["agent_nickname"], agent_path=path, agent_role=common["agent_role"])}}
            meta.update(session_id=conv.root_id, parent_thread_id=conv.parent_id,
                        subagent_history_start_ordinal=1, multi_agent_version="v2")
            insert(self.state, "thread_spawn_edges", dict(parent_thread_id=conv.parent_id,
                                                         child_thread_id=tid, status="open"))
        meta.update(common, source=source)
        origin = repository_url(conv.git_origin)
        if conv.git_branch or origin:
            meta["git"] = {"branch": conv.git_branch or None, "repository_url": origin}
        # Never duplicate account-specific instructions from another session.
        first = dict(timestamp=iso(created), ordinal=0, type="session_meta", payload=meta)
        offsets = []
        data = bytearray()
        for ordinal, record in enumerate([first, *mapped.events]):
            if record.get("ordinal") != ordinal or not record.get("timestamp"):
                raise ValueError(f"Invalid rollout order for {tid} at {ordinal}")
            offsets.append(len(data))
            data.extend(compact(record).encode("utf-8") + b"\n")
        offsets.append(len(data))
        write_new(self.stage / relative, data, updated)
        row = dict(common, source=source if isinstance(source, str) else compact(source),
                   rollout_path=str(self.home / relative), created_at=created // 10**9,
                   updated_at=updated // 10**9, recency_at=recency // 10**9,
                   created_at_ms=created // 10**6, updated_at_ms=updated // 10**6, recency_at_ms=recency // 10**6,
                   name=title, title=mapped.first_user or title, preview=conv.preview or mapped.first_user or title,
                   first_user_message=mapped.first_user, model=mapped.model or self.model, tokens_used=mapped.tokens,
                   git_branch=conv.git_branch or None, git_origin_url=origin, sandbox_policy='{"type":"read-only"}',
                   approval_mode="on-request", has_user_event=int(bool(mapped.first_user)), archived=int(conv.archived),
                   archived_at=updated // 10**9 if conv.archived else None, is_pinned=int(conv.pinned),
                   project_id=project.native if project else None)
        insert(self.state, "threads", row)
        for turn in mapped.turns:
            start, end = turn["rollout_ordinal"], turn["rollout_end_ordinal"]
            if not (1 <= start <= end <= len(mapped.events)) or turn["thread_id"] != tid:
                raise ValueError(f"Invalid turn boundary in {tid}")
            insert(self.history, "thread_turns", dict(turn, rollout_byte_offset=offsets[start],
                                                      rollout_end_byte_offset=offsets[end+1]))
        for item in mapped.items:
            if item["thread_id"] != tid or not 1 <= item["rollout_ordinal"] <= len(mapped.events):
                raise ValueError(f"Invalid history position in {tid}")
            insert(self.history, "thread_items", dict(item, item_json=compact(item["item_json"])))
        insert(self.history, "thread_history_projection_state",
               dict(thread_id=tid, next_rollout_byte_offset=len(data), next_rollout_ordinal=len(offsets)-1))
        if not conv.parent_id:
            self.desktop.add(row, project)
        self.index_entries.append(dict(id=tid, thread_name=title, updated_at=iso(updated)))
        return dict(relative=relative, parent=conv.parent_id, cwd=cwd, created_ns=created, updated_ns=updated, recency_ns=recency,
                    project=row["project_id"], desktop=project.desktop if project else None, archived=conv.archived,
                    rollout_sha256=hashlib.sha256(data).hexdigest(), source_sha256=conv.fingerprint(),
                    steps=conv.step_count, items=len(mapped.items), turns=len(mapped.turns),
                    step_map=mapped.step_map)

    def finish(self):
        self.desktop.finish()
        path = self.stage / INDEX
        with path.open("a+b") as stream:
            os.fchmod(stream.fileno(), 0o600)
            if stream.tell():
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            for entry in sorted(self.index_entries, key=lambda x: (x["updated_at"], x["id"])):
                stream.write(compact(entry).encode() + b"\n")
