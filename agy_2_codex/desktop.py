"""Merge only new native projects and corresponding local Desktop registrations."""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .journal import workspace_manifest, workspace_root

OUTSIDE = "outside-of-project"
OUTPUTS = "electron-owner-value:thread-projectless-output-directories:"
HINTS = "electron-owner-value:thread-workspace-root-hints:"


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def roots_key(paths):
    # Compare actual directories (including case aliases on macOS); never
    # coalesce case-distinct roots on a case-sensitive volume.
    result = set()
    for name in paths:
        if not os.path.isabs(name):
            raise ValueError("Expected absolute local project roots")
        path = Path(name)
        if path.is_dir():
            stat = path.stat()
            result.add((stat.st_dev, stat.st_ino))
        else:
            result.add(str(path.resolve()))
    return frozenset(result)


@dataclass(frozen=True)
class Membership:
    native: str
    desktop: str
    roots: tuple[str, ...]
    new: bool


def destination_profile(state):
    return state.execute("""
        SELECT model,creator_user_id,creator_account_id FROM threads
        WHERE source='vscode' AND originator='Codex Desktop' AND model_provider='openai'
        ORDER BY created_at_ms DESC LIMIT 1""").fetchone()


def projectless_settings(state, settings, home):
    """Resolve the owner using existing chats, without reading account credentials."""
    profile = destination_profile(state)
    if not profile or not profile["creator_user_id"] or not profile["creator_account_id"]:
        raise ValueError("Cannot identify the destination Desktop profile")
    owned = {r[0]: Path(r[1]) for r in state.execute("""
        SELECT id,cwd FROM threads WHERE source='vscode' AND creator_user_id=?
            AND creator_account_id=? AND project_id IS NULL""",
        (profile["creator_user_id"], profile["creator_account_id"]))}
    scoped = {k: json.loads(v) for k,v in settings.execute(
        "SELECT key,value FROM settings WHERE scope='global' AND (key LIKE ? OR key LIKE ?)",
        (OUTPUTS + "%", HINTS + "%"))}
    matches = set()
    for key, value in scoped.items():
        if not isinstance(value, dict):
            raise ValueError("Invalid owner-scoped Desktop path settings")
        if key.startswith(OUTPUTS):
            for tid in value.keys() & owned.keys():
                if Path(value[tid]) == owned[tid] / "outputs":
                    matches.add(key[len(OUTPUTS):])
    if len(matches) != 1:
        raise ValueError("Cannot unambiguously associate projectless chats with an existing Desktop profile")
    owner = matches.pop()
    root = workspace_root(home)
    hints = scoped.get(HINTS + owner, {})
    if home.name == ".codex":
        roots = {Path(hints[t]) for t in hints.keys() & owned.keys()
                 if t in scoped[OUTPUTS + owner] and owned[t].is_relative_to(hints[t])}
        if roots != {root} or not root.is_dir() or root.resolve() != root:
            raise ValueError("Unexpected or custom Desktop projectless workspace root")
    return {OUTPUTS + owner: scoped[OUTPUTS + owner], HINTS + owner: hints}


def _scratch_files(conv):
    """Walk real directories only. Link metadata is handled by gather_originals."""
    scratch = conv.brain_dir / "scratch"
    source = getattr(conv, "_source", None)
    if scratch.is_symlink():
        return
    if source:
        source.track(scratch, required=False)
    if not scratch.exists():
        return
    pending = [scratch]
    while pending:
        directory = pending.pop()
        if not directory.is_dir() or directory.is_symlink() or directory.resolve() != directory:
            raise ValueError(f"Unsafe scratch directory: {directory}")
        for path in sorted(directory.iterdir()):
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                continue
            if source:
                source.track(path)
            if stat.S_ISDIR(mode):
                pending.append(path)
            elif stat.S_ISREG(mode):
                yield path.relative_to(scratch), path
            else:
                raise ValueError(f"Unsupported scratch file: {path}")


