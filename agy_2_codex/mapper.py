"""Emit both Codex projections from the same ordered, validated AGY steps.

Response items contain the conversation a resumed model sees. ItemCompleted
events and thread_items contain the corresponding desktop presentation. Never
import an AGY system prompt as a Codex system or developer instruction.
"""
from __future__ import annotations

import json
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .assets import AssetStore, Attachment
from .reader import Conversation, Media, Step, many, one, string

_MS = 1_000_000
_SEC = 1_000_000_000
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"


def map_agy_model_to_codex(model: str | None) -> str:
    """Map an Antigravity model slug to its equivalent Codex tier model."""
    raw = (model or "").strip()
    if not raw:
        return DEFAULT_CODEX_MODEL
    lower = raw.lower()
    if lower.startswith(("gpt-", "codex-")):
        return raw
    if "carbon" in lower or lower.startswith("claude-opus"):
        return "gpt-6.2-astra"
    if "hydrogen" in lower or "flash" in lower or lower.startswith("claude-haiku"):
        return "gpt-6-luna"
    if "neon" in lower or lower.startswith(("gemini", "claude-sonnet", "claude-")):
        return "gpt-6.2-sol"
    return raw


@dataclass
class Mapped:
    events: list[dict] = field(default_factory=list)
    turns: list[dict] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)
    first_user: str = ""
    tokens: int = 0
    model: str | None = None
    stats: Counter = field(default_factory=Counter)
    step_map: dict[int, list[str]] = field(default_factory=dict)


def _iso(ns: int) -> str:
    sec, rem = divmod(ns, _SEC)
    return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{rem:09d}Z"


def _id(cid: str, idx: int, component: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"agy://{cid}/steps/{idx}/{component}"))


def _end(s: Step) -> int:
    return s.completed_ns or s.started_ns or s.created_ns


