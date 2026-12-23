"""Offline publication of staged Codex files with crash-recoverable undo.

Source SQLite is only copied, never opened by SQLite. All operations which can
change durable target data happen after an undo journal has reached disk.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path


DATABASES = ("state_5.sqlite", "thread_history_1.sqlite", ".codex-global-state.sqlite", "sqlite/codex.db")
SIDECARS = ("-wal", "-journal", "-shm")
INDEXES = ("session_index.jsonl", "history.jsonl")
NEW_TREES = ("sessions", "archived_sessions", "attachments", "generated_images", "visualizations")


def workspace_root(home: Path) -> Path:
    """Projectless chats use their own workspace, outside the live Codex home."""
    return home.parent / "Documents" / "Codex" if home.name == ".codex" else home / "projectless"


def stamp(path: Path) -> tuple | None:
    """A cheap concurrency guard. Reading a file must not invalidate it."""
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(s.st_mode):
        raise RuntimeError(f"Unexpected symlink: {path}")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _unchanged(expected: dict) -> None:
    for path, old in expected.items():
        if stamp(path) != old:
            raise RuntimeError(f"File changed since planning: {path}")


def _checked(path: Path) -> Path:
    for component in (path, *path.parents):
        if component.is_symlink():
            if (sys.platform == "darwin" and str(component) in ("/tmp", "/var")
                    and component.resolve() == Path("/private") / component.name):
                continue
            raise RuntimeError(f"Unexpected symlink: {component}")
    return path


def _child(root: Path, name: str) -> Path:
    rel = Path(name)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts or str(rel) != name:
        raise RuntimeError(f"Unsafe relative path: {name}")
    return _checked(root / rel)


def _require_regular(path: Path) -> None:
    if stamp(path) is not None and not path.is_file():
        raise RuntimeError(f"Not a regular file: {path}")


def _private_copy(source: Path, dest: Path) -> None:
    # A multi-GB history DB can take longer to copy than the pause between
    # writes to its WAL. APFS clones are independent, copy-on-write files.
    if sys.platform == "darwin":
        import ctypes

        clone = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
        if clone:
            clone.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
            clone.restype = ctypes.c_int
            if clone(os.fsencode(source), os.fsencode(dest), 1) == 0:  # CLONE_NOFOLLOW
                _require_regular(dest)
                dest.chmod(0o600)
                return
            code = ctypes.get_errno()
            if code not in (errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.EINVAL):
                raise OSError(code, os.strerror(code), source)
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
        with dest.open("xb") as dst:
            os.fchmod(dst.fileno(), 0o600)
            shutil.copyfileobj(src, dst, 1024 * 1024)


def snapshot_sqlite(source: Path, dest: Path) -> dict[Path, tuple | None]:
    """Recover a stable private clone, including committed WAL and hot journal.

    SQLite's own read-only connections can still create or modify shared
    memory. Capture only durable bytes here and let SQLite rebuild SHM inside
    the private workspace. A concurrent checkpoint invalidates the whole copy.
    """
    _checked(source)
    _checked(dest)
    paths = [source] + [Path(str(source) + suffix) for suffix in SIDECARS]
    for path in paths:
        _require_regular(path)
    if not source.is_file():
        raise RuntimeError(f"Missing SQLite database: {source}")
    if any(stamp(Path(str(dest) + s)) is not None for s in ("", *SIDECARS)):
        raise RuntimeError(f"Snapshot destination already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".snapshot-") as tmp:
        clone = Path(tmp).absolute() / source.name
        expected = {p: stamp(p) for p in paths[:-1]}  # exclude SHM
        for path, old in expected.items():
            if old is None:
                continue
            try:
                _private_copy(path, clone.parent / path.name)
            except FileNotFoundError as exc:
                raise RuntimeError(f"File changed since planning: {path}") from exc
        _unchanged(expected)
        with contextlib.closing(sqlite3.connect(clone.as_uri() + "?mode=rw", uri=True)) as db:
            db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError(f"Checkpoint failed on private copy of {source}")
        if any(p.exists() and p.stat().st_size for p in
               (Path(str(clone) + "-wal"), Path(str(clone) + "-journal"))):
            raise RuntimeError(f"Snapshot still has pending changes: {source}")
        os.replace(clone, dest)
    return expected


def check_offline(home: Path, agy_home: Path | None = None) -> None:
    """Check DB users before taking locks and again immediately before commit."""
    bases = [home / name for name in DATABASES]
    if agy_home:
        bases.append(agy_home / "antigravity" / "conversation_summaries.db")
    files = [str(path) for base in bases for suffix in ("", *SIDECARS)
             if (path := Path(str(base) + suffix)).is_file()]
    if not files:
        return
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        proc = subprocess.run([lsof, "-nP", "-w", "-Fp", "--", *files],
                              capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Cannot check database users. Working lsof is required.") from exc
    if proc.returncode not in (0, 1) or proc.stderr:
        raise RuntimeError("lsof failed while checking for open databases")
    users = sorted({int(line[1:]) for line in proc.stdout.splitlines()
                    if line.startswith(b"p") and line[1:].isdigit()})
    if users:
        raise RuntimeError(f"Databases still open by PID {users}. Close Codex, its daemon and agy before applying.")


@contextlib.contextmanager
def _locked(home: Path, records: Path, agy_home: Path | None):
    if sys.platform not in ("darwin", "linux"):
        raise RuntimeError("Offline locking requires macOS or Linux")
    import fcntl

    check_offline(home, agy_home)
    _mkdir(records)
    with contextlib.ExitStack() as cleanup:
        lock_dir = _checked(home / "thread-writer-locks")
        for path in (home, records, *sorted(lock_dir.glob("*.lock"))):
            if path not in (home, records):
                _require_regular(path)
            fd = os.open(_checked(path), os.O_RDONLY | os.O_NOFOLLOW)
            cleanup.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(f"Active writer or migration lock: {path}") from exc
        yield


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir(path: Path) -> None:
    if not path.exists():
        _mkdir(path.parent)
        path.mkdir(mode=0o700)
        _sync_dir(path.parent)


def _write(path: Path, source: bytes | Path, *, mode: int = 0o600,
           expected: tuple | None = None, verify: dict | None = None, database: bool = False,
           before_create: Callable[[Path], None] | None = None) -> None:
    """Stage a durable file on the destination filesystem before replacing it."""
    _checked(path)
    _mkdir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".agy-")
    tmp_identity = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(fd, mode & 0o777)
            if isinstance(source, bytes):
                out.write(source)
            else:
                with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
                    info = os.fstat(src.fileno())
                    digest = hashlib.sha256() if verify else None
                    for chunk in iter(lambda: src.read(1024 * 1024), b""):
                        out.write(chunk)
                        if digest:
                            digest.update(chunk)
                    if verify and (verify["sha256"] != digest.hexdigest()
                                   or verify["mtime_ns"] != info.st_mtime_ns):
                        raise RuntimeError(f"Bad data or mtime before replacement: {source}")
                out.flush()
                os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
                if os.fstat(fd).st_mtime_ns != info.st_mtime_ns:
                    raise RuntimeError(f"Cannot preserve original mtime: {path}")
            out.flush()
            os.fsync(fd)
        if stamp(path) != expected:
            raise RuntimeError(f"Concurrent change during replacement: {path}")
        if database:
            # Copying the history DB can take several seconds. Refuse to
            # combine it with a WAL created while the copy was in flight.
            _unchanged({Path(str(path) + suffix): None for suffix in SIDECARS})
        if before_create:
            # Journal the exact inode before making a new workspace file visible.
            # link() is exclusive, even if a new user file appears at this point.
            before_create(Path(tmp))
            if not os.path.samestat(os.lstat(_checked(Path(tmp))), tmp_identity):
                raise RuntimeError(f"Temporary workspace file replaced: {tmp}")
            os.link(tmp, _checked(path), follow_symlinks=False)
        else:
            os.replace(tmp, path)
        _sync_dir(path.parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(os.lstat(tmp), tmp_identity):
                Path(tmp).unlink()
                if before_create:
                    _sync_dir(path.parent)


def _json(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode()


def _info(path: Path) -> dict | None:
    before = stamp(path)
    if before is None:
        return None
    _require_regular(path)
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    _unchanged({path: before})
    return {"sha256": digest.hexdigest(), "mtime_ns": before[3], "size": before[2]}


def _roots(*paths: Path | None) -> None:
    # Compare normalized paths as well as rejecting symlinked subdirectories.
    roots = [Path(unicodedata.normalize("NFC", str(_checked(p).resolve())).casefold())
             for p in paths if p is not None]
    for i, root in enumerate(roots):
        if any(root.is_relative_to(other) or other.is_relative_to(root) for other in roots[:i]):
            raise RuntimeError("Keep the source, target, staging and record directories separate")


def _target(home: Path, records: Path, name: str) -> Path:
    if name == "@ledger":
        return _child(records, "ledger.json")
    path = _child(home, name)
    if (name not in DATABASES + INDEXES and name.split("/", 1)[0] not in NEW_TREES
            and not any(name == db + s for db in DATABASES for s in SIDECARS)):
        raise RuntimeError(f"Unexpected migration destination: {name}")
    return path


def _operations(stage: Path, home: Path, records: Path, expected: dict, ledger: dict | None):
    files = {}
    seen = set()
    for p in stage.rglob("*"):
        _checked(p)
        if p.is_dir():
            continue
        _require_regular(p)
        name = p.relative_to(stage).as_posix()
        key = unicodedata.normalize("NFC", name).casefold()
        if key in seen or name == "@ledger" or any(name == db + s for db in DATABASES for s in SIDECARS):
            raise RuntimeError(f"Unexpected SQLite sidecar or ambiguous staged path: {name}")
        seen.add(key)
        dest = _target(home, records, name)
        if name not in DATABASES + INDEXES and stamp(dest) is not None:
            raise RuntimeError(f"Refusing to replace existing rollout or asset: {dest}")
        files[name] = p
        expected[p] = stamp(p)
        if name in DATABASES:
            for suffix in SIDECARS:
                # Record absent sidecars too. Rollback must reject a WAL
                # created after import, even if the main DB never changed.
                sidecar = Path(str(dest) + suffix)
                if suffix == "-shm":
                    expected.setdefault(sidecar, stamp(sidecar))
                files[name + suffix] = None
    if not files:
        raise RuntimeError("Nothing staged for publication")
    if ledger is not None:
        files["@ledger"] = _json(ledger)

    def priority(name):
        if files[name] is None:
            return 0
        if name == "@ledger":
            return 5
        if name in INDEXES:
            return 4
        if name == "state_5.sqlite":
            return 3
        return 2 if name in DATABASES else 1

    for name in sorted(files, key=priority):
        dest = _target(home, records, name)
        _require_regular(dest)
        # A preexisting file absent from the planner's snapshot fails closed.
        expected.setdefault(dest, None)
        yield name, dest, files[name]


def _space(home: Path, records: Path, ops: list, originals: dict,
           workspace_files: dict[Path, Path] | None = None) -> None:
    backup = sum(p.stat().st_size for p in originals.values())
    peak = growth = 0
    for _, dest, value in ops:
        current = dest.stat().st_size if dest.exists() else 0
        size = value.stat().st_size if isinstance(value, Path) else len(value or b"")
        backup += current
        peak = max(peak, current, size)
        growth += max(0, size - current)
    reserve = 128 * 1024 ** 2
    volumes = {}

    def include(path, size):
        dev = path.stat().st_dev
        volumes[dev] = (path, size + volumes.get(dev, (None, 0))[1])

    include(home, growth + peak)
    include(records, backup)
    for dest, source in (workspace_files or {}).items():
        include(next(p for p in dest.parents if p.exists()), source.stat().st_size)
    for path, needed in volumes.values():
        if shutil.disk_usage(path).free < needed + reserve:
            raise RuntimeError("Insufficient free space for backups, publication and rollback")


def _status(run: Path, journal: dict, status: str) -> None:
    journal["status"] = status
    path = run / "journal.json"
    _write(path, _json(journal), expected=stamp(path))


def _workspace_path(home: Path, name: str) -> Path:
    """Revalidate journal paths without trusting an absolute external path."""
    root = workspace_root(home)
    if name == "." and home.name != ".codex":
        return _checked(root)
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(/new-chat-[0-9a-f]{8}(/(outputs|work(/[^/]+)*))?)?", name):
        raise RuntimeError(f"Invalid projectless workspace path: {name}")
    date.fromisoformat(name[:10])
    return _child(root, name)


def _workspace_file(home: Path, name: str) -> Path:
    path = _workspace_path(home, name)
    parts = Path(name).parts
    if len(parts) < 4 or parts[2] != "work":
        raise RuntimeError(f"Invalid projectless workspace file: {name}")
    return path


def _workspace_plan(home: Path, workspaces: dict[Path, int],
                    workspace_files: dict[Path, Path] | None = None) -> dict[Path, int]:
    """Only the base and date folders may already exist. Never adopt a cwd."""
    root = _checked(workspace_root(home))
    if not root.is_dir() and (home.name == ".codex" or root.exists()):
        raise RuntimeError(f"Missing Codex workspace root: {root}")
    dirs = {}
    for cwd, created in workspaces.items():
        if (not cwd.is_absolute() or cwd.parent.parent != root or
                type(created) is not int or not 0 < created < 2**63):
            raise RuntimeError(f"Invalid projectless workspace: {cwd}")
        _workspace_path(home, cwd.relative_to(root).as_posix())
        if cwd.exists():
            raise RuntimeError(f"Projectless workspace already exists: {cwd}")
        for parent in (root, cwd.parent):
            if not parent.exists():
                dirs[parent] = max(dirs.get(parent, 0), created)
            elif not parent.is_dir():
                raise RuntimeError(f"Invalid workspace parent: {parent}")
        dirs.update({path: created for path in (cwd, cwd / "work", cwd / "outputs")})
    names = {}
    for dest in workspace_files or {}:
        if not dest.is_relative_to(root):
            raise RuntimeError(f"Unexpected workspace destination: {dest}")
        name = dest.relative_to(root).as_posix()
        path = _workspace_file(home, name)
        cwd = root.joinpath(*Path(name).parts[:2])
        if cwd not in workspaces:
            raise RuntimeError(f"Unexpected workspace destination: {dest}")
        # Catch file/directory collisions and macOS case or Unicode aliases
        # while the entire destination is still private to this plan.
        parent = cwd / "work"
        for part in path.relative_to(parent).parts:
            parent = parent / part
            key = unicodedata.normalize("NFC", str(parent)).casefold()
            if names.setdefault(key, parent) != parent or (parent != path and parent in workspace_files):
                raise RuntimeError(f"Conflicting workspace destinations: {path}")
            if parent != path:
                dirs[parent] = workspaces[cwd]
    return dirs


def workspace_manifest(home: Path, workspaces: dict[Path, int], workspace_files: dict[Path, Path]) -> dict:
    """Check the proposed layout and hash every source without touching Documents."""
    if not workspace_files:
        return {}
    _workspace_plan(home, workspaces, workspace_files)
    return _workspace_info(home, workspace_files)


def _workspace_info(home: Path, workspace_files: dict[Path, Path]) -> dict:
    manifest = {}
    for dest, source in workspace_files.items():
        info = _info(_checked(source))
        if not info:
            raise RuntimeError(f"Missing workspace source: {source}")
        manifest[dest.relative_to(workspace_root(home)).as_posix()] = info
    return manifest


def verify_workspace_files(home: Path, manifest: dict) -> None:
    for name, info in manifest.items():
        if not info or _info(_workspace_file(home, name)) != info:
            raise RuntimeError(f"Workspace file verification failed: {name}")


def _create_workspaces(home: Path, dirs: dict, run: Path, journal: dict,
                       files: dict[Path, Path], manifest: dict) -> None:
    # A collision during creation must never cause the other writer's empty
    # directory to be removed. Record ownership only after exclusive mkdir.
    root = workspace_root(home)
    for path, created in dirs.items():
        _checked(path).mkdir(mode=0o700)
        _sync_dir(path.parent)
        key = path.relative_to(root).as_posix()
        journal["workspace_dirs"][key] = [*stamp(path)[:2], created]
        _status(run, journal, "publishing")
    for dest, source in files.items():
        name = dest.relative_to(root).as_posix()

        def remember(tmp):
            journal["workspace_files"][name] = {
                "identity": list(stamp(tmp)[:2]), "after": manifest[name], "temp": tmp.name}
            _status(run, journal, "publishing")

        _write(dest, _checked(source), verify=manifest[name], before_create=remember)
    # Child creation changes the parent's mtime. Set timestamps last.
    for path, created in reversed(dirs.items()):
        key = path.relative_to(root).as_posix()
        fd = os.open(_checked(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            s = os.fstat(fd)
            if [s.st_dev, s.st_ino] != journal["workspace_dirs"][key][:2]:
                raise RuntimeError(f"Workspace replaced during publication: {path}")
            os.utime(fd, ns=(created, created))
            os.fsync(fd)
            if os.fstat(fd).st_mtime_ns != created:
                raise RuntimeError(f"Cannot preserve original workspace mtime: {path}")
        finally:
            os.close(fd)


def _restore(home: Path, records: Path, run: Path, journal: dict) -> None:
    status = journal["status"]
    if status == "rolled_back":
        return
    if status not in ("publishing", "committed", "rolling_back"):
        raise RuntimeError(f"Invalid recovery state for {run.name}")
    # Validate all current bytes, mtimes and backups before the first undo.
    restore = []
    for idx, item in enumerate(journal["entries"]):
        path = _target(home, records, item["path"])
        original = _child(run, f"before/{idx}")
        previous = stamp(path)
        current = _info(path)
        if current != item["after"] and (status == "committed" or current != item["before"]):
            raise RuntimeError(f"Rollback refused. Newer data was preserved: {path}")
        if _info(original) != item["before"]:
            raise RuntimeError(f"Damaged undo copy: {original}")
        if current != item["before"]:
            restore.append((path, previous, original, item))
    empty_candidates = [_target(home, records, rel) for rel in journal.get("new_dirs", [])]
    if any(p.relative_to(home).parts[0] not in NEW_TREES for p in empty_candidates):
        raise RuntimeError("Invalid directory in journal")
    owned = {_workspace_path(home, name): tuple(info[:2])
             for name, info in journal.get("workspace_dirs", {}).items()}
    empty_candidates.extend(owned)
    scratch = {}
    for name, item in journal.get("workspace_files", {}).items():
        dest = _workspace_file(home, name)
        if dest.parent not in owned or not re.fullmatch(r"\.agy-[a-z0-9_]+", item["temp"]):
            raise RuntimeError(f"Invalid workspace file in journal: {name}")
        # A crash between the exclusive link and unlink can leave both names.
        # No preexisting file with identical contents can qualify for removal.
        for path in (dest, dest.with_name(item["temp"])):
            previous = stamp(_checked(path))
            if not previous and (status != "committed" or path != dest):
                continue
            if not previous or previous[:2] != tuple(item["identity"]):
                if path != dest or status == "publishing":
                    continue
                raise RuntimeError(f"Rollback refused. Newer data was preserved: {path}")
            if ((status == "committed" and path == dest and list(previous) != item["stamp"])
                    or _info(path) != item["after"]):
                raise RuntimeError(f"Rollback refused. Newer data was preserved: {path}")
            scratch[path] = previous, item["after"]
    check_offline(home)
    _status(run, journal, "rolling_back")
    # Publication removes sidecars first, so undo restores them last.
    for path, previous, original, item in reversed(restore):
        if item["before"] is None:
            _unchanged({path: previous})
            path.unlink()
            _sync_dir(path.parent)
        else:
            _write(path, original, mode=item["mode"], expected=previous, verify=item["before"],
                   database=item["path"] in DATABASES)
        if _info(path) != item["before"]:
            raise RuntimeError(f"Rollback verification failed for {path}")
    for path, (previous, info) in scratch.items():
        # Removing one of two links updates ctime on the other.
        if (stamp(_checked(path)) or ())[:4] != previous[:4] or _info(path) != info:
            raise RuntimeError(f"Workspace file changed during rollback: {path}")
        path.unlink()
        _sync_dir(path.parent)
    # A stale empty scratch directory would block a future import. Remove only
    # the directories this run introduced and only while they are empty.
    for path in sorted(empty_candidates, key=lambda p: len(p.parts), reverse=True):
        if path in owned and (stamp(_checked(path)) or ())[:2] != owned[path]:
            continue
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
            _sync_dir(path.parent)
    _status(run, journal, "rolled_back")


def rollback(home: Path, state_dir: Path, run_id: str) -> None:
    """Undo a completed or interrupted run only if no work would be lost."""
    _roots(home, state_dir)
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}", run_id):
        raise RuntimeError("Invalid rollback run ID")
    with _locked(home, state_dir, None):
        run = _child(state_dir, f"runs/{run_id}")
        journal = json.loads(_child(run, "journal.json").read_bytes())
        if (journal.get("version") != 1 or journal.get("run_id") != run_id
                or journal.get("home") != str(home.resolve())):
            raise RuntimeError("Journal does not match this run or target")
        _restore(home, state_dir, run, journal)


def publish(home: Path, stage: Path, state_dir: Path, *, expected: dict[Path, tuple | None],
            agy_home: Path | None = None, report: dict | None = None, ledger: dict | None = None,
            originals: dict[str, Path] | None = None,
            workspaces: dict[Path, int] | None = None,
            workspace_files: dict[Path, Path] | None = None) -> str:
    """Publish files in stage relative to home. Return the external undo ID."""
    _roots(home, stage, state_dir, agy_home)
    workspaces = workspaces or {}
    workspace_files = workspace_files or {}
    if workspaces or workspace_files:
        _roots(workspace_root(home), stage, state_dir, agy_home)
    originals = dict(originals or {})
    expected = dict(expected)
    for path in workspace_files.values():
        if agy_home is None or not path.is_relative_to(agy_home):
            raise RuntimeError(f"Invalid workspace source: {path}")
        originals.setdefault(path.relative_to(agy_home).as_posix(), path)
    for name, path in originals.items():
        if agy_home is None or _child(agy_home, str(name)).resolve() != path.resolve():
            raise RuntimeError(f"Invalid source for original: {name}")
        _require_regular(_checked(path))
        expected.setdefault(path, stamp(path))
    with _locked(home, state_dir, agy_home):
        runs = _checked(state_dir / "runs")
        for prior in runs.glob("*/journal.json"):
            status = json.loads(_checked(prior).read_bytes()).get("status")
            if status not in ("committed", "rolled_back"):
                raise RuntimeError(f"Roll back unfinished migration {prior.parent.name} before applying")
        dirs = _workspace_plan(home, workspaces, workspace_files) if workspaces or workspace_files else {}
        files = _workspace_info(home, workspace_files)
        if files and ledger is not None:
            previous = ledger.get("workspace_files", {})
            if any(name in previous and previous[name] != spec for name, spec in files.items()):
                raise RuntimeError("Workspace source changed since planning")
            ledger = dict(ledger, workspace_files={**previous, **files})
        ops = list(_operations(stage, home, state_dir, expected, ledger))
        _unchanged(expected)
        _space(home, state_dir, ops, originals, workspace_files)
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:12]
        run = runs / run_id
        _mkdir(run)
        journal = {"version": 1, "run_id": run_id, "home": str(home.resolve()), "entries": [],
                   "workspace_dirs": {}, "workspace_files": {}}
        new_dirs = set()
        for idx, (name, dest, value) in enumerate(ops):
            before = _info(dest)
            mode = dest.stat().st_mode & 0o777 if before else 0o600
            if before:
                backup = run / "before" / str(idx)
                _write(backup, dest)
                if _info(backup) != before:
                    raise RuntimeError(f"Backup failed verification: {dest}")
            if isinstance(value, bytes):
                _write(run / "ledger.json", value)
                value = run / "ledger.json"
                ops[idx] = name, dest, value
            if name.split("/", 1)[0] in NEW_TREES:
                for parent in dest.parents:
                    if parent.exists():
                        break
                    new_dirs.add(parent.relative_to(home).as_posix())
            after = _info(value) if value else None
            journal["entries"].append({"path": name, "before": before, "after": after, "mode": mode})
        journal["new_dirs"] = sorted(new_dirs)
        assets = {}
        for name, path in originals.items():
            backup = _child(run / "originals", str(name))
            _write(backup, path)
            assets[str(name)] = _info(backup)
            if assets[str(name)] != _info(path):
                raise RuntimeError(f"Original copy failed verification: {name}")
        _write(run / "originals.json", _json(assets))
        check_offline(home, agy_home)
        _unchanged(expected)
        _status(run, journal, "publishing")
        try:
            # Use the verified private originals so that no change to a source
            # directory can redirect a read once publication has started.
            copies = {dest: run / "originals" / src.relative_to(agy_home)
                      for dest, src in workspace_files.items()}
            _create_workspaces(home, dirs, run, journal, copies, files)
            for item, (_, dest, value) in zip(journal["entries"], ops):
                if item["before"] == item["after"]:
                    continue
                if value is None:
                    _unchanged({dest: expected[dest]})
                    dest.unlink()
                    _sync_dir(dest.parent)
                else:
                    _write(dest, value, mode=item["mode"], expected=expected[dest], verify=item["after"],
                           database=item["path"] in DATABASES)
            for item, (_, dest, _) in zip(journal["entries"], ops):
                if _info(dest) != item["after"]:
                    raise RuntimeError(f"Publication verification failed: {dest}")
            verify_workspace_files(home, files)
            for name, item in journal["workspace_files"].items():
                after = stamp(_workspace_file(home, name))
                if not after or list(after[:2]) != item["identity"]:
                    raise RuntimeError(f"Workspace file replaced during publication: {name}")
                item["stamp"] = list(after)
            _write(run / "report.json", _json(dict(report or {}, run_id=run_id)))
            _status(run, journal, "committed")
        except BaseException:
            try:
                _restore(home, state_dir, run, journal)
            except BaseException as exc:
                raise RuntimeError(f"Publication interrupted, manual rollback required: {run_id}") from exc
            raise
        return run_id
