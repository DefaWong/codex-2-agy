"""Command line interface for direct, additive AGY → Codex migration."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from .assets import AssetStore
from .desktop import Desktop, OUTSIDE
from .journal import check_offline, publish, rollback, stamp, verify_workspace_files
from .reader import discover
from .verify import BUNDLED, binary_version, replay, validate_native, validate_storage
from .writer import Writer, databases, location, plan_projects, select, snapshot

ROOT = Path(__file__).resolve().parent.parent


def ledger_for(home, records, source):
    path = records / "ledger.json"
    expected = {path: stamp(path)}
    if expected[path] is None:
        if any((records / "runs").glob("*/ledger.json")):
            for journal in (records / "runs").glob("*/journal.json"):
                if json.loads(journal.read_bytes()).get("status") != "rolled_back":
                    raise ValueError("Missing migration ledger. Recover the previous run before continuing.")
        return dict(version=1, home=str(home), source=str(source), threads={}, assets={}), expected
    ledger = json.loads(path.read_bytes())
    if (ledger.get("version") != 1 or ledger.get("home") != str(home) or ledger.get("source") != str(source)
            or not isinstance(ledger.get("threads"), dict) or not isinstance(ledger.get("assets"), dict)):
        raise ValueError("Ledger belongs to another source or destination")
    return ledger, expected


def gather_originals(source, selected, inv):
    # Include auxiliary material (artifacts, screenshots, transcripts, etc.)
    # even when a native Codex card does not refer to it.
    originals, links = {}, {}
    def add(path):
        name = path.relative_to(source).as_posix()
        if path.is_symlink():
            # Symlinks are inert metadata, never followed, copied or recreated.
            # Replacing a link changes the tracked parent directory.
            inv._source.track(path.parent)
            links[name] = os.readlink(path)
        elif path.is_file():
            originals[name] = path
        elif not path.is_dir():
            raise ValueError(f"Non-regular input: {name}")
    add(source / "antigravity/conversation_summaries.db")
    for conv in selected:
        if conv.project_id != OUTSIDE:
            add(inv.projects[conv.project_id].path)
        for path in conv.dependencies():
            add(path)
        if conv.brain_dir.is_dir():
            pending = [conv.brain_dir]
            while pending:
                directory = pending.pop()
                inv._source.track(directory)
                for path in directory.iterdir():
                    if not path.is_symlink() and path.is_dir():
                        pending.append(path)
                    else:
                        add(path)
    return originals, links


def convert(stage, home, source, conns, selected, version, desktop, report):
    from .mapper import map_conversation

    assets = AssetStore(stage=stage, target_home=home, agy_home=source)
    writer = Writer(home, stage, conns, version, desktop)
    entries = {}
    stats = Counter()
    steps_by_type = Counter()
    for conv in selected:
        cwd, project = writer.location(conv)
        steps = conv.steps()
        steps_by_type.update(s.step_type for s in steps)
        mapped = map_conversation(conv, steps, cwd=cwd, assets=assets)
        entries[conv.id] = writer.write(conv, mapped, cwd, project)
        # Keep evidence locations in the private ledger, without printing
        # private messages, commands or file names to the terminal.
        recovered = {s.idx: s.recovery for s in steps if s.recovery}
        unresolved = {s.idx: len(s.missing_result_ids) for s in steps if s.missing_result_ids}
        if recovered:
            entries[conv.id]["cleared_steps"] = recovered
        if unresolved:
            entries[conv.id]["missing_tool_results"] = unresolved
        stats.update(mapped.stats)
    writer.finish()
    files = {rel: dict(sha256=assets.hashes[rel], mtime_ns=assets.mtimes[rel]) for rel in assets.files}
    for rel in files:
        if stamp(home / rel) is not None:
            raise ValueError(f"Destination asset already exists: {rel}")
    report.update(steps=sum(steps_by_type.values()), mapped_steps=stats["mapped_steps"],
                  skipped_cleared=stats["cleared_skipped"], tool_pairs=stats["call_outputs"],
                  user_inputs=steps_by_type[14], checkpoints=steps_by_type[23], media_files=len(files),
                  full_outputs=len(assets.outputs), mapping=dict(stats))
    return entries, files


def run(args):
    home, source, records = (p.expanduser().resolve() for p in
                             (args.codex_home, args.agy_home, args.state_dir))
    if any(p.is_relative_to(q) or q.is_relative_to(p)
           for p, q in ((home, source), (home, records), (source, records))):
        raise ValueError("Source, destination and records must be separate directories")
    if args.command == "rollback":
        rollback(home, records, args.run_id)
        return dict(status="rolled_back", run_id=args.run_id)
    plan = args.command == "plan"
    verify = args.command == "verify"
    apply = args.command == "migrate" and not args.dry_run
    if apply:
        check_offline(home, source)
    ledger, expected = ledger_for(home, records, source)
    if verify and not ledger["threads"]:
        raise ValueError("No migration recorded for this target")
    executable = getattr(args, "verify_with", BUNDLED).expanduser().absolute()
    version = binary_version(executable) if not plan else None
    with tempfile.TemporaryDirectory(prefix="agy-stage-") as tmp:
        stage = Path(tmp).resolve()
        expected.update(snapshot(home, stage, plan=plan))
        if verify:
            verify_workspace_files(home, ledger.get("workspace_files", {}))
            validate_storage(stage, home, ledger["threads"], ledger["assets"], live=True)
            checks = validate_native(stage, home, ledger["threads"], executable)
            checks.update(replay(stage, home, ledger["threads"], executable, prepare=False))
            return dict(status="verified", **checks)
        inventory = discover(source, args.manifest)
        with databases(stage, plan=plan) as conns:
            state, _, settings, catalog = conns
            # Never split an archived conversation from its children.
            archived = {c.root_id for c in inventory.conversations.values() if c.archived}
            selected, kept, deleted = select(inventory, state, home, ledger, stage, excluded_roots=archived)
            desktop = Desktop(state, settings, catalog, home)
            plan_projects(inventory, desktop, selected)
            new_projects = sorted(inventory.projects[k].name for k,v in desktop.projects.items() if v.new)
            report = dict(status="plan" if plan else "dry_run", skipped_forward=len(inventory.skipped),
                          skipped_archived_families=len(archived),
                          skipped_archived_threads=sum(c.root_id in archived for c in inventory.conversations.values()),
                          already_imported=kept, kept_deleted=deleted,
                          main_chats=sum(not c.parent_id for c in selected),
                          children=sum(bool(c.parent_id) for c in selected),
                          projectless=sum(not c.parent_id and c.project_id==OUTSIDE for c in selected),
                          projectless_children=len(desktop.standalone)-len(desktop.workspaces),
                          projects_created=len(new_projects), new_projects=new_projects,
                          projects_reused=sum(not v.new for v in desktop.projects.values()),
                          workspace_files=len(desktop.workspace_files),
                          workspace_bytes=sum(x["size"] for x in desktop.workspace_manifest.values()),
                          working_directory_changes=[c.id for c in selected if c.cwd and location(desktop, c)[0] != c.cwd],
                          estimated_project_dates=new_projects)
            if plan or not selected:
                if not selected:
                    report["status"] = "unchanged"
                inventory.verify_unchanged()
                return report
            entries, files = convert(stage, home, source, conns, selected, version, desktop, report)
        report.update(replay(stage, stage, entries, executable, prepare=True))
        validate_storage(stage, home, entries, files)
        report.update(validate_native(stage, stage, entries, executable))
        report.update(native_version=version, verified_times=len(entries))
        originals, links = gather_originals(source, selected, inventory)
        report.update(original_files=len(originals), original_symlinks=len(links))
        inventory.verify_unchanged()
        if apply:
            ledger["threads"].update(entries)
            ledger["assets"].update(files)
            ledger.setdefault("workspace_files", {}).update(desktop.workspace_manifest)
            ledger.setdefault("symlinks", {}).update(links)
            report["status"] = "committed"
            expected.update(inventory._source.stamps)
            report["run_id"] = publish(home, stage, records, expected=expected, agy_home=source,
                                       report=report, ledger=ledger, originals=originals, workspaces=desktop.workspaces,
                                       workspace_files=desktop.workspace_files)
        return report


def parser():
    p = argparse.ArgumentParser(prog="agy-2-codex", description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    for cmd in ("plan", "migrate", "verify", "rollback"):
        sub = commands.add_parser(cmd)
        sub.add_argument("--codex-home", type=Path, default=Path.home()/".codex")
        sub.add_argument("--agy-home", type=Path, default=Path.home()/".gemini",
                         help="Gemini home containing antigravity/ and config/")
        sub.add_argument("--state-dir", type=Path, default=ROOT/"migration_state_reverse")
        if cmd in ("plan", "migrate"):
            sub.add_argument("--manifest", type=Path, default=ROOT/"migration_state/manifest.json",
                             help="Original codex-2-agy manifest used to exclude prior imports")
        if cmd in ("migrate", "verify"):
            sub.add_argument("--verify-with", type=Path, default=BUNDLED)
        if cmd == "migrate":
            sub.add_argument("--dry-run", action="store_true",
                             help="Convert and validate privately, without publishing")
        if cmd == "rollback":
            sub.add_argument("--run-id", required=True)
    return p


def main():
    args = parser().parse_args()
    try:
        result = run(args)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"agy-2-codex: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
