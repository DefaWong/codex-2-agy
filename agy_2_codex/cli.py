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
from .journal import check_offline, publish, rollback, stamp
from .reader import discover
from .verify import BUNDLED, binary_version, replay, validate_native, validate_storage
from .writer import Writer, databases, plan_projects, select, snapshot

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
            if not path.resolve(strict=True).is_relative_to(source / "antigravity/brain"):
                raise ValueError(f"External link in AGY data: {name}")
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
        for path in conv.brain_dir.rglob("*"):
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
        stats.update(mapped.stats)
    writer.finish()
    files = {rel: dict(sha256=assets.hashes[rel], mtime_ns=assets.mtimes[rel]) for rel in assets.files}
    for rel in files:
        if stamp(home / rel) is not None:
            raise ValueError(f"Destination asset already exists: {rel}")
    report.update(steps=sum(steps_by_type.values()), tool_pairs=steps_by_type[132],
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
            validate_storage(stage, home, ledger["threads"], ledger["assets"], live=True)
            checks = validate_native(stage, home, ledger["threads"], executable)
            checks.update(replay(stage, home, ledger["threads"], executable, prepare=False))
            return dict(status="verified", **checks)
        inventory = discover(source, args.manifest)
        with databases(stage, plan=plan) as conns:
            state, _, settings, catalog = conns
            selected, kept, deleted = select(inventory, state, home, ledger, stage)
            desktop = Desktop(state, settings, catalog, home)
            plan_projects(inventory, desktop, selected)
            new_projects = sorted(inventory.projects[k].name for k,v in desktop.projects.items() if v.new)
            report = dict(status="plan" if plan else "dry_run", skipped_forward=len(inventory.skipped),
                          already_imported=kept, kept_deleted=deleted,
                          main_chats=sum(not c.parent_id for c in selected),
                          children=sum(bool(c.parent_id) for c in selected),
                          projectless=sum(not c.parent_id and c.project_id==OUTSIDE for c in selected),
                          projectless_children=len(desktop.standalone)-len(desktop.workspaces),
                          projects_created=len(new_projects), new_projects=new_projects,
                          projects_reused=sum(not v.new for v in desktop.projects.values()),
                          working_directory_changes=[c.id for c in selected if c.cwd and not Path(c.cwd).is_dir()],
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
            ledger.setdefault("symlinks", {}).update(links)
            report["status"] = "committed"
            expected.update(inventory._source.stamps)
            report["run_id"] = publish(home, stage, records, expected=expected, agy_home=source,
                                       report=report, ledger=ledger, originals=originals, workspaces=desktop.workspaces)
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
