"""Exercise both native reconstruction and the actual offline publish path."""
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from agy_2_codex.cli import parser, run
from agy_2_codex.verify import server
from agy_2_codex.writer import GLOBAL, CATALOG, STATE, hash_file

try:
    from . import test_reverse_reader as fixture
except ImportError:
    import test_reverse_reader as fixture


@unittest.skipUnless(os.environ.get("AGY_TEST_CODEX_BINARY"), "requires Desktop's Codex 0.177.1")
class IntegrationTest(unittest.TestCase):
    def test_offline_lifecycle(self):
        exe = Path(os.environ["AGY_TEST_CODEX_BINARY"]).absolute()
        source = fixture.ReverseReaderTests()
        self.addCleanup(source.doCleanups)
        source.setUp()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            home = base/"target"
            home.mkdir()
            manifest = base/"manifest.json"
            manifest.write_text('{"version":1,"conversations":{}}')
            records = base/"records"
            # Let Codex build the exact schema in a new private profile.
            seed = str(uuid.uuid4())
            stamp = "2026-01-10T10:10:10.000Z"
            lines = [
                ("session_meta", dict(id=seed, session_id=seed, timestamp=stamp, cwd=str(home),
                 source="vscode", cli_version="0.177.1", originator="Codex Desktop",
                 thread_source="user", model_provider="openai", history_mode="paginated")),
                ("event_msg", dict(type="task_started", turn_id=seed, started_at=1768039810)),
                ("response_item", dict(type="message", role="user", content=[dict(type="input_text", text="test")])),
                ("event_msg", dict(type="task_complete", turn_id=seed, completed_at=1768039811)),
            ]
            prior = home/"sessions/2026/01/10"/f"rollout-2026-01-10T10-10-10-{seed}.jsonl"
            prior.parent.mkdir(parents=True)
            prior.write_text("".join(json.dumps(dict(timestamp=stamp, ordinal=i, type=k, payload=v))+"\n"
                                     for i,(k,v) in enumerate(lines)))
            with server(home, exe) as rpc:
                rpc.call("thread/fork", threadId=seed, cwd=str(home))
            with closing(sqlite3.connect(home/GLOBAL)) as db:
                db.execute("CREATE TABLE settings(scope,key,value,PRIMARY KEY(scope,key))")
            catalog = home/CATALOG
            catalog.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(catalog)) as db:
                db.executescript("""
                    CREATE TABLE local_thread_catalog_metadata(id,catalog_revision);
                    INSERT INTO local_thread_catalog_metadata VALUES(1,3);
                    CREATE TABLE local_thread_catalog_sync_state(host_id,observation_sequence);
                    INSERT INTO local_thread_catalog_sync_state VALUES('local',9);
                    CREATE TABLE local_thread_catalog(host_id,thread_id,display_title,source_created_at,
                        source_updated_at,cwd,source_kind,model_provider,observation_sequence,thread_source,
                        source_recency_at,project_id,git_branch,PRIMARY KEY(host_id,thread_id));
                """)

            def execute(command, *extra):
                argv = [command, "--codex-home", str(home), "--agy-home", str(source.home),
                        "--state-dir", str(records), *extra]
                if command in ("migrate", "plan"):
                    argv.extend(["--manifest", str(manifest)])
                if command in ("migrate", "verify"):
                    argv.extend(["--verify-with", str(exe)])
                return run(parser().parse_args(argv))

            def fingerprints():
                return {p: (hash_file(p), p.stat().st_mtime_ns) for p in home.rglob("*") if p.is_file()}

            initial = fingerprints()
            source.annotation.write_text(fixture.proto.encode_annotations_pbtxt(archived=True))
            skip = execute("plan")
            self.assertEqual(skip["status"], "unchanged")
            self.assertEqual(skip["skipped_archived_families"], 1)
            self.assertEqual(skip["skipped_archived_threads"], 2)
            self.assertEqual(skip["children"], 0)
            self.assertEqual(skip["projects_created"], 0)
            source.annotation.write_text(fixture.proto.encode_annotations_pbtxt(pinned=True))
            external = base / "other-project"
            external.mkdir()
            (external / "private.txt").write_bytes(b"unrelated")
            (source.brain / "outside").symlink_to(external, target_is_directory=True)
            (source.brain / "broken").symlink_to("absent")
            # The old cwd still exists, but AGY now associates the group
            # with another project root. Plan and publication must agree.
            current = base / "current-project"
            current.mkdir()
            project = json.loads(source.project.read_bytes())
            project["projectResources"]["resources"][0]["folderUri"] = current.as_uri()
            source.project.write_text(json.dumps(project))
            plan = execute("plan")
            self.assertEqual(plan["children"], 1)
            self.assertCountEqual(plan["working_directory_changes"], [fixture.CID, fixture.CHILD])
            self.assertEqual(execute("migrate","--dry-run")["native_replayed"], 2)
            self.assertFalse(records.exists())
            self.assertEqual(fingerprints(), initial)
            result = execute("migrate")
            self.assertEqual(result["native_resumed"], 1)
            self.assertEqual(result["status"], "committed")
            self.assertEqual(result["original_symlinks"], 2)
            backup = records / "runs" / result["run_id"] / "originals"
            self.assertFalse(any(p.is_symlink() or p.name == "private.txt" for p in backup.rglob("*")))
            links = json.loads((records / "ledger.json").read_bytes())["symlinks"]
            self.assertEqual(links[(source.brain / "outside").relative_to(source.home).as_posix()], str(external))
            self.assertEqual(execute("verify")["native_threads"], 2)
            with closing(sqlite3.connect((home/STATE).as_uri()+"?immutable=1", uri=True)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM threads WHERE cwd=? AND project_id=?",
                                            (str(current), fixture.PID)).fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT created_at_ms,updated_at_ms,recency_at_ms,project_id "
                                            "FROM threads WHERE id=?", (fixture.CID,)).fetchone(),
                                 (fixture.START,fixture.START+98,fixture.START+1,fixture.PID))
            after = fingerprints()
            self.assertEqual(after[prior], initial[prior])
            self.assertEqual(execute("migrate")["status"], "unchanged")
            self.assertEqual(fingerprints(), after)
            self.assertEqual(execute("rollback","--run-id",result["run_id"])["status"], "rolled_back")
            self.assertEqual(fingerprints(), initial)
