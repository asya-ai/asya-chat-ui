from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable

import anyio
from json_repair import loads as repair_json_loads

from app.services.langchain_runtime.tool_adapters import LangChainToolExecutor
from app.services.mcp import mcp_source_items_from_tool_result
from app.services.providers.base import ChatUsage
from app.services.tools.image_tool import image_usage_token_fields
from app.services.tools.previews import (
    tool_call_action_summary,
    tool_call_input_preview,
    tool_call_output_preview,
)
from app.services.tools.registry import ToolRegistry, ToolResult

logger = logging.getLogger(__name__)

WEB_SCRAPE_ANSWER_MARKDOWN_LIMIT = 12000


# Phrases that announce work the model has not done yet ("Let me check…", "Apskatīšu…").
_INTENT_PATTERNS = re.compile(
    r"(\b(let me|let's|i'll|i will|i am going to|i'm going to|i need to|next,? i|now i|"
    r"first,? i|i'll now|i will now|going to (check|look|search|read|open|review|analy[sz]e))\b"
    r"|\b(es )?(tagad |vispirms |vēl )?(apskatīšu|pārbaudīšu|izpētīšu|meklēšu|atvēršu|"
    r"izlasīšu|paskatīšos|noskaidrošu|sagatavošu|izveidošu|apskatīsim|pārbaudīsim|"
    r"paskatīsimies|izpētīsim|meklēsim)\b"
    r"|(確認します|調べます|見てみます|検索します|確認してみます|読みます|作成します))",
    re.IGNORECASE,
)
_MAX_INTENT_NUDGES = 2


def _announces_unfinished_work(text: str) -> bool:
    """True when a tool-less reply only announces next steps instead of answering."""
    stripped = text.strip()
    if not stripped or len(stripped) > 1200:
        return False
    # Long, structured answers that merely mention a next step are real answers.
    if stripped.count("\n\n") >= 4 or "```" in stripped:
        return False
    tail = stripped[-300:]
    last_paragraph = tail.split("\n\n")[-1]
    # A question to the user is a legitimate stopping point.
    if "?" in last_paragraph or "？" in last_paragraph:
        return False
    if stripped.endswith((":", "…", "...", "：")):
        return True
    last_paragraph = re.sub(r"let me know", "", last_paragraph, flags=re.IGNORECASE)
    return bool(_INTENT_PATTERNS.search(last_paragraph))


def _tool_names_in_history(messages: list[dict]) -> list[str]:
    names: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            name = call.get("name") or (call.get("function") or {}).get("name")
            if isinstance(name, str) and name:
                names.append(name)
        if message.get("role") == "tool" and isinstance(message.get("name"), str):
            names.append(message["name"])
    return names


def _merge_stream_tool_call_deltas(
    pending: dict[int, dict[str, str]],
    tool_call_deltas: list[dict[str, Any]] | None,
) -> None:
    if not tool_call_deltas:
        return
    for delta in tool_call_deltas:
        index = int(delta.get("index", 0) or 0)
        entry = pending.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if delta.get("id"):
            entry["id"] = str(delta["id"])
        function = delta.get("function") or {}
        if function.get("name"):
            entry["name"] = str(function["name"])
        if function.get("arguments"):
            entry["arguments"] += str(function["arguments"])


def _tool_calls_from_stream_pending(
    pending: dict[int, dict[str, str]],
) -> list[Any]:
    from app.services.providers.base import ChatToolCall

    tool_calls: list[ChatToolCall] = []
    for index in sorted(pending):
        entry = pending[index]
        arguments: dict[str, Any] = {}
        if entry["arguments"]:
            try:
                parsed = repair_json_loads(entry["arguments"])
                arguments = parsed if isinstance(parsed, dict) else {}
            except Exception:
                arguments = {}
        if not entry["name"]:
            continue
        tool_calls.append(
            ChatToolCall(
                id=entry["id"] or f"call_{index}",
                name=entry["name"],
                arguments=arguments,
            )
        )
    return tool_calls
WEB_SCRAPE_ANSWER_HEAD_RATIO = 0.7

ToolEventEmitter = Callable[[dict[str, Any]], Awaitable[None]]
_tool_event_emitter: ContextVar[ToolEventEmitter | None] = ContextVar(
    "tool_event_emitter", default=None
)
_current_tool_call_id: ContextVar[str | None] = ContextVar(
    "current_tool_call_id", default=None
)
_tool_emit_lock: ContextVar[anyio.Lock | None] = ContextVar(
    "tool_emit_lock", default=None
)


async def emit_tool_event_from_tool(payload: dict[str, Any]) -> None:
    """Allow tools to push mid-flight UI events (e.g. subagent child id)."""
    emitter = _tool_event_emitter.get()
    if emitter is None:
        return
    call_id = _current_tool_call_id.get()
    if call_id and "id" not in payload:
        payload = {**payload, "id": call_id}
    lock = _tool_emit_lock.get()
    if lock is not None:
        async with lock:
            await emitter(payload)
    else:
        await emitter(payload)


def _merge_chat_usage(base: ChatUsage | None, extra: ChatUsage | None) -> ChatUsage | None:
    if base is None:
        return extra
    if extra is None:
        return base
    return ChatUsage(
        prompt_tokens=base.prompt_tokens + extra.prompt_tokens,
        completion_tokens=base.completion_tokens + extra.completion_tokens,
        total_tokens=base.total_tokens + extra.total_tokens,
        input_tokens=base.input_tokens + extra.input_tokens,
        output_tokens=base.output_tokens + extra.output_tokens,
        cached_tokens=base.cached_tokens + extra.cached_tokens,
        thinking_tokens=base.thinking_tokens + extra.thinking_tokens,
    )


def _parse_web_answer_payload(content: str) -> tuple[str, list[str], bool]:
    try:
        data = repair_json_loads(content)
    except Exception:
        return content.strip(), [], False
    if not isinstance(data, dict):
        return content.strip(), [], False
    answer = str(data.get("answer") or "").strip()
    quotes_raw = data.get("quotes")
    quotes = [str(item).strip() for item in quotes_raw if str(item).strip()] if isinstance(quotes_raw, list) else []
    insufficient = bool(data.get("insufficient_information"))
    return answer, quotes, insufficient


