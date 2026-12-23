import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_2_codex import journal as j


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "requires local POSIX locking")
class ReverseJournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home, self.stage, self.records, self.agy = (root / p for p in ("home", "stage", "records", "agy"))
        for p in (self.home, self.stage, self.agy):
            p.mkdir()
        self.index = self.home / "session_index.jsonl"
        self.index.write_bytes(b'old')
        self.index.chmod(0o640)
        self.old = (self.index.read_bytes(), self.index.stat().st_mtime_ns)
        self.expected = {self.index: j.stamp(self.index)}
        (self.stage / self.index.name).write_bytes(b'changed')
        self.session = Path("sessions/2026/11/30/rollout-a.jsonl")
        path = self.stage / self.session
        path.parent.mkdir(parents=True)
        path.write_bytes(b"history")
        self.mtime = 1_796_066_400_123_456_789
        os.utime(path, ns=(self.mtime, self.mtime))
        self.offline = patch.object(j, "check_offline")
        self.offline.start()
        self.addCleanup(self.offline.stop)

    def publish(self, **kwargs):
        return j.publish(self.home, self.stage, self.records, agy_home=self.agy,
                         expected=self.expected, ledger={"n": 1}, **kwargs)

    def assert_restored(self):
        self.assertEqual(self.old, (self.index.read_bytes(), self.index.stat().st_mtime_ns))
        self.assertEqual(self.index.stat().st_mode & 0o777, 0o640)
        self.assertFalse((self.home / self.session).exists())
        self.assertFalse((self.records / "ledger.json").exists())

    def test_publish_undo_preserves_dates_modes_originals_and_unrelated_files(self):
        keep = self.home / "keep"
        keep.write_text("keep")
        unchanged = j.stamp(keep)
        original = self.agy / "image"
        original.write_bytes(b"img")
        run_id = self.publish(originals={"image": original})
        run = self.records / "runs" / run_id
        self.assertEqual(j._info(run / "originals/image"), j._info(original))
        self.assertEqual((run / "originals/image").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.index.read_bytes(), b"changed")
        self.assertEqual(j._info(self.home / self.session), j._info(self.stage / self.session))
        self.assertEqual(json.loads((self.records / "ledger.json").read_bytes()), {"n": 1})
        j.rollback(self.home, self.records, run_id)
        j.rollback(self.home, self.records, run_id)
        self.assert_restored()
        self.assertEqual(j.stamp(keep), unchanged)

    def test_snapshot_committed_wal_without_creating_or_modifying_source_shm(self):
        source = self.home / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE t(x)")
            db.execute("INSERT INTO t VALUES (23)")
            db.commit()
            db.execute("INSERT INTO t VALUES (26)")
            before = {p: j.stamp(p) for p in self.home.iterdir()}
            out = self.stage / source.name
            snapshot = j.snapshot_sqlite(source, out)
            self.assertEqual({p: j.stamp(p) for p in self.home.iterdir()}, before)
            self.assertIsNotNone(snapshot[Path(str(source) + "-wal")])
            with contextlib.closing(sqlite3.connect(out)) as copy:
                self.assertEqual(copy.execute("SELECT x FROM t").fetchall(), [(23,)])
                self.assertEqual(copy.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            with self.assertRaises(RuntimeError):
                j.snapshot_sqlite(source, out)

    def test_changed_wal_invalidates_private_clone(self):
        source = self.home / "state_5.sqlite"
        out = self.stage / source.name
        real_copy = j._private_copy
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE t(x)")

            def concurrent(source_file, destination):
                real_copy(source_file, destination)
                if source_file == source:
                    db.execute("INSERT INTO t VALUES (8)")
                    db.commit()

            with patch.object(j, "_private_copy", side_effect=concurrent):
                with self.assertRaisesRegex(RuntimeError, "changed since planning"):
                    j.snapshot_sqlite(source, out)
            self.assertFalse(out.exists())
            j.snapshot_sqlite(source, out)
            with contextlib.closing(sqlite3.connect(out)) as snap:
                self.assertEqual(snap.execute("SELECT x FROM t").fetchall(), [(8,)])

    def test_rollback_only_prunes_empty_directories_introduced_by_import(self):
        (self.home / "sessions").mkdir()
        scratch = Path("attachments/id/scratch")
        (self.stage / scratch).mkdir(parents=True)
        (self.stage / scratch / ".keep").write_bytes(b"")
        run = self.publish()
        other = self.home / "attachments/id/unrelated"
        other.write_bytes(b"keep")
        j.rollback(self.home, self.records, run)
        self.assertEqual(other.read_bytes(), b"keep")
        self.assertFalse((self.home / scratch).exists())
        self.assertTrue((self.home / "sessions").is_dir())
        self.assertFalse((self.home / self.session.parent).exists())

    def test_projectless_workspaces_are_empty_dated_and_safely_reversible(self):
        base = j.workspace_root(self.home)
        self.assertEqual(base, self.home / "projectless")
        day = base / "2026-11-30"
        first, second = (day / f"new-chat-{suffix}" for suffix in ("000000ab", "def12345"))
        run = self.publish(workspaces={first: self.mtime, second: self.mtime + 99})
        for cwd, created in ((first, self.mtime), (second, self.mtime + 99)):
            self.assertEqual(set(cwd.iterdir()), {cwd / "work", cwd / "outputs"})
            self.assertEqual(cwd.stat().st_mtime_ns, created)
            for child in cwd.iterdir():
                self.assertFalse(list(child.iterdir()))
                self.assertEqual(child.stat().st_mtime_ns, created)
        self.assertEqual(day.stat().st_mtime_ns, self.mtime + 99)
        keep = second / "outputs" / "user.txt"
        keep.write_text("important")
        j.rollback(self.home, self.records, run)
        self.assertFalse(first.exists())
        self.assertEqual(keep.read_text(), "important")
        self.assert_restored()

    def scratch_fixture(self):
        cwd = j.workspace_root(self.home) / "2026-11-30/new-chat-000000ab"
        source = self.agy / "antigravity/brain/chat/scratch/shots/验证.py"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"raise RuntimeError()")
        source.chmod(0o755)
        os.utime(source, ns=(self.mtime, self.mtime))
        dest = cwd / "work/shots" / source.name
        return cwd, source, dest, dict(workspaces={cwd: self.mtime}, workspace_files={dest: source})

    def test_workspace_files_preserve_data_and_time_but_not_execution(self):
        cwd, source, dest, args = self.scratch_fixture()
        manifest = j.workspace_manifest(self.home, **args)
        self.assertFalse(cwd.exists())
        run = self.publish(**args)
        self.assertEqual(j._info(dest), j._info(source))
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(dest.parent.stat().st_mtime_ns, self.mtime)
        backup = self.records / "runs" / run / "originals" / source.relative_to(self.agy)
        self.assertEqual(j._info(backup), j._info(source))
        self.assertNotEqual(backup.stat().st_ino, dest.stat().st_ino)
        self.assertEqual(json.loads((self.records / "ledger.json").read_bytes())["workspace_files"], manifest)
        j.verify_workspace_files(self.home, manifest)
        keep = dest.parent / "later.txt"
        keep.write_bytes(b"later")
        j.rollback(self.home, self.records, run)
        self.assert_restored()
        self.assertFalse(dest.exists())
        self.assertEqual(keep.read_bytes(), b"later")
        self.assertEqual(j._info(backup), j._info(source))

    def test_workspace_modified_or_replaced_file_refuses_all_undo(self):
        cwd, source, dest, args = self.scratch_fixture()
        manifest = j.workspace_manifest(self.home, **args)
        run = self.publish(**args)
        dest.write_bytes(b"new data")
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            j.verify_workspace_files(self.home, manifest)
        with self.assertRaisesRegex(RuntimeError, "Newer data"):
            j.rollback(self.home, self.records, run)
        self.assertEqual(dest.read_bytes(), b"new data")
        replacement = dest.parent / "replacement"
        j._write(replacement, source)
        os.replace(replacement, dest)
        j.verify_workspace_files(self.home, manifest)
        with self.assertRaisesRegex(RuntimeError, "Newer data"):
            j.rollback(self.home, self.records, run)
        self.assertEqual(self.index.read_bytes(), b"changed")
        self.assertEqual(j._info(dest), j._info(source))

    def test_workspace_file_safety_and_collision(self):
        cwd, source, dest, args = self.scratch_fixture()
        for bad in (cwd / "work", cwd / "work/../escape", cwd / "outputs/no",
                    self.home / "outside", cwd.parent / "new-chat-000000aa/work/file",
                    cwd / "work/Shots/other", dest.parent):
            with self.subTest(path=bad), self.assertRaises(RuntimeError):
                self.publish(workspaces=args["workspaces"], workspace_files={dest: source, bad: source})
        alias = source.parent / "linked"
        alias.symlink_to(source)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.publish(workspaces=args["workspaces"], workspace_files={dest: alias})
        self.assertFalse(cwd.exists())
        self.assert_restored()

    def test_workspace_exclusive_creation_preserves_late_collision(self):
        cwd, source, dest, args = self.scratch_fixture()
        link = os.link

        def collide(tmp, final, **kwargs):
            self.assertEqual(final, dest)
            j._write(final, source)  # identical bytes and time, independently created
            link(tmp, final, **kwargs)

        with patch.object(j.os, "link", side_effect=collide):
            with self.assertRaises(FileExistsError):
                self.publish(**args)
        self.assert_restored()
        self.assertEqual(j._info(dest), j._info(source))

    def test_workspace_interruption_between_link_and_unlink(self):
        cwd, source, dest, args = self.scratch_fixture()
        real_unlink = Path.unlink

        def interrupt(path, *a, **kw):
            if path.parent == dest.parent and path.name.startswith(".agy-"):
                raise KeyboardInterrupt
            return real_unlink(path, *a, **kw)

        with patch.object(Path, "unlink", interrupt), patch.object(j, "_restore", side_effect=KeyboardInterrupt):
            with self.assertRaisesRegex(RuntimeError, "manual rollback"):
                self.publish(**args)
        self.assertEqual(len(list(dest.parent.iterdir())), 2)
        run = next((self.records / "runs").iterdir()).name
        j.rollback(self.home, self.records, run)
        self.assertFalse(cwd.exists())
        self.assert_restored()

    def test_desktop_workspace_reuses_existing_date_without_adopting_or_removing_it(self):
        home = self.home.parent / ".codex"
        home.mkdir()
        base = j.workspace_root(home)
        self.assertEqual(base, home.parent / "Documents" / "Codex")
        day = base / "2026-11-30"
        cwd = day / "new-chat-aaaabbbb"
        other = base / "2026-12-01" / "new-chat-ccccdddd"
        kwargs = dict(expected={}, workspaces={cwd: self.mtime, other: self.mtime + 86400 * 10**9})
        with self.assertRaisesRegex(RuntimeError, "Missing Codex workspace root"):
            j.publish(home, self.stage, self.records, **kwargs)
        day.mkdir(parents=True)
        run = j.publish(home, self.stage, self.records, **kwargs)
        self.assertEqual(set(cwd.iterdir()), {cwd / "work", cwd / "outputs"})
        j.rollback(home, self.records, run)
        self.assertTrue(day.is_dir())
        self.assertFalse(cwd.exists())
        self.assertFalse(other.parent.exists())

    def test_workspace_location_collision_symlink_and_failed_publication(self):
        day = j.workspace_root(self.home) / "2026-11-30"
        cwd = day / "new-chat-aaaabbbb"
        for path in [self.home / "unexpected" / day.name / cwd.name, day / "other", cwd / "work"]:
            with self.assertRaisesRegex(RuntimeError, "Invalid projectless workspace"):
                self.publish(workspaces={path: self.mtime})
        cwd.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            self.publish(workspaces={cwd: self.mtime})
        linked = day / "new-chat-00000011"
        linked.symlink_to(self.agy)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.publish(workspaces={linked: self.mtime})
        fresh = day / "new-chat-ffffffff"
        real = j._write

        def fail(path, *args, **kwargs):
            if path == self.index:
                raise OSError("interrupted")
            real(path, *args, **kwargs)

        with patch.object(j, "_write", side_effect=fail):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.publish(workspaces={fresh: self.mtime})
        self.assertTrue(cwd.is_dir())
        self.assertTrue(linked.is_symlink())
        self.assertFalse(fresh.exists())
        self.assert_restored()

    def test_old_sidecars_restored_and_unexpected_sidecar_prevents_undo(self):
        db = self.home / "state_5.sqlite"
        db.write_bytes(b"original")
        (self.stage / db.name).write_bytes(b"replacement")
        before = {db: j._info(db)}
        self.expected[db] = j.stamp(db)
        for suffix in ("-wal", "-shm"):
            p = Path(str(db) + suffix)
            p.write_bytes(suffix.encode())
            before[p] = j._info(p)
            self.expected[p] = j.stamp(p)
        run = self.publish()
        self.assertEqual(db.read_bytes(), b"replacement")
        self.assertFalse(any(Path(str(db) + s).exists() for s in j.SIDECARS))
        late = Path(str(db) + "-journal")
        late.write_bytes(b"new")
        with self.assertRaisesRegex(RuntimeError, "Newer data"):
            j.rollback(self.home, self.records, run)
        self.assertEqual(self.index.read_bytes(), b"changed")
        late.unlink()
        j.rollback(self.home, self.records, run)
        self.assert_restored()
        self.assertEqual({p: j._info(p) for p in before}, before)

    def test_changed_timestamp_conflict_prevents_all_undo_writes(self):
        run = self.publish()
        os.utime(self.home / self.session, ns=(self.mtime, self.mtime + 10**9))
        with self.assertRaisesRegex(RuntimeError, "Newer data"):
            j.rollback(self.home, self.records, run)
        self.assertTrue((self.records / "ledger.json").is_file())
        self.assertEqual(self.index.read_bytes(), b"changed")

    def test_failed_publication_and_interrupted_undo_can_be_recovered(self):
        real_write = j._write

        def fail(path, *args, **kwargs):
            if path == self.index:
                raise OSError("interrupted")
            real_write(path, *args, **kwargs)

        with patch.object(j, "_write", side_effect=fail):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.publish()
            self.assert_restored()
            with patch.object(j, "_restore", side_effect=KeyboardInterrupt):
                with self.assertRaisesRegex(RuntimeError, "manual rollback"):
                    self.publish()
        journals = [json.loads(p.read_bytes()) for p in self.records.glob("runs/*/journal.json")]
        run = next(d["run_id"] for d in journals if d["status"] == "publishing")
        with self.assertRaisesRegex(RuntimeError, run):
            self.publish()
        j.rollback(self.home, self.records, run)
        self.assert_restored()

    def test_refuses_unstable_and_colliding_inputs(self):
        self.index.write_bytes(b"external")
        with self.assertRaisesRegex(RuntimeError, "changed"):
            self.publish()
        self.expected[self.index] = j.stamp(self.index)
        existing = self.home / self.session
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"do not replace")
        self.expected[existing] = j.stamp(existing)
        with self.assertRaisesRegex(RuntimeError, "existing rollout"):
            self.publish()
        self.assertEqual(existing.read_bytes(), b"do not replace")

    def test_refuses_nested_records_unsafe_paths_and_tampered_backup(self):
        with self.assertRaises(RuntimeError):
            j.publish(self.home, self.stage, self.agy / "records", agy_home=self.agy, expected=self.expected)
        with self.assertRaises(RuntimeError):
            self.publish(originals={"../anything": self.index})
        link = self.home / "sessions"
        link.symlink_to(self.agy)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.publish()
        link.unlink()
        run = self.publish()
        before = self.records / "runs" / run / "before"
        next(before.iterdir()).write_bytes(b"corrupt")
        with self.assertRaisesRegex(RuntimeError, "Damaged"):
            j.rollback(self.home, self.records, run)
        self.assertEqual(self.index.read_bytes(), b"changed")
        self.assertTrue((self.home / self.session).exists())

    def test_space_and_busy_lock_fail_before_publication(self):
        import fcntl
        with patch.object(j.shutil, "disk_usage") as space:
            space.return_value.free = 0
            with self.assertRaisesRegex(RuntimeError, "space"):
                self.publish()
        lock = self.home / "thread-writer-locks/.coordination.lock"
        lock.parent.mkdir()
        with lock.open("wb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, "lock"):
                self.publish()
        self.assert_restored()