class Desktop:
    def __init__(self, state, settings, catalog, home):
        self.state, self.settings, self.catalog, self.home = state, settings, catalog, home
        self.registry = {}
        self.originals = {}
        for key, default in (
            ("local-projects", {}), ("project-order", []),
            ("app-server-project-id-by-legacy-project-id-by-host", {}),
            ("thread-project-assignments", {}), ("projectless-thread-ids", []),
            ("thread-project-membership-host-ids", {}),
        ):
            found = settings.execute("SELECT value FROM settings WHERE scope='global' AND key=?", (key,)).fetchone()
            value = json.loads(found[0]) if found else default
            if not isinstance(value, type(default)):
                raise ValueError(f"Unexpected desktop setting: {key}")
            self.registry[key] = value
            self.originals[key] = compact(value)
        self.local = self.registry["local-projects"]
        self.mapping = self.registry["app-server-project-id-by-legacy-project-id-by-host"].setdefault(
            "local:" + str(home), {})
        self.native = {pid: [] for (pid,) in state.execute("SELECT id FROM projects")}
        for pid, path in state.execute("SELECT project_id,path FROM project_roots ORDER BY position"):
            self.native[pid].append(path)
        self.position = state.execute("SELECT COALESCE(MAX(position),-1) FROM projects").fetchone()[0]
        self.projects = {}
        self.profile = destination_profile(state)
        self.standalone = {}
        self.workspaces = {}
        self.workspace_files = {}
        self.workspace_manifest = {}
        self.sequence = catalog.execute(
            "SELECT observation_sequence FROM local_thread_catalog_sync_state WHERE host_id='local'"
        ).fetchone()
        if not self.sequence or not catalog.execute(
            "SELECT 1 FROM local_thread_catalog_metadata WHERE id=1"
        ).fetchone():
            raise ValueError("Expected an initialized local Codex Desktop catalog")

    def prepare_standalone(self, selected):
        singles = [c for c in selected if c.project_id == OUTSIDE]
        if not singles:
            return
        keys = projectless_settings(self.state, self.settings, self.home)
        for key, value in keys.items():
            self.registry[key] = value
            self.originals[key] = compact(value)
        self.outputs, self.hints = keys.values()
        for conv in singles:
            if conv.id in self.outputs or conv.id in self.hints or conv.id in self.registry["thread-project-membership-host-ids"]:
                raise ValueError(f"Conflicting Desktop projectless registration: {conv.id}")
            if not conv.parent_id:
                date = datetime.fromtimestamp(conv.created_ns // 10**9).strftime("%Y-%m-%d")
                cwd = workspace_root(self.home) / date / ("new-chat-" + conv.id[:8])
                if cwd in self.workspaces or cwd.exists() or cwd.is_symlink() or cwd.resolve() != cwd:
                    raise ValueError(f"Projectless workspace collision: {conv.id}")
                self.standalone[conv.id] = cwd
                self.workspaces[cwd] = conv.created_ns
        for conv in singles:
            if conv.parent_id:
                self.standalone[conv.id] = self.standalone[conv.root_id]
            for rel, source in _scratch_files(conv):
                if conv.parent_id:
                    raise ValueError(f"Child scratch files cannot share the parent workspace: {conv.id}")
                self.workspace_files[self.standalone[conv.id] / "work" / rel] = source
        self.workspace_manifest = workspace_manifest(self.home, self.workspaces, self.workspace_files)

    def register(self, project):
        wanted = roots_key(project.roots)
        if not wanted or not all(Path(p).is_dir() for p in project.roots):
            raise ValueError(f"Missing local project root for {project.id}")
        matches = [k for k, v in self.local.items() if roots_key(v["rootPaths"]) == wanted]
        native = [k for k, paths in self.native.items() if roots_key(paths) == wanted]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous desktop project for {project.id}")
        legacy = matches[0] if matches else None
        pid = self.mapping.get(legacy) if legacy else None
        if pid and pid not in native:
            raise ValueError(f"Inconsistent native project mapping for {project.id}")
        if not pid and len(native) > 1:
            raise ValueError(f"Multiple projects with same roots for {project.id}")
        pid = pid or (native[0] if native else project.id)
        legacy = legacy or pid
        if not matches and (legacy in self.local or legacy in self.mapping):
            raise ValueError(f"Desktop ID collision for {project.id}")
        if not native:
            if pid in self.native:
                raise ValueError(f"Project ID already in use: {pid}")
            self.position += 1
            self.state.execute(
                "INSERT INTO projects(id,name,position,created_at_ms,updated_at_ms) VALUES(?,?,?,?,?)",
                (pid, project.name, self.position, project.created_ns // 10**6, project.updated_ns // 10**6))
            self.state.executemany("INSERT INTO project_roots(project_id,position,path) VALUES(?,?,?)",
                                   [(pid, n, p) for n, p in enumerate(project.roots)])
            self.native[pid] = list(project.roots)
        if not matches:
            name, created, updated = self.state.execute(
                "SELECT name,created_at_ms,updated_at_ms FROM projects WHERE id=?", (pid,)).fetchone()
            self.local[legacy] = dict(id=legacy, name=name, rootPaths=self.native[pid],
                                      createdAt=created, updatedAt=updated)
            if legacy not in self.registry["project-order"]:
                self.registry["project-order"].append(legacy)
        self.mapping[legacy] = pid
        self.projects[project.id] = Membership(pid, legacy, tuple(self.native[pid]), not native)

    def add(self, thread, project):
        tid = thread["id"]
        if tid in self.registry["thread-project-assignments"] or tid in self.registry["projectless-thread-ids"]:
            raise ValueError(f"Desktop already knows thread {tid}")
        if project is None:
            self.registry["projectless-thread-ids"].append(tid)
            self.outputs[tid] = str(self.standalone[tid] / "outputs")
            self.hints[tid] = str(workspace_root(self.home))
        else:
            self.registry["thread-project-assignments"][tid] = dict(projectKind="local", projectId=project.desktop)
            self.registry["thread-project-membership-host-ids"][tid] = "local"
        if not thread["archived"]:
            # These are seconds in Electron, even though the state db sorts in ms.
            self.catalog.execute("""
                INSERT INTO local_thread_catalog
                (host_id,thread_id,display_title,source_created_at,source_updated_at,cwd,source_kind,
                 model_provider,observation_sequence,thread_source,source_recency_at,project_id,git_branch)
                VALUES('local',?,?,?,?,?,'vscode',?,?,'user',?,?,?)""",
                (tid, thread["name"] or thread["title"], thread["created_at"], thread["updated_at"],
                 thread["cwd"], thread["model_provider"], self.sequence[0], thread["recency_at"],
                 thread["project_id"], thread.get("git_branch")))

    def finish(self):
        for key, value in self.registry.items():
            serialized = compact(value)
            if serialized != self.originals[key]:
                self.settings.execute("""
                    INSERT INTO settings(scope,key,value) VALUES('global',?,?)
                    ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value""", (key, serialized))
        self.catalog.execute("UPDATE local_thread_catalog_metadata SET catalog_revision=catalog_revision+1 WHERE id=1")


def verify_desktop(state, settings, catalog, entries, home, live=False):
    global_values = {key: json.loads(value) for key, value in settings.execute(
        "SELECT key,value FROM settings WHERE scope='global' AND key IN "
        "('local-projects','thread-project-assignments','projectless-thread-ids','project-order',"
        "'thread-project-membership-host-ids','app-server-project-id-by-legacy-project-id-by-host')")}
    mapping = global_values["app-server-project-id-by-legacy-project-id-by-host"]["local:" + str(home)]
    if any(not meta["project"] for meta in entries.values()):
        outputs, hints = projectless_settings(state, settings, home).values()
    for tid, meta in entries.items():
        if not meta["project"]:
            cwd = Path(meta["cwd"])
            if (not cwd.is_relative_to(workspace_root(home)) or
                    tid in global_values.get("thread-project-membership-host-ids", {}) or
                    tid in global_values.get("thread-project-assignments", {})):
                raise ValueError(f"Unexpected standalone directory or assignment: {tid}")
            if meta["parent"]:
                if (cwd != Path(entries[meta["parent"]]["cwd"]) or tid in outputs or tid in hints
                        or tid in global_values.get("projectless-thread-ids", [])):
                    raise ValueError(f"Standalone child registration mismatch: {tid}")
            elif (outputs.get(tid) != str(cwd / "outputs") or hints.get(tid) != str(workspace_root(home))
                  or (live and not all((cwd / sub).is_dir() for sub in ("outputs", "work")))):
                raise ValueError(f"Standalone workspace mismatch: {tid}")
        if meta["parent"]:
            continue
        assignment = global_values.get("thread-project-assignments", {}).get(tid)
        if meta["project"]:
            legacy = meta["desktop"]
            if (assignment != dict(projectKind="local", projectId=legacy)
                    or legacy not in global_values["local-projects"] or mapping.get(legacy) != meta["project"]
                    or legacy not in global_values["project-order"]
                    or tid in global_values.get("projectless-thread-ids", [])):
                raise ValueError(f"Invalid project membership: {tid}")
        elif assignment or tid not in global_values["projectless-thread-ids"]:
            raise ValueError(f"Expected a projectless chat: {tid}")
        if not meta["archived"]:
            found = catalog.execute("""
                SELECT source_created_at,source_updated_at,source_recency_at,display_title
                FROM local_thread_catalog WHERE host_id='local' AND thread_id=?""", (tid,)).fetchone()
            if not found or tuple(found[:3]) != tuple(meta[k] // 10**9 for k in
                                                     ("created_ns", "updated_ns", "recency_ns")) or not found[3]:
                raise ValueError(f"Invalid local catalog entry: {tid}")
