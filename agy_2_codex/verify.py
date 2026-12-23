"""Independent SQLite, byte-boundary, attachment and native app-server checks."""
from __future__ import annotations

import json
import os
import queue
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from contextlib import closing, contextmanager
from pathlib import Path

from .desktop import compact, verify_desktop
from .journal import workspace_root
from .writer import STATE, HISTORY, INDEX, databases, hash_file

BUNDLED = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")


def environment(home):
    return {**{k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ},
            "HOME": str(home), "CODEX_HOME": str(home), "CODEX_SQLITE_HOME": str(home),
            "TMPDIR": str(home), "OTEL_SDK_DISABLED": "true", "NO_PROXY": "",
            "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
            "ALL_PROXY": "http://127.0.0.1:9"}


def binary_version(executable):
    with tempfile.TemporaryDirectory(prefix="agy-version-") as tmp:
        result = subprocess.run([str(executable), "--version"], env=environment(tmp), cwd=tmp,
                                capture_output=True, text=True, timeout=15, check=True)
        version = result.stdout.strip()
        if version != "codex-cli 0.177.1":
            raise ValueError("Expected the verified Codex Desktop reader 0.177.1")
        return version.split()[-1]


def check(condition, message):
    if not condition:
        raise ValueError(message)


def validate_storage(stage, home, entries, assets, *, live=False):
    file_root = home if live else stage
    def local(rel):
        path = file_root / rel
        check(path.resolve() == path and path.is_relative_to(file_root) and ".." not in path.parts,
              f"Unsafe target path: {rel}")
        return path
    for rel, spec in assets.items():
        path = local(rel)
        check(path.stat().st_mtime_ns == spec["mtime_ns"] and hash_file(path) == spec["sha256"],
              f"Attachment mismatch: {rel}")
    with (stage / INDEX).open(encoding="utf-8") as f:
        idx = {r["id"]: r for r in map(json.loads, filter(str.strip, f))}
    with databases(stage) as conns:
        state, history, settings, catalog = conns
        for db in conns:
            check(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "SQLite quick check failed")
            check(db.execute("PRAGMA foreign_key_check").fetchone() is None, "Foreign key check failed")
        verify_desktop(state, settings, catalog, entries, home, live)
        for tid, spec in entries.items():
            path = local(spec["relative"])
            check(path.stat().st_mtime_ns == spec["updated_ns"] and hash_file(path) == spec["rollout_sha256"],
                  f"Rollout bytes or mtime changed: {tid}")
            thread = state.execute("SELECT * FROM threads WHERE id=?", (tid,)).fetchone()
            check(thread and thread["project_id"] == spec["project"] and thread["cwd"] == spec["cwd"] and
                  thread["rollout_path"] == str(home / spec["relative"]) and
                  thread["history_mode"] == "paginated" and idx.get(tid, {}).get("thread_name") == thread["name"],
                  f"Thread/index mismatch: {tid}")
            for k in ("created", "updated", "recency"):
                ts = spec[k + "_ns"]
                check(thread[k + "_at_ms"] == ts // 10**6 and thread[k + "_at"] == ts // 10**9,
                      f"{k} time mismatch: {tid}")
            edge = state.execute("SELECT parent_thread_id FROM thread_spawn_edges WHERE child_thread_id=?",
                                 (tid,)).fetchone()
            check((edge[0] if edge else "") == spec["parent"], f"Wrong parent: {tid}")
            offsets = [0]
            with path.open("rb") as f:
                for n, line in enumerate(f):
                    event = json.loads(line)
                    check(event["ordinal"] == n, f"Bad rollout ordinal {tid}/{n}")
                    if n == 0:
                        check(event["type"] == "session_meta" and event["payload"]["id"] == tid,
                              f"Bad session metadata: {tid}")
                        check(event["payload"]["cwd"] == spec["cwd"], f"Bad rollout cwd: {tid}")
                        if not spec["project"]:
                            check(event["payload"]["runtime_workspace_roots"] == [str(workspace_root(home))],
                                  f"Bad standalone roots: {tid}")
                    offsets.append(offsets[-1] + len(line))
            row = history.execute("SELECT next_rollout_byte_offset,next_rollout_ordinal FROM "
                                  "thread_history_projection_state WHERE thread_id=?", (tid,)).fetchone()
            check(row and tuple(row) == (offsets[-1], len(offsets)-1), f"Bad history projection: {tid}")
            turns = {r["turn_id"]: r for r in history.execute("SELECT * FROM thread_turns WHERE thread_id=?", (tid,))}
            check(len(turns) == spec["turns"] > 0, f"Turn count mismatch: {tid}")
            for turn in turns.values():
                check(turn["rollout_byte_offset"] == offsets[turn["rollout_ordinal"]]
                      and turn["rollout_end_byte_offset"] == offsets[turn["rollout_end_ordinal"]+1],
                      f"Turn boundary mismatch: {tid}")
            ids = set()
            for item in history.execute("SELECT turn_id,item_id,rollout_ordinal FROM thread_items WHERE thread_id=?", (tid,)):
                turn = turns[item["turn_id"]]
                check(turn["rollout_ordinal"] <= item["rollout_ordinal"] <= turn["rollout_end_ordinal"],
                      f"Item outside turn: {tid}")
                ids.add(item["item_id"])
            check(len(ids) == spec["items"], f"Missing/duplicate items: {tid}")
            mapped = {int(k) for k in spec["step_map"]}
            skipped = {int(k) for k, reason in spec.get("cleared_steps", {}).items() if reason == "skipped"}
            check(mapped.isdisjoint(skipped) and mapped | skipped == set(range(spec["steps"])),
                  f"Missing source steps: {tid}")
            check(all(values for values in spec["step_map"].values()) and
                  {i for values in spec["step_map"].values() for i in values} == ids,
                  f"Source to item coverage mismatch: {tid}")


