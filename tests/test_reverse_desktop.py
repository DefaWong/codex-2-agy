"""Regression tests for the two Desktop id namespaces and owner-scoped workspaces."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from agy_2_codex.desktop import Desktop, HINTS, OUTPUTS, OUTSIDE, compact, verify_desktop
from agy_2_codex.writer import iso, rollout_name, select, write_new

NS = 1797045123123456000


class DesktopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / ".codex"
        self.home.mkdir()
        self.root = self.base / "Documents/Codex"
        self.root.mkdir(parents=True)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE projects(id TEXT PRIMARY KEY,name,position,created_at_ms,updated_at_ms);
        CREATE TABLE project_roots(project_id,position,path);
        CREATE TABLE threads(id TEXT,cwd,source,originator,model_provider,model,created_at_ms,
          creator_user_id,creator_account_id,project_id);
        CREATE TABLE settings(scope,key,value,PRIMARY KEY(scope,key));
        CREATE TABLE local_thread_catalog_metadata(id,catalog_revision);
        CREATE TABLE local_thread_catalog_sync_state(host_id,observation_sequence);
        CREATE TABLE local_thread_catalog(host_id,thread_id,display_title,source_created_at,source_updated_at,
          cwd,source_kind,model_provider,observation_sequence,thread_source,source_recency_at,project_id,git_branch);
        INSERT INTO local_thread_catalog_metadata VALUES(1,42);
        INSERT INTO local_thread_catalog_sync_state VALUES('local',12);
        """)
        for n, owner in enumerate(("previous", "active")):
            cwd = self.root / owner
            self.db.execute("INSERT INTO threads VALUES(?,?,'vscode','Codex Desktop','openai','model',?,?,?,NULL)",
                            (owner, str(cwd), n, owner, owner))
            self.put(OUTPUTS + owner, {owner: str(cwd / "outputs")})
            self.put(HINTS + owner, {owner: str(self.root)})
        self.put("projectless-thread-ids", ["previous", "active"])
        self.put("thread-project-membership-host-ids", {"existing": "local"})
        self.put("thread-project-assignments", {"existing": {"projectKind": "local", "projectId": "legacy"}})
        self.put("local-projects", {"legacy": {"id": "legacy", "rootPaths": [str(self.base)]}})
        self.put("project-order", ["legacy"])
        self.put("app-server-project-id-by-legacy-project-id-by-host", {"local:"+str(self.home): {"legacy":"native"}})
        self.db.execute("INSERT INTO projects VALUES('native','untouched',0,1,2)")
        self.db.execute("INSERT INTO project_roots VALUES('native',0,?)", (str(self.base),))

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES('global',?,?)", (key, compact(value)))

    def get(self, key):
        return json.loads(self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()[0])

    def desktop(self):
        return Desktop(self.db, self.db, self.db, self.home)

    def chat(self, parent=None):
        tid = str(uuid4())
        return SimpleNamespace(id=tid, parent_id=parent.id if parent else "", root_id=parent.id if parent else tid,
                               created_ns=NS, project_id=OUTSIDE, archived=False, brain_dir=self.base/tid)

    def test_projectless_owner_and_child(self):
        desktop = self.desktop()
        main = self.chat()
        child = self.chat(main)
        desktop.prepare_standalone([child, main])
        self.assertEqual(len(desktop.workspaces), 1)
        cwd = desktop.standalone[main.id]
        self.assertEqual(cwd.parent.parent, self.root)
        self.assertEqual(cwd, desktop.standalone[child.id])
        self.assertFalse(cwd.exists())
        now = NS // 10**9
        row = dict(id=main.id, name="title", model_provider="openai", cwd=str(cwd), archived=False,
                   project_id=None, created_at=now, recency_at=now, updated_at=now)
        desktop.add(row, None)
        desktop.finish()
        self.assertEqual(self.get(OUTPUTS+"previous"), {"previous": str(self.root/"previous/outputs")})
        self.assertEqual(self.get(HINTS+"previous"), {"previous": str(self.root)})
        self.assertEqual(self.get(OUTPUTS+"active")[main.id], str(cwd/"outputs"))
        self.assertEqual(self.get(HINTS+"active")[main.id], str(self.root))
        self.assertEqual(self.get("projectless-thread-ids"), ["previous","active",main.id])
        self.assertEqual(self.get("thread-project-membership-host-ids"), {"existing": "local"})
        self.assertEqual(set(self.get("thread-project-assignments")), {"existing"})
        entries = {c.id: dict(cwd=str(cwd), project=None, parent=c.parent_id, created_ns=NS, updated_ns=NS,
                              recency_ns=NS, archived=False) for c in (main,child)}
        verify_desktop(self.db, self.db, self.db, entries, self.home)
        self.put(HINTS+"active", {"active": str(self.root)})
        with self.assertRaisesRegex(ValueError,"workspace mismatch"):
            verify_desktop(self.db, self.db, self.db, entries, self.home)

    def test_ambiguous_profile_and_cwd_collision(self):
        main = self.chat()
        desktop = self.desktop()
        desktop.prepare_standalone([main])
        cwd = desktop.standalone[main.id]
        cwd.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "collision"):
            self.desktop().prepare_standalone([main])
        self.put(OUTPUTS+"previous", self.get(OUTPUTS+"active"))
        with self.assertRaisesRegex(ValueError, "unambiguously"):
            self.desktop().prepare_standalone([main])

    def test_projectless_scratch_plans_only_plain_files_without_creating_them(self):
        desktop, main = self.desktop(), self.chat()
        scratch = main.brain_dir / "scratch"
        shots = scratch / "shots"
        shots.mkdir(parents=True)
        image = shots / "第 1 张.png"
        image.write_bytes(b"picture")
        script = scratch / "verify.py"
        script.write_bytes(b"raise Exception()")
        os.utime(script, ns=(NS, NS))
        (scratch / "external").symlink_to(self.base)
        (scratch / "alias").symlink_to(script)
        (scratch / "broken").symlink_to(self.base / "missing")
        desktop.prepare_standalone([main])
        work = desktop.standalone[main.id] / "work"
        self.assertFalse(work.exists())
        self.assertEqual(desktop.workspace_files,
                         {work / "shots" / image.name: image, work / script.name: script})
        self.assertEqual(len(desktop.workspace_manifest), 2)
        spec = desktop.workspace_manifest[(work / script.name).relative_to(self.root).as_posix()]
        self.assertEqual(spec["mtime_ns"], NS)
        self.assertEqual(spec["size"], len(script.read_bytes()))

    def test_skips_linked_scratch_and_rejects_pipes_without_opening(self):
        main = self.chat()
        main.brain_dir.mkdir()
        scratch = main.brain_dir / "scratch"
        scratch.symlink_to(self.base)
        desktop = self.desktop()
        desktop.prepare_standalone([main])
        self.assertFalse(desktop.workspace_files)
        scratch.unlink()
        scratch.mkdir()
        os.mkfifo(scratch / "pipe")
        with self.assertRaisesRegex(ValueError, "Unsupported scratch file"):
            self.desktop().prepare_standalone([main])

    def test_project_match_prefers_desktop_mapping_without_mutating_original(self):
        self.db.execute("INSERT INTO projects VALUES('shadow','wrong',1,1,2)")
        self.db.execute("INSERT INTO project_roots VALUES('shadow',0,?)", (str(self.base),))
        desktop = self.desktop()
        project = SimpleNamespace(id="agy", name="renamed", roots=[str(self.base)])
        desktop.register(project)
        self.assertEqual(desktop.projects["agy"].native, "native")
        self.assertEqual(desktop.projects["agy"].desktop, "legacy")
        self.assertFalse(desktop.projects["agy"].new)
        self.assertEqual(tuple(self.db.execute("SELECT * FROM projects WHERE id='native'").fetchone()),
                         ("native","untouched",0,1,2))

    def test_renamed_folder_ambiguity_fails_closed(self):
        self.put("local-projects", {key:{"rootPaths":[str(self.base)]} for key in ("one", "two")})
        with self.assertRaisesRegex(ValueError,"Ambiguous"):
            self.desktop().register(SimpleNamespace(roots=[str(self.base)], id="agy"))

    def test_no_resurrection_or_implicit_update(self):
        conv = self.chat()
        inv = SimpleNamespace(conflicts=[], conversations={conv.id:conv})
        ledger = dict(threads={conv.id:dict(source_sha256="first")})
        self.assertEqual(select(inv,self.db,self.home,ledger,self.base), ([],0,1))
        self.db.execute("INSERT INTO threads(id) VALUES(?)",(conv.id,))
        conv.fingerprint = lambda: "edited"
        with self.assertRaisesRegex(ValueError, "history changed"):
            select(inv,self.db,self.home,ledger,self.base)
        with self.assertRaisesRegex(ValueError, "collision"):
            select(inv,self.db,self.home,dict(threads={}),self.base)

    def test_no_timestamp_rounding_or_replacement(self):
        conv = self.chat()
        path = self.base / rollout_name(conv)
        write_new(path, b"raw", NS+123)
        self.assertEqual(path.stat().st_mtime_ns, NS+123)
        self.assertTrue(iso(NS+123).endswith(".123456123Z"))
        with self.assertRaises(FileExistsError):
            write_new(path, b"other", NS)
        self.assertEqual(path.read_bytes(), b"raw")