def _build_markdown_context(markdown: str) -> str:
    if len(markdown) <= WEB_SCRAPE_ANSWER_MARKDOWN_LIMIT:
        return markdown
    head_len = int(WEB_SCRAPE_ANSWER_MARKDOWN_LIMIT * WEB_SCRAPE_ANSWER_HEAD_RATIO)
    head_len = max(head_len, 1)
    tail_len = max(WEB_SCRAPE_ANSWER_MARKDOWN_LIMIT - head_len, 1)
    return (
        markdown[:head_len].rstrip()
        + "\n\n[... source content omitted for length ...]\n\n"
        + markdown[-tail_len:].lstrip()
    )


async def _generate_web_scrape_answer(
    *,
    provider: Any,
    model_name: str,
    result_item: dict[str, Any],
) -> tuple[dict[str, Any], ChatUsage | None]:
    analysis_input = result_item.get("analysis_input")
    if not isinstance(analysis_input, dict):
        return result_item, None

    normalized: dict[str, Any] = {
        key: value for key, value in result_item.items() if key != "analysis_input"
    }
    question = str(result_item.get("question") or "").strip()
    if not question:
        normalized["error"] = "Question missing for output=answer"
        return normalized, None

    markdown = str(analysis_input.get("markdown") or "").strip()
    if not markdown:
        normalized["error"] = "No markdown extracted for answering"
        return normalized, None
    markdown = _build_markdown_context(markdown)

    instructions = (
        "Analyze the provided website content and answer the question.\n"
        f'Question: "{question}"\n\n'
        "Rules:\n"
        "1) Use only the provided source material (markdown and screenshot if present).\n"
        "2) If the source material is insufficient, say so clearly.\n"
        "3) Do not use prior/personal knowledge.\n"
        "4) Return strict JSON with keys: answer (string), insufficient_information (boolean), quotes (array of strings).\n"
        "5) quotes must contain direct quotes from the source, or be [] when insufficient."
    )
    user_content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": instructions + "\n\nSource markdown:\n" + markdown,
        }
    ]
    screenshot_base64 = str(analysis_input.get("screenshot_base64") or "")
    screenshot_content_type = (
        str(analysis_input.get("screenshot_content_type") or "image/png").strip()
        or "image/png"
    )
    include_image = bool(screenshot_base64)
    if include_image:
        user_content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{screenshot_content_type};base64,{screenshot_base64}"
                },
            }
        )
    prompt_messages = [
        {
            "role": "system",
            "content": (
                "You are a strict evidence-grounded website analyzer. "
                "Never rely on outside knowledge."
            ),
        },
        {"role": "user", "content": user_content},
    ]
    try:
        response = await provider.chat(model_name, prompt_messages)
    except Exception:
        if not include_image:
            raise
        prompt_messages[1] = {"role": "user", "content": user_content[:1]}
        response = await provider.chat(model_name, prompt_messages)
    answer, quotes, insufficient = _parse_web_answer_payload(response.content or "")
    normalized["answer"] = answer
    normalized["quotes"] = quotes
    normalized["insufficient_information"] = insufficient
    if insufficient:
        normalized["error"] = answer or "Source material was insufficient"
    if analysis_input.get("screenshot_error") and not analysis_input.get("screenshot_base64"):
        normalized["note"] = "Screenshot could not be used; answer is based on markdown only."
    return normalized, response.usage


async def _normalize_web_scrape_answer_result(
    *,
    provider: Any,
    model_name: str,
    result: ToolResult,
) -> tuple[ToolResult, ChatUsage | None]:
    scrape_results = result.output.get("results")
    if not isinstance(scrape_results, list):
        return result, None

    async def _answer_one(item: dict[str, Any]) -> tuple[dict[str, Any], ChatUsage | None]:
        if item.get("error"):
            return {key: value for key, value in item.items() if key != "analysis_input"}, None
        try:
            return await _generate_web_scrape_answer(
                provider=provider,
                model_name=model_name,
                result_item=item,
            )
        except Exception as exc:
            return {
                **{key: value for key, value in item.items() if key != "analysis_input"},
                "error": f"Answer generation failed: {exc}",
            }, None

    # Pages are independent: answer them concurrently instead of one by one.
    answered = await asyncio.gather(
        *(_answer_one(item) for item in scrape_results if isinstance(item, dict))
    )
    normalized_results: list[dict[str, Any]] = []
    additional_usage: ChatUsage | None = None
    for answered_item, answer_usage in answered:
        normalized_results.append(answered_item)
        additional_usage = _merge_chat_usage(additional_usage, answer_usage)

    result.output["results"] = normalized_results
    return result, additional_usage


def _strip_inline_attachment_data(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_inline_attachment_data(item)
            for key, item in value.items()
            if key != "data_base64"
        }
    if isinstance(value, list):
        return [_strip_inline_attachment_data(item) for item in value]
    return value


def _is_vision_only(tool_output: Any) -> bool:
    return isinstance(tool_output, dict) and bool(tool_output.get("vision_attached"))


def _vision_parts_from_tool_attachments(
    attachments: list[dict] | None,
    *,
    label: str = "Image for vision",
) -> list[dict[str, Any]]:
    """Build multimodal image_url parts from tool result attachments (no base64 in tool JSON)."""
    parts: list[dict[str, Any]] = []
    for item in attachments or []:
        if not isinstance(item, dict):
            continue
        content_type = str(item.get("content_type") or "").split(";")[0].strip()
        data_base64 = item.get("data_base64")
        if not content_type.startswith("image/") or not isinstance(data_base64, str) or not data_base64:
            continue
        file_name = str(item.get("file_name") or "image").strip() or "image"
        parts.append(
            {
                "type": "text",
                "text": f"[{label}: {file_name}]",
            }
        )
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{content_type};base64,{data_base64}"},
            }
        )
    return parts