class RPC:
    def __init__(self, proc):
        self.proc = proc
        self.responses = queue.Queue()
        self.number = 0
        self.reader = threading.Thread(target=self.consume, daemon=True)
        self.reader.start()

    def consume(self):
        try:
            for line in self.proc.stdout:
                msg = json.loads(line)
                if "id" in msg:
                    self.responses.put(msg)
        finally:
            self.responses.put(None)

    def send(self, payload):
        self.proc.stdin.write(compact(payload).encode() + b"\n")
        self.proc.stdin.flush()

    def call(self, method, **params):
        self.number += 1
        self.send(dict(id=self.number, method=method, params=params))
        try:
            msg = self.responses.get(timeout=60)
        except queue.Empty as exc:
            raise RuntimeError(f"Native reader timeout: {method}") from exc
        if not msg or msg.get("id") != self.number:
            raise RuntimeError(f"Unexpected native reader reply: {method}")
        if "error" in msg:
            # Avoid leaking original conversations, tool parameters or file paths into the report.
            raise ValueError(f"Native reader rejected {method} for {params.get('threadId', '-')} "
                             f"(code {msg['error'].get('code')})")
        return msg["result"]

    def pages(self, method, **params):
        cursors = set()
        while True:
            page = self.call(method, **params)
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
            check(cursor not in cursors, f"Repeated pagination cursor: {method}")
            params["cursor"] = cursor
            cursors.add(cursor)