def _duration(s: Step) -> tuple[dict, int]:
    ns = max(0, _end(s) - (s.started_ns or s.created_ns))
    return {"secs": ns // _SEC, "nanos": ns % _SEC}, ns // _MS


def _diff(payload: bytes) -> str:
    """Build standard hunks from AGY's expanded stream without realigning edits."""
    hunks = []
    for block in many(payload, 3):
        patch = one(block, 3)
        old = new = one(block, 1, 0)
        lines, spans = [], []
        for raw in many(patch, 3):
            kind = one(raw, 2, 0)
            if kind not in (1, 2, 3):
                raise ValueError("Unrecognized AGY file edit line")
            prefix = {1: "+", 2: "-", 3: " "}[kind]
            lines.append((old, new, prefix + string(raw, 1) + "\n"))
            old += kind != 1
            new += kind != 2
            if kind != 3:
                left, right = max(len(lines) - 4, 0), len(lines) + 3
                if spans and left <= spans[-1][1]:
                    spans[-1][1] = right
                else:
                    spans.append([left, right])
        for start, stop in spans:
            a, b, _ = lines[start]
            section = lines[start:stop]
            acount = sum(row[2][0] != "+" for row in section)
            bcount = sum(row[2][0] != "-" for row in section)
            hunks.append(f"@@ -{a + bool(acount)},{acount} +{b + bool(bcount)},{bcount} @@\n")
            hunks.extend(row[2] for row in section)
    return "".join(hunks)


def _input(text: str, attachments: list[Attachment]) -> tuple[list, list, list]:
    # The core rollout, public desktop schema, and Responses schema differ.
    raw, ui, model = [], [], []
    if text:
        part = {"type": "text", "text": text, "text_elements": []}
        raw.append(part)
        ui.append(part)
        model.append({"type": "input_text", "text": text})
    for media in attachments:
        path = str(media.path)
        if media.mime.startswith("image/"):
            raw.append({"type": "local_image", "path": path})
            ui.append({"type": "localImage", "path": path, "detail": None})
            model.extend([{"type": "input_text", "text": f'<image path="{path}">'},
                          {"type": "input_image", "image_url": media.data_url, "detail": "original"},
                          {"type": "input_text", "text": "</image>"}])
        else:
            part = {"type": "mention", "name": media.name, "path": path}
            raw.append(part)
            ui.append(part)
            model.append({"type": "input_text", "text": path})
    return raw, ui, model


def _output(text: str, attachments: list[Attachment]) -> str | list:
    if not attachments:
        return text
    parts = [{"type": "input_text", "text": text}] if text else []
    for media in attachments:
        if media.mime.startswith("image/"):
            parts.append({"type": "input_image", "image_url": media.data_url})
        else:
            parts.append({"type": "input_text", "text": str(media.path)})
    return parts


def _tool_card(s: Step, cwd: str, assets: list[Attachment], output: str) -> tuple[dict, dict]:
    """Return core TurnItem and desktop ThreadItem. Preserve exact args in the call."""
    call = s.call
    assert call is not None
    name, ident = call.name, call.id
    args = json.loads(call.arguments_json)
    payload = s.tool_payload
    duration, ms = _duration(s)
    ok = s.status == 3
    status = "completed" if ok else "failed"
    if name == "run_command":
        cmd = string(payload, 6) or args["CommandLine"]
        directory = string(payload, 7) or cwd
        code = one(payload, 1, 0) if s.tool_type == "RunCommand" else None
        if code is not None and code >= 2**63:
            code -= 2**64
        if code:
            status = "failed"
        if s.status == 6 and code is None:
            status = "declined"
        shell = string(payload, 5)
        argv = [shell, "-c", cmd] if shell else [cmd]
        raw = dict(type="CommandExecution", id=ident, command=argv, cwd=Path(directory).as_uri(),
                   source="agent", status=status, parsed_cmd=[dict(type="unknown", cmd=cmd)],
                   aggregated_output=output, exit_code=code, duration=duration)
        ui = dict(type="commandExecution", id=ident, pluginId=None, scriptPath=None,
                  command=cmd, cwd=directory, processId=None, source="agent", status=status,
                  commandActions=[dict(type="unknown", command=cmd)], aggregatedOutput=output,
                  exitCode=code, durationMs=ms)
        return raw, ui
    if s.tool_type == "FileEdit":
        path = string(payload, 2)
        kind = one(payload, 1, 0)
        if kind == 1 and isinstance(args.get("Content"), str):
            diff = args["Content"]
            change = dict(type="add", content=diff)
            descriptor = dict(type="add")
        elif kind in (1, 2, 3):
            diff = _diff(payload)
            change = dict(type="update", unified_diff=diff, move_path=None)
            descriptor = dict(type="update", move_path=None)
        else:
            raise ValueError("Unknown file edit kind")
        raw = dict(type="FileChange", id=ident, changes={path: change}, status=status,
                   stdout=output if ok else "", stderr="" if ok else output)
        return raw, dict(type="fileChange", id=ident, status=status,
                         changes=[dict(path=path, kind=descriptor, diff=diff)])
    if s.tool_type == "SearchWeb" and ok:
        query = string(payload, 1) or args["query"]
        results = []
        for hit in many(payload, 3):
            results.append(dict(type="text_result", ref_id=string(hit, 1), url=string(hit, 3),
                                title=string(hit, 4), snippet=string(hit, 7)))
        fields = dict(id=ident, query=query, action=dict(type="search", queries=[query], query=None),
                      results=results)
        return dict(type="Extension", kind="web.search", **fields), dict(type="webSearch", **fields)
    if s.tool_type == "McpTool":
        spec = one(payload, 2)
        fields = dict(id=ident, server=string(payload, 1) or args["ServerName"],
                      tool=string(spec, 2) or args["ToolName"], status=status,
                      arguments=args["Arguments"])
        result = [dict(type="text", text=output)]
        raw = dict(type="McpToolCall", **fields, duration=duration,
                   result=dict(content=result, isError=not ok))
        ui = dict(type="mcpToolCall", **fields, durationMs=ms, readOnlyHint=None, error=None,
                  environmentId=None, appContext=None, mcpAppUi=None, pluginId=None,
                  result=dict(content=result, structuredContent=None, _meta=None))
        return raw, ui
    if s.child_id:
        fields = dict(id=ident, kind="started", model=args.get("Model"))
        path = "/root/" + s.child_id.replace("-", "")
        return (dict(type="SubAgentActivity", **fields, agent_thread_id=s.child_id, agent_path=path,
                     reasoning_effort=None),
                dict(type="subAgentActivity", **fields, agentThreadId=s.child_id, agentPath=path,
                     reasoningEffort=None))
    if name == "generate_image" and ok and len(assets) == 1:
        media = assets[0]
        fields = dict(id=ident, status=status, result=media.base64, savedPath=str(media.path),
                      transparentBackground=False, failure=None, generationId=None,
                      revisedPrompt=string(payload, 1) or args.get("Prompt"))
        return (dict(type="Extension", kind="image_gen.generation", **fields),
                dict(type="imageGeneration", **fields))
    if name == "read_file" and ok and len(assets) == 1 and assets[0].mime.startswith("image/"):
        path = str(assets[0].path)
        return (dict(type="ImageView", id=ident, path=assets[0].path.as_uri()),
                dict(type="imageView", id=ident, path=path))
    # A dynamic card is a historical record. It never registers a live tool.
    fields = dict(id=ident, namespace=None, tool=name, arguments=args, status=status, success=ok)
    content = [dict(type="inputText", text=output)] if output else []
    for media in assets:
        if media.mime.startswith("image/"):
            content.append(dict(type="inputImage", imageUrl=media.data_url))
        else:
            content.append(dict(type="inputText", text=str(media.path)))
    return (dict(type="DynamicToolCall", **fields, content_items=content, duration=duration),
            dict(type="dynamicToolCall", **fields, contentItems=content, durationMs=ms))


class _Builder:
    def __init__(self, conv: Conversation, cwd: str, assets: AssetStore):
        self.conv, self.cwd, self.assets = conv, cwd, assets
        self.mapped = Mapped()
        self.usage = Counter()
        self.turn_usage = Counter()
        self.turn = {}
        self.pending = {}
        self.ids = set()
        self.requests = []
        self.latest_usage = None

    def emit(self, ns: int, payload: dict, category: str = "event_msg") -> int:
        ordinal = len(self.mapped.events) + 1  # writer prepends session_meta
        self.mapped.events.append(dict(timestamp=_iso(ns), ordinal=ordinal, type=category, payload=payload))
        return ordinal

    def response(self, s: Step, payload: dict):
        payload["internal_chat_message_metadata_passthrough"] = {
            "turn_id": self.turn["turn_id"], "create_time": s.created_ns / _SEC}
        self.emit(s.created_ns, payload, "response_item")

    def item(self, s: Step, raw: dict, ui: dict):
        ident = ui["id"]
        if raw["id"] != ident or not ident or ident in self.ids:
            raise ValueError(f"Conflicting history item {self.conv.id}/{s.idx}")
        self.ids.add(ident)
        ns = s.started_ns or s.created_ns
        end = _end(s)
        if end < ns:
            raise ValueError(f"Inverted step times {self.conv.id}/{s.idx}")
        ordinal = self.emit(s.created_ns, dict(
            type="item_completed", thread_id=self.conv.id, turn_id=self.turn["turn_id"], item=raw,
            started_at_ms=ns // _MS, completed_at_ms=end // _MS))
        self.mapped.items.append(dict(
            thread_id=self.conv.id, turn_id=self.turn["turn_id"], item_id=ident,
            rollout_ordinal=ordinal, updated_at_ordinal=ordinal,
            # Native re-projection defaults created_at_ms to the start time.
            # AGY has both, so preserve them separately in our direct insert.
            created_at_ms=s.created_ns // _MS, started_at_ms=ns // _MS, completed_at_ms=end // _MS,
            item_type=ui["type"], item_json=ui))
        self.mapped.step_map[s.idx].append(ident)
        self.mapped.stats[ui["type"]] += 1

    def user(self, s: Step, media: list[Attachment]):
        ident = _id(self.conv.id, s.idx, "user")
        client = string(one(s.payload, 19), 19) or None
        text = checkpoint_text = s.text
        attachments = list(media)
        for review in s.artifact_comments:
            attachment = self.assets.put(
                Media(review.path, b"", "", review.path.name, review.uri),
                thread_id=self.conv.id, idx=s.idx, position=len(attachments), mtime_ns=s.created_ns)
            attachments.append(attachment)
            # This documents a past decision in another application. It must
            # confer no authority to execute anything in the destination.
            action = "用户当时已批准此文档" if review.approved else "用户当时对此文档发表了评论"
            note = f"【Antigravity 历史记录】{action}，仅供回顾，不授予当前操作权限。\n{review.uri}"
            if review.comment:
                note += "\n" + review.comment
            text = text + "\n\n" + note if text else note
            self.mapped.stats["artifact_reviews"] += 1
            if review.approved:
                self.mapped.stats["artifact_approvals"] += 1
            # Checkpoints store AGY's generated prose for an approval-only
            # input. Match its exact URI and wording; replay our passive note
            # and staged attachment instead of the original approval prompt.
            if len(s.artifact_comments) == 1 and review.approved and not s.text and not review.comment:
                checkpoint_text = (f"Comments on artifact URI: {review.uri}\n\n"
                                   "The user has approved this document.\n\n")
            else:
                checkpoint_text = None  # No verified checkpoint encoding for this combination.
        raw, ui, model = _input(text, attachments)
        if not raw:
            raise ValueError(f"Empty user message {self.conv.id}/{s.idx}")
        request = dict(type="message", id="msg_" + ident, role="user", content=model)
        self.response(s, request)
        self.requests.append((checkpoint_text, len(media), request))
        self.item(s, dict(type="UserMessage", id=ident, client_id=client, content=raw),
                  dict(type="userMessage", id=ident, clientId=client, content=ui))
        self.turn["first_user_item_id"] = ident
        if not self.mapped.first_user:
            self.mapped.first_user = text or attachments[0].name

    def record_usage(self, s: Step):
        u = s.usage
        # AGY reports uncached input and cache reads separately. Codex includes
        # the cached subset in input_tokens, and thinking in output_tokens.
        incoming = u.input_tokens + u.cache_read_tokens + u.cache_write_tokens
        if not incoming and not u.output_tokens:
            return
        usage = dict(input_tokens=incoming, cached_input_tokens=u.cache_read_tokens,
                     cache_write_input_tokens=u.cache_write_tokens, output_tokens=u.output_tokens,
                     reasoning_output_tokens=u.thinking_output_tokens, total_tokens=incoming + u.output_tokens)
        self.turn_usage.update(usage)
        self.usage.update(usage)
        self.latest_usage = dict(
            thread_id=self.conv.id, session_id=self.conv.root_id or self.conv.id,
            turn_id=self.turn["turn_id"], root_turn_id=self.turn["root_turn_id"],
            response_id=u.response_id or u.message_id or _id(self.conv.id, s.idx, "response"),
            model=map_agy_model_to_codex(s.model), usage=usage,
            turn_token_usage=dict(self.turn_usage), thread_token_usage=dict(self.usage))
        self.emit(_end(s), self.latest_usage, "token_usage_record")

    def planner(self, s: Step, final: bool):
        if s.media:
            raise ValueError(f"Unexpected inline planner media at {self.conv.id}/{s.idx}")
        if s.thinking:
            ident = "rs_" + _id(self.conv.id, s.idx, "reasoning")
            self.item(s, dict(type="Reasoning", id=ident, summary_text=[s.thinking], raw_content=[]),
                      dict(type="reasoning", id=ident, summary=[s.thinking], content=[]))
        if s.text:
            ident = "msg_" + _id(self.conv.id, s.idx, "message")
            phase = "final_answer" if final else "commentary"
            display = s.text
            # Rebase structured, validated local links only. Preserve the exact
            # historical assistant text in the model-facing response item.
            for pos, (link, source) in enumerate(s.links.items()):
                attachment = self.assets.put(
                    Media(source, b"", "", source.name, link), thread_id=self.conv.id,
                    idx=s.idx, position=pos, mtime_ns=s.created_ns)
                dest = attachment.path.as_uri() + "".join(link.partition("#")[1:])
                display = display.replace("](" + link + ")", "](" + dest + ")")
                self.mapped.stats["artifact_links"] += 1
            self.item(s, dict(type="AgentMessage", id=ident, phase=phase,
                              content=[dict(type="Text", text=display)]),
                      dict(type="agentMessage", id=ident, text=display, phase=phase, moderation=None,
                           memoryCitation=None, delivery=None, questions=None))
            self.response(s, dict(type="message", id=ident, role="assistant", status="completed",
                                  content=[dict(type="output_text", text=s.text)], phase=phase))
            if final:
                self.turn["final_agent_item_id"] = ident
        for call in s.calls:
            if call.id in self.pending or call.id in self.ids:
                raise ValueError(f"Repeated tool call {self.conv.id}/{s.idx}")
            if call.id in s.missing_result_ids:
                if s.status not in (6, 7):
                    raise ValueError(f"Unexpected missing tool result {self.conv.id}/{s.idx}")
                # Only an interrupted planner's intent is known. A passive
                # record keeps the original argument string without emitting
                # a resumable function call or inventing a success/failure.
                detail = dict(id=call.id, name=call.name, arguments_json=call.arguments_json,
                              planner_status="canceled" if s.status == 6 else "error")
                output = ("【Antigravity 历史记录】原始工具结果缺失，执行状态未知。\n"
                          + json.dumps(detail, ensure_ascii=False))
                self.passive_output(s, call.id, "antigravity_missing_tool_result", output)
                self.mapped.stats["missing_tool_results"] += 1
                continue
            self.pending[call.id] = (call, s.idx)
            self.response(s, dict(type="function_call", id="fc_" + call.id, call_id=call.id,
                                  name=call.name, arguments=call.arguments_json, status="completed"))
            self.mapped.stats["calls"] += 1
        self.record_usage(s)

    def generic(self, s: Step, media: list[Attachment]):
        if not s.call or s.call.id not in self.pending:
            raise ValueError(f"Unpaired tool output {self.conv.id}/{s.idx}")
        call, planner_idx = self.pending.pop(s.call.id)
        if call != s.call:
            raise ValueError(f"Tool provenance mismatch {self.conv.id}/{s.idx}")
        if s.output_path:
            self.assets.check_output(s.output_path, s.text)
            self.mapped.stats["external_outputs"] += 1
        output = s.text
        if s.error and s.error not in output:
            output += ("\n" if output else "") + s.error
        if not output and s.status != 3:
            output = {4: "Invalid", 6: "Canceled", 7: "Error"}[s.status]
        self.item(s, *_tool_card(s, self.cwd, media, output))
        self.mapped.step_map[planner_idx].append(call.id)
        self.response(s, dict(type="function_call_output", id="fco_" + call.id, call_id=call.id,
                              output=_output(output, media)))
        self.mapped.stats["call_outputs"] += 1
        if s.status != 3:
            self.mapped.stats[{4: "invalid", 6: "canceled", 7: "errors"}[s.status]] += 1

    def context(self, s: Step, media: list[Attachment]):
        ident = _id(self.conv.id, s.idx, "context")
        if s.step_type == 23:
            if not s.text or self.pending:
                raise ValueError(f"Unusable compaction boundary {self.conv.id}/{s.idx}")
            summary = dict(type="message", role="assistant", id="msg_" + ident,
                           content=[dict(type="output_text", text=s.text)])
            # AGY carries recent user requests separately from session_summary.
            # Replay the original converted inputs so retained images use the same
            # permanent paths and content as the pre-compaction turns.
            checkpoint = one(s.payload, 30)
            captured = [(string(x, 1), len(many(x, 2))) for x in many(checkpoint, 30)]
            retained = self.requests[-len(captured):] if captured else []
            if (one(checkpoint, 12, s.idx) != s.idx
                    or [(text, n) for text, n, _ in retained] != captured):
                raise ValueError(f"Unsupported checkpoint range or inputs {self.conv.id}/{s.idx}")
            replacement = [request for _, _, request in retained] + [summary]
            self.emit(s.created_ns, dict(message=s.text, replacement_history=replacement,
                                         latest_token_usage_record=self.latest_usage), "compacted")
            self.mapped.stats["retained_requests"] += len(retained)
            self.item(s, dict(type="ContextCompaction", id=ident), dict(type="contextCompaction", id=ident))
            return
        # Use passive, named outputs, never live system/developer messages.
        name = "error" if s.step_type == 17 else string(one(s.payload, 114), 3) or "system_message"
        self.passive_output(s, "fco_" + ident, name, _output(s.text, media))

    def passive_output(self, s: Step, ident: str, name: str, output: str | list):
        fields = dict(id=ident, name=name, namespace=None, output=output)
        self.item(s, dict(type="FunctionCallOutput", **fields), dict(type="functionCallOutput", **fields))
        self.response(s, dict(type="function_call_output", **fields))

    def add_turn(self, steps: list[Step], last: bool):
        first = steps[0]
        start = first.created_ns
        end = max(max(_end(s), s.created_ns) for s in steps)
        tid = _id(self.conv.id, first.idx, "turn")
        self.turn_usage.clear()
        begin = self.emit(start, dict(type="task_started", turn_id=tid, root_turn_id=tid, started_at=start // _SEC,
                                      model_context_window=None, collaboration_mode_kind="default"))
        self.turn = dict(thread_id=self.conv.id, turn_id=tid, root_turn_id=tid, client_turn_id=None,
                         rollout_ordinal=begin, rollout_byte_offset=None, rollout_end_byte_offset=None,
                         first_user_item_id=None, final_agent_item_id=None, error_json=None)
        if self.conv.parent_id and not self.mapped.turns and self.conv.agent_prompt:
            # A delegated task is part of model context but isn't an additional
            # human-authored item in the child conversation.
            self.response(first, dict(type="message", role="user", id="msg_" + tid,
                                      content=[dict(type="input_text", text=self.conv.agent_prompt)]))
        for s in steps:
            self.mapped.step_map[s.idx] = []
            media = [self.assets.put(m, thread_id=self.conv.id, idx=s.idx, position=pos,
                                     mtime_ns=s.created_ns, generated=s.tool_type == "GenerateImage")
                     for pos, m in enumerate(s.media)]
            self.mapped.stats["media"] += len(media)
            if s.step_type == 14:
                self.user(s, media)
            elif s.step_type == 15:
                self.planner(s, s is steps[-1] and not s.calls)
            elif s.step_type == 132:
                self.generic(s, media)
            elif s.step_type in (101, 17, 23):
                self.context(s, media)
            else:
                raise ValueError(f"Unexpected step {self.conv.id}/{s.idx}")
        if self.pending:
            raise ValueError(f"Unresolved calls at turn boundary {self.conv.id}/{first.idx}")
        times = dict(started_at=start // _SEC, completed_at=end // _SEC, duration_ms=(end-start) // _MS)
        event = dict(turn_id=tid, root_turn_id=tid, **times)
        if last and self.conv.termination == 2:
            status = "interrupted"
            event.update(type="turn_aborted", reason="interrupted")
        else:
            status = "completed"
            event.update(type="task_complete", last_agent_message=steps[-1].text
                         if self.turn["final_agent_item_id"] else None)
            if steps[-1].step_type == 17:
                status = "failed"
                error = steps[-1].text
                event["error"] = dict(message=error, codex_error_info=None)
                self.turn["error_json"] = json.dumps(dict(message=error, codexErrorInfo=None,
                                                        additionalDetails=None, misalignment=None),
                                                      ensure_ascii=False, separators=(",", ":"))
        self.turn.update(**times, status=status, rollout_end_ordinal=self.emit(end, event))
        self.mapped.turns.append(self.turn)


def map_conversation(conv: Conversation, steps: list[Step], *, cwd: str, assets: AssetStore) -> Mapped:
    if not steps or len(steps) != conv.step_count or any(s.idx != i for i, s in enumerate(steps)):
        raise ValueError(f"Invalid source sequence for {conv.id}")
    builder = _Builder(conv, cwd, assets)
    for s in steps:
        if s.recovery:
            builder.mapped.stats["cleared_steps"] += 1
            builder.mapped.stats["cleared_" + s.recovery] += 1
    kept = [s for s in steps if s.recovery != "skipped"]
    if not kept:
        raise ValueError(f"No readable history for {conv.id}")
    # Turn boundaries use positions in the filtered list. IDs and step_map
    # continue to use the original AGY indices, including after a gap.
    starts = [0] + [i for i, s in enumerate(kept) if i and s.step_type == 14] + [len(kept)]
    for start, end in zip(starts, starts[1:]):
        builder.add_turn(kept[start:end], end == len(kept))
    mapped = builder.mapped
    if any(not value or not set(value).issubset(builder.ids) for value in mapped.step_map.values()):
        raise ValueError(f"Missing source step mapping for {conv.id}")
    mapped.stats["steps"] = len(steps)
    mapped.stats["mapped_steps"] = len(kept)
    mapped.stats["turns"] = len(mapped.turns)
    mapped.stats["items"] = len(mapped.items)
    mapped.tokens = builder.usage["total_tokens"]
    mapped.model = builder.latest_usage["model"] if builder.latest_usage else None
    return mapped