async def run_agentic_loop_langchain(
    *,
    provider: Any,
    model_name: str,
    messages: list[dict],
    tool_registry: ToolRegistry,
    max_steps: int | None,
    pending_attachments: list[dict] | None = None,
    activity_sender: anyio.abc.ObjectSendStream | None = None,
    tool_event_sender: anyio.abc.ObjectSendStream | None = None,
    delta_sender: anyio.abc.ObjectSendStream | None = None,
    supports_image_input: bool = False,
    write_approval: Any | None = None,
    feature_events: list[str] | None = None,
    resume_state: dict[str, Any] | None = None,
    on_step_checkpoint: Any | None = None,
) -> tuple[str, list[dict], list[dict], list[dict], ChatUsage | None]:
    executor = LangChainToolExecutor(tool_registry)
    # Tools already used earlier in this chat must stay declared for the model.
    tool_registry.activate(_tool_names_in_history(messages))
    tool_specs = executor.list_specs()
    # Reuse the registry's pending list so mid-loop tools (e.g. extract_pdf)
    # can see attachments produced by earlier tools (e.g. download_attachments).
    attachments: list[dict] = pending_attachments if pending_attachments is not None else []
    image_usages: list[dict] = []
    usage: ChatUsage | None = None

    from app.api.chats import (
        _dedupe_sources,
        _limit_sources,
        _project_sources_from_tool_output,
        _sanitize_tool_output_for_context,
        _source_item,
        _sources_cited_in_text,
    )
    from app.workers.generation_checkpoint import usage_from_dict

    # Scraped pages first when truncating — they were deliberately visited.
    scrape_sources: list[dict] = []
    other_sources: list[dict] = []
    project_source_registry: dict[int, dict] = {}

    def _remember_project_sources(items: list[dict], *, promote: bool) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("catalog_id")
            if isinstance(raw_id, int):
                project_source_registry[raw_id] = item
            if promote:
                other_sources.append(item)

    def _finalize_sources(answer_text: str | None = None) -> list[dict]:
        if answer_text:
            _remember_project_sources(
                _sources_cited_in_text(answer_text, project_source_registry),
                promote=True,
            )
        return _limit_sources(_dedupe_sources(scrape_sources + other_sources))

    async def _emit_activity(label: str, state: str) -> None:
        if activity_sender:
            await activity_sender.send({"label": label, "state": state})

    async def _emit_tool_event(payload: dict[str, Any]) -> None:
        if tool_event_sender:
            await tool_event_sender.send(payload)

    # Tools (e.g. spawn_subagent) can emit mid-flight UI updates while running.
    _tool_event_emitter.set(_emit_tool_event)
    _tool_emit_lock.set(anyio.Lock())

    emitted_text_parts: list[str] = []

    async def _emit_delta(text: str) -> None:
        if not text:
            return
        emitted_text_parts.append(text)
        if delta_sender:
            await delta_sender.send({"delta": text})

    async def _call_model(
        current_step: int,
    ) -> tuple[str, str, list[Any], ChatUsage | None, str | None]:
        if hasattr(provider, "chat_stream_with_tools"):
            content_parts: list[str] = []
            episode_reasoning = ""
            episode_id = f"reasoning_{current_step}"
            all_reasoning_parts: list[str] = []
            tool_calls: list[Any] = []
            pending_tool_calls: dict[int, dict[str, str]] = {}
            step_usage: ChatUsage | None = None
            finish_reason: str | None = None
            last_emitted_reasoning_len = 0

            def _absorb_reasoning_delta(piece: str) -> None:
                nonlocal episode_reasoning
                if not piece:
                    return
                # Support both true deltas and cumulative provider chunks.
                if not episode_reasoning:
                    episode_reasoning = piece
                elif piece.startswith(episode_reasoning):
                    episode_reasoning = piece
                elif episode_reasoning.endswith(piece):
                    return
                else:
                    episode_reasoning += piece

            async def _emit_reasoning(force: bool = False) -> None:
                nonlocal last_emitted_reasoning_len
                if not episode_reasoning:
                    return
                if (
                    not force
                    and last_emitted_reasoning_len > 0
                    and len(episode_reasoning) - last_emitted_reasoning_len < 80
                ):
                    return
                last_emitted_reasoning_len = len(episode_reasoning)
                await _emit_tool_event(
                    {
                        "type": "reasoning",
                        "id": episode_id,
                        "content": episode_reasoning,
                    }
                )

            async def _start_episode(next_id: str) -> None:
                nonlocal episode_id, episode_reasoning, last_emitted_reasoning_len
                if next_id == episode_id:
                    return
                await _emit_reasoning(force=True)
                if episode_reasoning:
                    all_reasoning_parts.append(episode_reasoning)
                episode_id = next_id
                episode_reasoning = ""
                last_emitted_reasoning_len = 0

            async for chunk in provider.chat_stream_with_tools(
                model_name, messages, tool_specs
            ):
                if chunk.tool_call_deltas:
                    _merge_stream_tool_call_deltas(
                        pending_tool_calls, chunk.tool_call_deltas
                    )
                if chunk.tool_calls:
                    tool_calls = list(chunk.tool_calls)
                if chunk.content:
                    content_parts.append(chunk.content)
                    await _emit_delta(chunk.content)
                if getattr(chunk, "reasoning_content", None):
                    chunk_episode = getattr(chunk, "reasoning_id", None) or f"reasoning_{current_step}"
                    await _start_episode(chunk_episode)
                    _absorb_reasoning_delta(chunk.reasoning_content)
                    await _emit_reasoning()
                if chunk.usage:
                    step_usage = chunk.usage
                if chunk.finish_reason:
                    finish_reason = chunk.finish_reason
            await _emit_reasoning(force=True)
            if episode_reasoning:
                all_reasoning_parts.append(episode_reasoning)
            if not tool_calls and pending_tool_calls:
                tool_calls = _tool_calls_from_stream_pending(pending_tool_calls)
            return (
                "".join(content_parts),
                "\n\n".join(all_reasoning_parts),
                tool_calls,
                step_usage,
                finish_reason,
            )

        response = await provider.chat_with_tools(model_name, messages, tool_specs)
        content = response.content or ""
        reasoning_content = getattr(response, "reasoning_content", "") or ""
        tool_calls = list(response.tool_calls or [])
        if content:
            await _emit_delta(content)
        if reasoning_content:
            await _emit_tool_event({
                "type": "reasoning",
                "id": f"reasoning_{current_step}",
                "content": reasoning_content,
            })
        return (
            content,
            reasoning_content,
            tool_calls,
            response.usage,
            getattr(response, "finish_reason", None),
        )

    def _visible_content(fallback: str) -> str:
        if emitted_text_parts:
            return "".join(emitted_text_parts)
        return fallback

    def _is_length_truncated(finish_reason: str | None) -> bool:
        reason = str(finish_reason or "").strip().lower()
        return reason in {
            "length",
            "max_tokens",
            "max_output_tokens",
            "incomplete",
        }

    consecutive_empty = 0
    consecutive_length = 0
    intent_nudges = 0
    resume_from_step = 0
    if resume_state:
        attachments = list(resume_state.get("attachments") or attachments)
        scrape_sources = list(resume_state.get("scrape_sources") or [])
        other_sources = list(resume_state.get("other_sources") or [])
        image_usages = list(resume_state.get("image_usages") or image_usages)
        restored_usage = usage_from_dict(resume_state.get("usage"))
        if restored_usage is not None:
            usage = restored_usage
        consecutive_empty = int(resume_state.get("consecutive_empty") or 0)
        consecutive_length = int(resume_state.get("consecutive_length") or 0)
        restored_messages = resume_state.get("messages")
        if isinstance(restored_messages, list) and restored_messages:
            messages.clear()
            messages.extend(restored_messages)
        resume_from_step = max(0, int(resume_state.get("next_step") or 0))

    async def _save_step_checkpoint(next_step: int) -> None:
        if on_step_checkpoint is None:
            return
        await on_step_checkpoint(
            {
                "next_step": next_step,
                "messages": messages,
                "attachments": attachments,
                "scrape_sources": scrape_sources,
                "other_sources": other_sources,
                "image_usages": image_usages,
                "usage": usage,
                "consecutive_empty": consecutive_empty,
                "consecutive_length": consecutive_length,
            }
        )

    async def _publish_step_timing(
        step_index: int,
        *,
        model_ms: int,
        tools_ms: int,
        tool_names: list[str],
        usage_snapshot: ChatUsage | None,
        finish: str | None,
        exec_runs: list[dict[str, int]],
    ) -> None:
        row: dict[str, Any] = {
            "type": "agent_step_timing",
            "id": f"agent_step_timing_{step_index}",
            "step": step_index + 1,
            "max_steps": max_steps,
            "model_ms": model_ms,
            "tools_ms": tools_ms,
            "tool_names": tool_names,
            "finish_reason": finish,
            "output": {},
        }
        if usage_snapshot is not None:
            row["input_tokens"] = int(
                usage_snapshot.input_tokens or usage_snapshot.prompt_tokens or 0
            )
            row["cached_tokens"] = int(usage_snapshot.cached_tokens or 0)
            row["output_tokens"] = int(
                usage_snapshot.output_tokens or usage_snapshot.completion_tokens or 0
            )
            row["thinking_tokens"] = int(usage_snapshot.thinking_tokens or 0)
        if exec_runs:
            row["code_exec_ms"] = exec_runs
        logger.info(
            "Agentic step timing step=%s/%s model_ms=%s tools_ms=%s tools=%s "
            "input_tokens=%s cached=%s finish=%s payload=%s",
            step_index + 1,
            max_steps,
            model_ms,
            tools_ms,
            tool_names,
            row.get("input_tokens"),
            row.get("cached_tokens"),
            finish,
            row,
        )

    for step in (
        itertools.count(resume_from_step)
        if max_steps is None
        else range(resume_from_step, max_steps)
    ):
        # tool_search may have activated deferred tools during the previous step.
        tool_specs = executor.list_specs()
        await _emit_activity(
            f"Step {step + 1}" if max_steps is None else f"Step {step + 1}/{max_steps}",
            "start",
        )
        thinking_label = "Thinking"
        await _emit_activity(thinking_label, "start")
        model_t0 = time.perf_counter()
        content, reasoning_content, tool_calls, step_usage, finish_reason = await _call_model(
            step
        )
        model_ms = int((time.perf_counter() - model_t0) * 1000)
        usage = _merge_chat_usage(usage, step_usage)
        step_exec_timings: list[dict[str, int]] = []
        if not tool_calls:
            step_text = (content or "").strip()
            truncated = _is_length_truncated(finish_reason)
            lost_tool_calls = str(finish_reason or "").strip().lower() in {
                "tool_calls",
                "tool_use",
            }
            logger.info(
                "Agentic step %s/%s no tool_calls finish_reason=%s response_len=%s",
                step + 1,
                max_steps,
                finish_reason,
                len(content or ""),
            )

            if lost_tool_calls and not step_text:
                consecutive_empty += 1
                consecutive_length = 0
                logger.warning(
                    "Agentic step %s/%s finish_reason=%s but tool_calls were not captured",
                    step + 1,
                    max_steps,
                    finish_reason,
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Continue with the tool call or provide the full answer "
                            "in your next message."
                        ),
                    }
                )
                await _emit_activity(thinking_label, "end")
                await _publish_step_timing(
                    step,
                    model_ms=model_ms,
                    tools_ms=0,
                    tool_names=[],
                    usage_snapshot=step_usage,
                    finish=finish_reason,
                    exec_runs=[],
                )
                await _save_step_checkpoint(step + 1)
                continue

            if lost_tool_calls and step_text:
                logger.warning(
                    "Agentic step %s/%s finishing with stub text after missing tool_calls",
                    step + 1,
                    max_steps,
                )
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Continue from where you left off and complete the full "
                            "answer, including any code or files you intended to provide."
                        ),
                    }
                )
                await _emit_activity(thinking_label, "end")
                await _publish_step_timing(
                    step,
                    model_ms=model_ms,
                    tools_ms=0,
                    tool_names=[],
                    usage_snapshot=step_usage,
                    finish=finish_reason,
                    exec_runs=[],
                )
                await _save_step_checkpoint(step + 1)
                continue

            # Output was cut mid-answer — keep going instead of returning a stump.
            if truncated and step_text:
                consecutive_length += 1
                consecutive_empty = 0
                if consecutive_length >= 3:
                    logger.warning(
                        "Agentic loop stopping after %s consecutive length truncations",
                        consecutive_length,
                    )
                    await _emit_activity(thinking_label, "end")
                    await _emit_activity("Answering", "start")
                    return (
                        _visible_content(content),
                        attachments,
                        _finalize_sources(_visible_content(content)),
                        image_usages,
                        usage,
                    )
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Continue your previous response from exactly where you "
                            "left off. Do not repeat earlier text."
                        ),
                    }
                )
                await _emit_activity(thinking_label, "end")
                await _publish_step_timing(
                    step,
                    model_ms=model_ms,
                    tools_ms=0,
                    tool_names=[],
                    usage_snapshot=step_usage,
                    finish=finish_reason,
                    exec_runs=[],
                )
                await _save_step_checkpoint(step + 1)
                continue

            # Some models (esp. local/vLLM) end a tool round with empty content.
            # Nudge instead of finishing the task blank.
            if not step_text:
                consecutive_empty += 1
                consecutive_length = 0
                if consecutive_empty >= 3:
                    logger.warning(
                        "Agentic loop aborting after %s consecutive empty responses",
                        consecutive_empty,
                    )
                    await _emit_activity(thinking_label, "end")
                    await _emit_activity("Answering", "start")
                    return (
                        _visible_content(content),
                        attachments,
                        _finalize_sources(_visible_content(content)),
                        image_usages,
                        usage,
                    )
                logger.info("No tool calls and empty content; forcing final answer")
                messages.append(
                    {
                        "role": "user",
                        "content": "Please provide the final answer now.",
                    }
                )
                await _emit_activity(thinking_label, "end")
                await _publish_step_timing(
                    step,
                    model_ms=model_ms,
                    tools_ms=0,
                    tool_names=[],
                    usage_snapshot=step_usage,
                    finish=finish_reason,
                    exec_runs=[],
                )
                await _save_step_checkpoint(step + 1)
                continue

            # Model announced work ("Let me check X…") but stopped without calling a tool.
            if (
                tool_specs
                and intent_nudges < _MAX_INTENT_NUDGES
                and (max_steps is None or step + 1 < max_steps)
                and _announces_unfinished_work(step_text)
            ):
                intent_nudges += 1
                logger.info(
                    "Agentic step %s/%s announced work without tool calls; nudging (%s/%s)",
                    step + 1,
                    max_steps,
                    intent_nudges,
                    _MAX_INTENT_NUDGES,
                )
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You described what you are going to do but did not do it. "
                            "Do it now: call the needed tools, then give the complete answer. "
                            "Do not announce steps without performing them."
                        ),
                    }
                )
                await _emit_delta("\n\n")
                await _emit_activity(thinking_label, "end")
                await _publish_step_timing(
                    step,
                    model_ms=model_ms,
                    tools_ms=0,
                    tool_names=[],
                    usage_snapshot=step_usage,
                    finish=finish_reason,
                    exec_runs=[],
                )
                await _save_step_checkpoint(step + 1)
                continue

            consecutive_empty = 0
            consecutive_length = 0
            await _emit_activity(thinking_label, "end")
            await _publish_step_timing(
                step,
                model_ms=model_ms,
                tools_ms=0,
                tool_names=[],
                usage_snapshot=step_usage,
                finish=finish_reason,
                exec_runs=[],
            )
            await _emit_activity("Answering", "start")
            final_text = _visible_content(content)
            return final_text, attachments, _finalize_sources(final_text), image_usages, usage

        consecutive_empty = 0
        consecutive_length = 0
        await _emit_activity(thinking_label, "end")
        step_tool_names = [str(call.name or "") for call in tool_calls]
        tools_t0 = time.perf_counter()
        messages.append(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "name": call.name,
                        "arguments": call.arguments,
                        "thought_signature": call.thought_signature,
                    }
                    for call in tool_calls
                ],
            }
        )

        emit_lock = _tool_emit_lock.get() or anyio.Lock()
        _tool_emit_lock.set(emit_lock)

        async def _run_one_tool_call(call: Any) -> tuple[Any, ToolResult, dict[str, Any], ChatUsage | None]:
            call_arguments = call.arguments if isinstance(call.arguments, dict) else {}
            input_preview = tool_call_input_preview(call.name, call_arguments)
            action_summary = tool_call_action_summary(call.name, call_arguments)
            async with emit_lock:
                await _emit_activity(action_summary, "start")
                if call.name == "code_execution":
                    await _emit_tool_event(
                        {
                            "type": "code_execution",
                            "id": call.id,
                            "code": call_arguments.get("code", ""),
                            "output": {},
                        }
                    )
                elif call.name == "spawn_subagent":
                    await _emit_tool_event(
                        {
                            "type": "subagent",
                            "id": call.id,
                            "title": call_arguments.get("title"),
                            "mode": call_arguments.get("mode") or "blocking",
                            "prompt_preview": str(call_arguments.get("prompt") or "")[:240],
                            "status": "starting",
                            "output": {},
                        }
                    )
                elif call.name == "download_attachments":
                    urls = call_arguments.get("urls") or call_arguments.get("url")
                    if isinstance(urls, str):
                        urls = [urls]
                    await _emit_tool_event(
                        {
                            "type": "url_attachments",
                            "id": call.id,
                            "urls": urls if isinstance(urls, list) else [],
                            "output": {},
                        }
                    )
                elif call.name == "propose_project_source":
                    await _emit_tool_event(
                        {
                            "type": "source_proposal",
                            "id": call.id,
                            "status": "pending",
                            "kind": call_arguments.get("kind"),
                            "title": call_arguments.get("title"),
                            "url": call_arguments.get("url"),
                            "reason": call_arguments.get("reason"),
                            "output": {},
                        }
                    )
                elif call.name == "start_coworking":
                    await _emit_tool_event(
                        {
                            "type": "coworking",
                            "id": call.id,
                            "action": "open",
                            "title": call_arguments.get("title"),
                            "file_name": call_arguments.get("file_name"),
                            "format": call_arguments.get("format"),
                            "language": call_arguments.get("language"),
                            "content": call_arguments.get("content"),
                            "output": {"status": "writing", "tool_name": call.name},
                        }
                    )
                elif call.name in {
                    "cowork_write",
                    "cowork_str_replace",
                    "cowork_append",
                }:
                    preview_content = None
                    if call.name == "cowork_write":
                        preview_content = call_arguments.get("content")
                    await _emit_tool_event(
                        {
                            "type": "coworking",
                            "id": call.id,
                            "action": "writing",
                            "content": preview_content,
                            "append_text": (
                                call_arguments.get("text")
                                if call.name == "cowork_append"
                                else None
                            ),
                            "output": {"status": "writing", "tool_name": call.name},
                        }
                    )
                # Specialized tools render their own cards — skip the generic
                # tool_call JSON dump for spawn_subagent.
                if call.name != "spawn_subagent":
                    await _emit_tool_event(
                        {
                            "type": "tool_call",
                            "id": f"call:{call.id}",
                            "tool_name": call.name,
                            "state": "start",
                            "input_preview": input_preview,
                            "action_summary": action_summary,
                            "output": {},
                        }
                    )

            result = ToolResult(name=call.name, output={})
            answer_usage: ChatUsage | None = None
            tool_output: dict[str, Any] = {}
            call_id_token = _current_tool_call_id.set(str(call.id) if call.id else None)
            try:
                result = await executor.execute(call.name, call_arguments)
                if (
                    call.name == "web_scrape"
                    and str(call_arguments.get("output") or "").strip().lower() == "answer"
                ):
                    result, answer_usage = await _normalize_web_scrape_answer_result(
                        provider=provider,
                        model_name=model_name,
                        result=result,
                    )
                raw_output = (
                    _strip_inline_attachment_data(result.output)
                    if result.attachments
                    else result.output
                )
                if isinstance(raw_output, dict):
                    tool_output = dict(raw_output)
                else:
                    tool_output = {
                        "error": "Tool returned non-object output",
                        "raw": raw_output,
                    }
                    result = ToolResult(
                        name=result.name or call.name,
                        output=tool_output,
                        attachments=result.attachments,
                    )
            except Exception as exc:
                logger.warning(
                    "Tool call failed name=%s: %s",
                    call.name,
                    exc,
                    exc_info=True,
                )
                tool_output = {"error": f"{type(exc).__name__}: {exc}"}
                result = ToolResult(name=call.name, output=tool_output)
            finally:
                _current_tool_call_id.reset(call_id_token)

            cowork_updated_payloads: list[dict[str, Any]] = []
            extra_model_usage: dict[str, Any] | None = None
            if isinstance(tool_output, dict):
                raw_payloads = tool_output.pop("_cowork_updated_payloads", None)
                if isinstance(raw_payloads, list):
                    cowork_updated_payloads = [
                        item for item in raw_payloads if isinstance(item, dict)
                    ]
                raw_tool_usage = tool_output.pop("_tool_usage", None)
                if isinstance(raw_tool_usage, dict) and int(raw_tool_usage.get("total_tokens") or 0):
                    extra_model_usage = raw_tool_usage
                if isinstance(tool_output.get("cowork_updated"), list):
                    tool_output["cowork_updated"] = [
                        {
                            "document_id": item.get("document_id"),
                            "file_name": item.get("file_name"),
                            "version": item.get("version"),
                            "synced_path": item.get("synced_path"),
                        }
                        for item in tool_output["cowork_updated"]
                        if isinstance(item, dict)
                    ]
                # Keep ToolResult in sync with model-facing output (strip internal fields).
                result = ToolResult(
                    name=result.name or call.name,
                    output=tool_output,
                    attachments=result.attachments,
                )

            if (
                call.name in {"generate_image", "edit_image"}
                and isinstance(tool_output, dict)
                and not tool_output.get("error")
            ):
                file_name = tool_output.get("file_name")
                if isinstance(file_name, str) and file_name.strip():
                    tool_output["note"] = (
                        f"To embed in a Marp presentation or markdown document, reference "
                        f"this exact file_name: ![bg right:40% cover]({file_name}) or "
                        f"![]({file_name}). The app resolves chat attachment names; do not "
                        "invent other URLs or paths."
                    )
                    result = ToolResult(
                        name=result.name or call.name,
                        output=tool_output,
                        attachments=result.attachments,
                    )

            error_text = tool_output.get("error")
            if error_text is None and tool_output.get("is_error"):
                error_text = "Tool reported an error"
            is_error = error_text is not None
            result_preview = tool_call_output_preview(call.name, tool_output)

            async with emit_lock:
                if call.name == "code_execution":
                    await _emit_tool_event(
                        {
                            "type": "code_execution",
                            "id": call.id,
                            "code": call_arguments.get("code", ""),
                            "output": tool_output,
                        }
                    )
                    for payload in cowork_updated_payloads:
                        await _emit_tool_event(
                            {
                                "type": "coworking",
                                "id": call.id,
                                "action": payload.get("action") or "update",
                                "document_id": payload.get("document_id"),
                                "title": payload.get("title"),
                                "file_name": payload.get("file_name"),
                                "format": payload.get("format"),
                                "language": payload.get("language"),
                                "version": payload.get("version"),
                                "last_assistant_version": payload.get(
                                    "last_assistant_version"
                                ),
                                "user_edited": payload.get("user_edited"),
                                "content": payload.get("content"),
                                "output": {
                                    "status": "ok",
                                    "tool_name": "code_execution",
                                    "synced": True,
                                },
                            }
                        )
                elif call.name == "spawn_subagent":
                    await _emit_tool_event(
                        {
                            "type": "subagent",
                            "id": call.id,
                            "title": tool_output.get("title")
                            or call_arguments.get("title"),
                            "mode": tool_output.get("mode")
                            or call_arguments.get("mode")
                            or "blocking",
                            "child_chat_id": tool_output.get("child_chat_id"),
                            "task_id": tool_output.get("task_id"),
                            "status": tool_output.get("status")
                            or ("error" if is_error else "completed"),
                            "summary": tool_output.get("summary"),
                            "prompt_preview": str(call_arguments.get("prompt") or "")[:240],
                            "output": tool_output,
                        }
                    )
                elif call.name == "download_attachments":
                    urls = call_arguments.get("urls") or call_arguments.get("url")
                    if isinstance(urls, str):
                        urls = [urls]
                    await _emit_tool_event(
                        {
                            "type": "url_attachments",
                            "id": call.id,
                            "urls": urls if isinstance(urls, list) else [],
                            "output": tool_output,
                        }
                    )
                elif call.name == "propose_project_source":
                    proposal_status = "error" if is_error else str(
                        tool_output.get("status") or "proposed"
                    )
                    await _emit_tool_event(
                        {
                            "type": "source_proposal",
                            "id": call.id,
                            "status": proposal_status,
                            "agent_id": tool_output.get("agent_id"),
                            "kind": tool_output.get("kind") or call_arguments.get("kind"),
                            "title": tool_output.get("title") or call_arguments.get("title"),
                            "url": tool_output.get("url") or call_arguments.get("url"),
                            "content_text": tool_output.get("content_text"),
                            "reason": tool_output.get("reason")
                            or call_arguments.get("reason"),
                            "source_id": tool_output.get("source_id"),
                            "message": tool_output.get("message") or tool_output.get("error"),
                            "output": tool_output,
                        }
                    )
                elif call.name in {
                    "start_coworking",
                    "cowork_write",
                    "cowork_str_replace",
                    "cowork_append",
                }:
                    action = "open" if call.name == "start_coworking" else "update"
                    if isinstance(tool_output, dict) and not tool_output.get("error"):
                        event = {
                            "type": "coworking",
                            "id": call.id,
                            "action": tool_output.get("action") or action,
                            "document_id": tool_output.get("document_id"),
                            "title": tool_output.get("title"),
                            "file_name": tool_output.get("file_name"),
                            "format": tool_output.get("format"),
                            "language": tool_output.get("language"),
                            "version": tool_output.get("version"),
                            "last_assistant_version": tool_output.get(
                                "last_assistant_version"
                            ),
                            "user_edited": tool_output.get("user_edited"),
                            "content": tool_output.get("content"),
                            "output": {
                                "status": "ok",
                                "tool_name": call.name,
                            },
                        }
                        await _emit_tool_event(event)
                    elif isinstance(tool_output, dict) and tool_output.get("error"):
                        await _emit_tool_event(
                            {
                                "type": "coworking",
                                "id": call.id,
                                "action": action,
                                "output": {
                                    "status": "error",
                                    "error": tool_output.get("error"),
                                    "tool_name": call.name,
                                },
                            }
                        )
                if call.name != "spawn_subagent":
                    await _emit_tool_event(
                        {
                            "type": "tool_call",
                            "id": f"call:{call.id}",
                            "tool_name": call.name,
                            "state": "end",
                            "input_preview": input_preview,
                            "action_summary": action_summary,
                            "output": {
                                "status": "error" if is_error else "ok",
                                "result_preview": result_preview,
                                "raw_output": tool_output,
                                "error": str(error_text) if error_text is not None else None,
                                "attachments": [
                                    {
                                        "file_name": item.get("file_name"),
                                        "content_type": item.get("content_type"),
                                        "data_base64": item.get("data_base64"),
                                    }
                                    for item in (result.attachments or [])
                                    if isinstance(item, dict) and item.get("data_base64")
                                ]
                                or None,
                            },
                        }
                    )
            return call, result, tool_output, answer_usage, extra_model_usage

        call_results: list[
            tuple[Any, ToolResult, dict[str, Any], ChatUsage | None, dict[str, Any] | None] | None
        ] = [
            None
        ] * len(tool_calls)

        from app.services.integrations.write_approval import (
            cancelled_write_output,
            has_session_allow,
            providers_covered,
            set_session_allow,
            wait_for_write_decision,
        )
        from app.services.integrations.write_safety import classify_external_write
        from app.services.tools.previews import (
            tool_call_action_summary as _summary_for_write,
        )

        read_indices: list[int] = []
        write_indices: list[int] = []
        write_meta: list[dict[str, Any]] = []
        for index, call in enumerate(tool_calls):
            classified = classify_external_write(str(call.name or ""))
            if classified is None:
                read_indices.append(index)
            else:
                write_indices.append(index)
                args = call.arguments if isinstance(call.arguments, dict) else {}
                write_meta.append(
                    {
                        "id": str(call.id),
                        "tool_name": call.name,
                        "provider": classified.provider_id,
                        "catalog_id": classified.catalog_id,
                        "summary": _summary_for_write(call.name, args),
                    }
                )

        async def _store_tool_result(index: int, call: Any) -> None:
            call_results[index] = await _run_one_tool_call(call)

        async def _store_cancelled_write(index: int, call: Any, reason: str) -> None:
            tool_output = cancelled_write_output(str(call.name or ""), reason=reason)
            result = ToolResult(name=str(call.name or ""), output=tool_output)
            call_arguments = call.arguments if isinstance(call.arguments, dict) else {}
            input_preview = tool_call_input_preview(call.name, call_arguments)
            action_summary = tool_call_action_summary(call.name, call_arguments)
            async with emit_lock:
                await _emit_activity(action_summary, "start")
                await _emit_tool_event(
                    {
                        "type": "tool_call",
                        "id": f"call:{call.id}",
                        "tool_name": call.name,
                        "state": "end",
                        "input_preview": input_preview,
                        "action_summary": action_summary,
                        "output": {
                            "status": "error",
                            "result_preview": "cancelled",
                            "raw_output": tool_output,
                            "error": reason,
                        },
                    }
                )
                await _emit_activity(action_summary, "end")
            call_results[index] = (call, result, tool_output, None, None)

        if read_indices:
            async with anyio.create_task_group() as tg:
                for index in read_indices:
                    tg.start_soon(_store_tool_result, index, tool_calls[index])

        if write_indices and write_approval is not None:
            providers = {str(item["provider"]) for item in write_meta}
            always = set(write_approval.get_always_providers() or set())
            session_ok = has_session_allow(
                org_id=write_approval.org_id,
                user_id=write_approval.user_id,
                chat_id=write_approval.chat_id,
            )
            if not providers_covered(
                providers=providers, always=always, session_ok=session_ok
            ):
                from uuid import uuid4

                request_id = str(uuid4())
                approval_payload = {
                    "type": "write_approval",
                    "id": f"write_approval:{write_approval.task_id}:{request_id}",
                    "task_id": str(write_approval.task_id),
                    "request_id": request_id,
                    "actions": write_meta,
                    "status": "pending",
                }
                if write_approval.set_task_awaiting:
                    write_approval.set_task_awaiting(approval_payload)
                await _emit_tool_event(approval_payload)
                decision = await anyio.to_thread.run_sync(
                    wait_for_write_decision,
                    write_approval.task_id,
                    request_id,
                )
                if write_approval.set_task_streaming:
                    write_approval.set_task_streaming()
                if decision == "deny":
                    for index in write_indices:
                        await _store_cancelled_write(
                            index, tool_calls[index], "User denied write"
                        )
                else:
                    if decision == "session":
                        set_session_allow(
                            org_id=write_approval.org_id,
                            user_id=write_approval.user_id,
                            chat_id=write_approval.chat_id,
                        )
                    elif decision == "always":
                        write_approval.set_always_providers(providers)
                    await _emit_tool_event(
                        {
                            **approval_payload,
                            "status": "resolved",
                            "decision": decision,
                        }
                    )
                    async with anyio.create_task_group() as tg:
                        for index in write_indices:
                            tg.start_soon(
                                _store_tool_result, index, tool_calls[index]
                            )
            else:
                async with anyio.create_task_group() as tg:
                    for index in write_indices:
                        tg.start_soon(_store_tool_result, index, tool_calls[index])
        elif write_indices:
            # No approval context (tests / sync path): run writes immediately.
            async with anyio.create_task_group() as tg:
                for index in write_indices:
                    tg.start_soon(_store_tool_result, index, tool_calls[index])

        for item in call_results:
            assert item is not None
            call, result, tool_output, answer_usage, extra_model_usage = item
            usage = _merge_chat_usage(usage, answer_usage)
            if feature_events is not None and isinstance(tool_output, dict):
                err = tool_output.get("error")
                is_err = err is not None or bool(tool_output.get("is_error"))
                if not is_err:
                    from app.services.feature_events import feature_key_for_tool

                    key = feature_key_for_tool(str(call.name or ""))
                    if key:
                        feature_events.append(key)
            # Vision bytes are injected into the next turn only — do not persist
            # them as new chat attachments.
            if result.attachments and not _is_vision_only(tool_output):
                attachments.extend(result.attachments)
            if extra_model_usage:
                image_usages.append(extra_model_usage)
            if call.name in {"generate_image", "edit_image"}:
                model_id = result.output.get("model_id") if isinstance(result.output, dict) else None
                if model_id:
                    image_usages.append(
                        {
                            "model_id": model_id,
                            **image_usage_token_fields(
                                result.output if isinstance(result.output, dict) else None
                            ),
                            "image_width": result.output.get("image_width"),
                            "image_height": result.output.get("image_height"),
                            "image_count": result.output.get("image_count"),
                            "image_format": result.output.get("image_format"),
                        }
                    )
            if call.name == "web_search":
                queries = result.output.get("queries", []) or []
                if isinstance(queries, list):
                    for query_result in queries:
                        if not isinstance(query_result, dict):
                            continue
                        for item in query_result.get("results", []) or []:
                            if not isinstance(item, dict):
                                continue
                            url = item.get("url")
                            if isinstance(url, str) and url.strip():
                                other_sources.append(_source_item(url, item.get("title")))
            elif call.name == "web_scrape":
                scrape_results = result.output.get("results", []) or []
                if isinstance(scrape_results, list):
                    for item in scrape_results:
                        if not isinstance(item, dict):
                            continue
                        url = item.get("url")
                        if isinstance(url, str) and url.strip():
                            scrape_sources.append(_source_item(url, item.get("title")))
            elif call.name == "search_past_chats":
                chat_results = result.output.get("results", []) or []
                if isinstance(chat_results, list):
                    for item in chat_results:
                        if not isinstance(item, dict):
                            continue
                        cid = item.get("chat_id")
                        if cid:
                            other_sources.append(
                                _source_item(f"/chat/{cid}", item.get("chat_title"))
                            )
            elif call.name in {
                "list_project_sources",
                "search_project_sources",
                "read_project_source",
            }:
                if isinstance(tool_output, dict):
                    project_items = _project_sources_from_tool_output(
                        str(call.name or ""), tool_output
                    )
                    _remember_project_sources(
                        project_items,
                        promote=call.name != "list_project_sources",
                    )
            else:
                for source in mcp_source_items_from_tool_result(call.name, result.output):
                    other_sources.append(source)
            if isinstance(tool_output, dict):
                raw_exec = tool_output.pop("_exec_timing_ms", None)
                if isinstance(raw_exec, dict):
                    step_exec_timings.append(raw_exec)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": json.dumps(
                        _sanitize_tool_output_for_context(tool_output),
                        ensure_ascii=False,
                    ),
                }
            )
            # Attach image bytes as vision input for the next turn.
            if supports_image_input and _is_vision_only(tool_output):
                label = (
                    "Project image for vision"
                    if call.name == "read_project_source"
                    else "Image for vision"
                )
                vision_parts = _vision_parts_from_tool_attachments(
                    result.attachments, label=label
                )
                if vision_parts:
                    messages.append({"role": "user", "content": vision_parts})

        tools_ms = int((time.perf_counter() - tools_t0) * 1000)
        await _publish_step_timing(
            step,
            model_ms=model_ms,
            tools_ms=tools_ms,
            tool_names=step_tool_names,
            usage_snapshot=step_usage,
            finish=finish_reason,
            exec_runs=step_exec_timings,
        )
        await _save_step_checkpoint(step + 1)

    final_fallback = (
        "I reached the tool step limit before finishing. Please refine your request and try again."
    )
    return (
        final_fallback,
        attachments,
        _finalize_sources(final_fallback),
        image_usages,
        usage,
    )