@contextmanager
def server(home, executable):
    (home / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\n[analytics]\nenabled=false\n[memories]\n'
        'generate_memories=false\nuse_memories=false\n', encoding="utf-8")
    with subprocess.Popen([str(executable), "app-server", "--stdio"], cwd=home, env=environment(home),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        rpc = RPC(proc)
        try:
            rpc.call("initialize", clientInfo={"name": "agy_migration_check", "version": "1.0"},
                     capabilities={"experimentalApi": True})
            rpc.send(dict(method="initialized", params={}))
            yield rpc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            rpc.reader.join(timeout=3)


def _isolated_db(stage, tmp, name, entries):
    # Only the new threads are needed. Reproduce SQLx schema and data on an
    # empty, disposable database. No other thread can point into the live home.
    tables = (["projects", "project_roots", "threads", "thread_spawn_edges"] if name == STATE else
              ["thread_turns", "thread_items", "thread_history_projection_state"])
    with closing(sqlite3.connect(tmp / name, uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS src", ((stage / name).as_uri()+"?immutable=1",))
        ddl = db.execute("SELECT sql FROM src.sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                         "ORDER BY type!='table'").fetchall()
        for (stmt,) in ddl:
            db.execute(stmt)
        db.execute("CREATE TEMP TABLE imported(tid TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO imported VALUES(?)", [(tid,) for tid in entries])
        for table in ["_sqlx_migrations", *tables]:
            col = {"threads": "id", "thread_spawn_edges": "child_thread_id"}.get(table, "thread_id")
            where = "" if table in ("projects", "project_roots", "_sqlx_migrations") else (
                f" WHERE {col} IN (SELECT tid FROM imported)")
            db.execute(f"INSERT INTO {table} SELECT * FROM src.{table}" + where)
        if name == STATE:
            for tid, spec in entries.items():
                db.execute("UPDATE threads SET rollout_path=? WHERE id=?", (str(tmp / spec["relative"]), tid))
        db.commit()


def _compare(item, actual, tid):
    expected = json.loads(item["item_json"])
    for key, col in (("startedAtMs", "started_at_ms"), ("completedAtMs", "completed_at_ms")):
        expected[key] = item[col]
    # Presence of default null optionals varies across app-server endpoints.
    differences = {k for k in set(expected) | set(actual) if expected.get(k) != actual.get(k)}
    check(not differences, f"Native {item['item_type']} differs: {tid} at {item['rollout_ordinal']} "
          f"fields {sorted(differences)}")


def _read_one(rpc, db, tid, spec):
    thread = rpc.call("thread/read", threadId=tid, includeTurns=False)["thread"]
    check(thread["id"] == tid and thread.get("projectId") == spec["project"], f"Native thread mismatch {tid}")
    check((thread.get("parentThreadId") or "") == spec["parent"], f"Native parent mismatch: {tid}")
    check(thread.get("cwd") == spec["cwd"], f"Native workspace mismatch: {tid}")
    for key in ("created", "updated", "recency"):
        check(thread.get(key + "At") == spec[key + "_ns"] // 10**9, f"Native {key} mismatch: {tid}")
    history = list(db.execute("SELECT * FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal", (tid,)))
    items = list(db.execute("SELECT * FROM thread_items WHERE thread_id=? ORDER BY rollout_ordinal", (tid,)))
    pos = 0
    turns = 0
    for turn in rpc.pages("thread/turns/list", threadId=tid, limit=10, sortDirection="asc", itemsView="full"):
        row = history[turns]
        check(all(turn.get(k) == row[col] for k, col in (
            ("id", "turn_id"), ("status", "status"), ("startedAt", "started_at"),
            ("completedAt", "completed_at"), ("durationMs", "duration_ms"), ("rootTurnId", "root_turn_id"))),
            f"Native turn mismatch: {tid} turn {turns}")
        for actual in turn["items"]:
            check(pos < len(items) and items[pos]["turn_id"] == turn["id"], f"Native item order mismatch: {tid}")
            _compare(items[pos], actual, tid)
            pos += 1
        turns += 1
    check(turns == spec["turns"] and pos == spec["items"], f"Native history count mismatch: {tid}")
    pos = 0
    for entry in rpc.pages("thread/items/list", threadId=tid, limit=100, sortDirection="asc"):
        check(pos < len(items) and entry["turnId"] == items[pos]["turn_id"], f"Item page mismatch: {tid}")
        _compare(items[pos], dict(entry["item"], startedAtMs=entry.get("startedAtMs"),
                                  completedAtMs=entry.get("completedAtMs")), tid)
        pos += 1
    check(pos == len(items), f"Incomplete item page: {tid}")


def validate_native(stage, files, entries, executable):
    with tempfile.TemporaryDirectory(prefix="agy-native-") as tmpdir:
        tmp = Path(tmpdir).resolve()
        for name in (STATE, HISTORY):
            _isolated_db(stage, tmp, name, entries)
        for spec in entries.values():
            rel = spec["relative"]
            (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(files / rel, tmp / rel)
        groups = {}
        with closing(sqlite3.connect((stage / HISTORY).as_uri()+"?immutable=1", uri=True)) as db, server(tmp, executable) as rpc:
            db.row_factory = sqlite3.Row
            for tid, spec in entries.items():
                _read_one(rpc, db, tid, spec)
                if not spec["parent"]:
                    groups.setdefault((spec["project"], spec["archived"]), set()).add(tid)
            for (pid, archived), wanted in groups.items():
                if pid:
                    project = rpc.call("project/read", projectId=pid)["project"]
                    check(project["id"] == pid, f"Missing native project: {pid}")
                found = [t["id"] for t in rpc.pages("thread/list", projectId=pid, limit=100, archived=archived,
                         modelProviders=[], useStateDbOnly=True, sourceKinds=["vscode"], sortKey="recency_at")]
                ordered = [tid for tid in found if tid in wanted]
                check(set(ordered) == wanted and len(ordered) == len(wanted), f"Missing native project threads: {pid}")
                times = [entries[tid]["recency_ns"] // 10**6 for tid in ordered]
                check(times == sorted(times, reverse=True), f"Incorrect recency order: {pid}")
            for archived in {key[1] for key in groups}:
                visible = [t["id"] for t in rpc.pages("thread/list", limit=100, archived=archived,
                           modelProviders=[], useStateDbOnly=True, sourceKinds=["vscode"], sortKey="recency_at")]
                expected = {tid for tid, spec in entries.items()
                            if not spec["parent"] and spec["archived"] == archived}
                check(set(visible) == expected and len(visible) == len(expected),
                      "Unexpected child or missing main conversation in the native list")
                recency = [entries[tid]["recency_ns"] // 10**6 for tid in visible]
                check(recency == sorted(recency, reverse=True), "Incorrect global conversation order")
        for spec in entries.values():
            check(hash_file(tmp / spec["relative"]) == spec["rollout_sha256"], "Native reader changed rollout")
        return dict(native_threads=len(entries), native_turns=sum(s["turns"] for s in entries.values()),
                    native_items=sum(s["items"] for s in entries.values()),
                    native_main_chats=sum(len(group) for group in groups.values()))


def _compare_projection(db, rebuilt, tid, *, prepare):
    """Check a reconstruction from only the raw JSONL, including byte boundaries."""
    for table in ("thread_turns", "thread_items"):
        sql = f"SELECT * FROM {table} WHERE thread_id=? ORDER BY rollout_ordinal"
        expected = db.execute(sql, (tid,))
        actual = rebuilt.execute(sql, (tid,))
        for row in expected:
            other = actual.fetchone()
            check(other is not None, f"Missing native projection in {tid}/{table}")
            left, right = dict(row), dict(other)
            if table == "thread_items":
                # Codex synthesizes created_at_ms from the item start when replaying.
                # Preserve AGY's independent creation time in the real paginated DB.
                left["created_at_ms"] = left["started_at_ms"]
                wanted = json.loads(left.pop("item_json"))
                found = json.loads(right.pop("item_json"))
                if prepare and wanted["type"] == "commandExecution":
                    # Use this exact Desktop version's command preview quoting
                    # and masking. Never alter the original command in the rollout.
                    for field in ("command", "commandActions"):
                        wanted[field] = found[field]
                    db.execute("UPDATE thread_items SET item_json=? WHERE thread_id=? AND turn_id=? AND item_id=?",
                               (compact(wanted), tid, row["turn_id"], row["item_id"]))
                diff = {k for k in set(wanted) | set(found) if wanted.get(k) != found.get(k)}
                check(not diff, f"Rebuilt {wanted['type']} mismatch in {tid}/{row['rollout_ordinal']} {sorted(diff)}")
            else:
                for record in (left, right):
                    if record.get("error_json"):
                        record["error_json"] = json.loads(record["error_json"])
            diff = {k for k in set(left) | set(right) if left.get(k) != right.get(k)}
            check(not diff, f"Rebuilt {table} mismatch in {tid}/{row['rollout_ordinal']} {sorted(diff)}")
        check(actual.fetchone() is None, f"Extra native projection in {tid}/{table}")


def replay(stage, files, entries, executable, *, prepare):
    """Make the bundled reader actually deserialize each rollout in a disposable home.

    No source or destination databases, plugins or credentials are provided to
    the server. A fork causes paginated history to be rebuilt from the file.
    No turn is submitted and all forks disappear with their private directories.
    """
    ids = list(entries)
    resumed = 0
    with closing(sqlite3.connect(stage / HISTORY)) as db:
        db.row_factory = sqlite3.Row
        for n in range(0, len(ids), 8):
            batch = ids[n:n + 8]
            with tempfile.TemporaryDirectory(prefix="agy-replay-") as tmpdir:
                tmp = Path(tmpdir).resolve()
                for tid in batch:
                    rel = entries[tid]["relative"]
                    (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(files / rel, tmp / rel)
                with server(tmp, executable) as rpc:
                    for tid in batch:
                        forked = rpc.call("thread/fork", threadId=tid, cwd=str(tmp),
                                          approvalPolicy="on-request", sandbox="read-only")
                        check(forked["thread"]["id"] != tid, f"Fork returned original thread: {tid}")
                        with closing(sqlite3.connect((tmp / HISTORY).as_uri() + "?mode=ro", uri=True)) as replay_db:
                            replay_db.row_factory = sqlite3.Row
                            _compare_projection(db, replay_db, tid, prepare=prepare)
                        if not entries[tid]["parent"] and not entries[tid]["archived"]:
                            result = rpc.call("thread/resume", threadId=tid, cwd=str(tmp),
                                              runtimeWorkspaceRoots=[str(tmp)], approvalPolicy="on-request",
                                              sandbox="read-only")
                            check(result["thread"]["id"] == tid and result["thread"]["turns"],
                                  f"No resumable history in isolated reader for {tid}")
                            resumed += 1
            db.commit()
    return {"native_replayed": len(ids), "native_resumed": resumed}
