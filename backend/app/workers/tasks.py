from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
import inspect
import logging
from typing import Any
from uuid import UUID
import hashlib
import json
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlmodel import Session

from app.api.chats import (
    MAX_CONTEXT_MESSAGES,
    _attachment_content_url,
    _attachment_image_url,
    _attachment_lines,
    _build_tool_registry,
    _estimate_tokens,
    _grounding_enabled,
    _is_image_output_model,
    _maybe_update_chat_title,
    _dedupe_sources,
    _normalize_sources,
    _prepend_tool_guidance,
    _effective_web_tool_enabled,
    _resolve_exec_policy,
    _run_agentic_loop,
    _truncate_messages,
    build_message_usage_map,
)
from app.services.model_capabilities import (
    ensure_model_capabilities,
    persist_responses_api_discovery,
    prefer_responses_api_for_model,
    supports_image_input,
)
from app.services.system_prompts import provider_chat_message
from app.core.config import settings
from app.db.session import engine
from app.models.entities import (
    Agent,
    AgentSource,
    AgentSourceStatus,
    Chat,
    ChatCoworkDocument,
    ChatGenerationEvent,
    ChatGenerationTask,
    ChatMessage,
    ChatMessageAttachment,
    ChatModel,
    ChatUpload,
    ChatViewEvent,
    GenerationStatus,
    Org,
    UsageEvent,
    User,
    UserMemory,
)
from app.services.tools.cowork_tools import (
    build_user_edit_context_message,
    get_active_document,
    mark_assistant_synced,
)
from app.services.org_service import require_provider_enabled
from app.services.team_service import allowed_model_ids
from app.services.file_storage import delete_file
from app.services.chat_attachments import persist_tool_attachment_dicts
from app.services.agents.runtime import reindex_source
from app.services.agents.chat_index import (
    enqueue_project_chat_index,
    upsert_project_chat_source,
)
from app.services.tools.agent_tools import AgentToolContext
from app.services.tools.code_execution import project_source_exec_path
from app.services.langchain_runtime import (
    chat_stream_with_langchain,
    chat_with_langchain,
    retrieve_agent_chunks,
)
from app.services.generation_event_bus import publish_generation_event
from app.services.mcp import discover_resolved_mcp_snapshots
from app.services.mcp.registry import resolve_effective_mcp_servers
from app.services.providers.base import ChatUsage
from app.services.instance_providers import get_provider_for_org
from app.services.feature_events import persist_feature_events
from app.services.tool_usage import persist_tool_model_usage_events
from app.workers.generation_checkpoint import (
    build_checkpoint_payload,
    clear_agent_checkpoint,
    load_agent_checkpoint,
    mark_generation_usage_persisted,
    persist_agent_checkpoint,
    persist_partial_generation_usage,
)
from app.services.tools.image_tool import (
    ImageToolContext,
    build_chat_image_catalog,
    converse_with_image_model,
    edit_image,
    generate_image,
    image_usage_token_fields,
)
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)
DELTA_ROW_WRITE_INTERVAL_SECONDS = 1.0
SUMMARY_HEAD_MESSAGES = 4
SUMMARY_TAIL_MESSAGES = 12
SUMMARY_MAX_TRANSCRIPT_CHARS = 24000


class GenerationCancelledError(Exception):
    pass


def _queue_project_chat_index(session: Session, chat: Chat) -> None:
    """Refresh semantic index for a project chat after a successful turn."""
    if not chat.agent_id or chat.is_incognito or chat.is_deleted or chat.is_subagent:
        return
    try:
        source = upsert_project_chat_source(session, chat)
        session.commit()
        if source is not None:
            enqueue_project_chat_index(chat.id)
    except Exception:
        logger.exception("Failed to queue project chat index for chat_id=%s", chat.id)
        try:
            session.rollback()
        except Exception:
            pass


def _persist_generation_event(
    session: Session,
    task_id: UUID,
    sequence_ref: list[int],
    event_type: str,
    payload: dict | None,
) -> None:
    sequence_ref[0] += 1
    sequence = sequence_ref[0]
    event = ChatGenerationEvent(
        task_id=task_id,
        event_type=event_type,
        payload_json=payload,
        sequence=sequence,
    )
    session.add(event)
    try:
        session.commit()
    except Exception:
        # If another DB operation poisoned the transaction, recover and
        # retry once so streaming events don't crash the whole generation.
        session.rollback()
        session.add(event)
        try:
            session.commit()
        except Exception:
            session.rollback()
            logger.warning(
                "Failed to persist %s event for task=%s",
                event_type,
                task_id,
                exc_info=True,
            )
            return
    publish_generation_event(
        task_id,
        sequence=sequence,
        event_type=event_type,
        payload=payload,
    )


class _DbEventSender:
    def __init__(self, session: Session, task_id: UUID, sequence_ref: list[int]) -> None:
        self._session = session
        self._task_id = task_id
        self._sequence_ref = sequence_ref

    async def send(self, payload: dict) -> None:
        _persist_generation_event(
            self._session, self._task_id, self._sequence_ref, "activity", payload
        )


class _DbToolEventSender:
    def __init__(
        self,
        session: Session,
        task_id: UUID,
        sequence_ref: list[int],
        *,
        chat_id: UUID | None = None,
        message_id: UUID | None = None,
    ) -> None:
        self._session = session
        self._task_id = task_id
        self._sequence_ref = sequence_ref
        self._chat_id = chat_id
        self._message_id = message_id

    def _enrich_attachment_payload(self, payload: dict) -> dict:
        if self._chat_id is None or self._message_id is None:
            return payload
        if payload.get("type") != "tool_call" or payload.get("state") != "end":
            return payload
        output = payload.get("output")
        if not isinstance(output, dict):
            return payload
        raw = output.get("attachments")
        if not isinstance(raw, list) or not raw:
            return payload
        has_inline = any(
            isinstance(item, dict) and item.get("data_base64") for item in raw
        )
        if not has_inline:
            return payload
        from app.api.chats import _attachment_content_url

        stored = persist_tool_attachment_dicts(
            self._session,
            chat_id=self._chat_id,
            message_id=self._message_id,
            items=[item for item in raw if isinstance(item, dict)],
        )
        if not stored:
            return payload
        output = {
            **output,
            "attachments": [
                {
                    "id": str(item.id),
                    "file_name": item.file_name,
                    "content_type": item.content_type,
                    "content_url": _attachment_content_url(item.id),
                }
                for item in stored
            ],
        }
        return {**payload, "output": output}

    async def send(self, payload: dict) -> None:
        payload = self._enrich_attachment_payload(payload)
        _persist_generation_event(
            self._session, self._task_id, self._sequence_ref, "tool_event", payload
        )


class _DbDeltaSender:
    def __init__(
        self,
        session: Session,
        task_id: UUID,
        sequence_ref: list[int],
        *,
        assistant_message: ChatMessage | None = None,
        chat: Chat | None = None,
    ) -> None:
        self._session = session
        self._task_id = task_id
        self._sequence_ref = sequence_ref
        self._assistant_message = assistant_message
        self._chat = chat
        existing = (assistant_message.content or "") if assistant_message is not None else ""
        self._content = existing
        self.emitted = bool(existing.strip())
        self._last_row_write = 0.0

    async def send(self, payload: dict) -> None:
        delta = payload.get("delta") if isinstance(payload, dict) else None
        if not delta:
            return
        self.emitted = True
        self._content += str(delta)
        now = time.monotonic()
        # Rewriting the whole growing message row on every token is O(n^2) bytes;
        # events carry every delta, and the final content is set after the loop.
        if self._assistant_message is not None and (
            now - self._last_row_write >= DELTA_ROW_WRITE_INTERVAL_SECONDS
        ):
            self._last_row_write = now
            self._assistant_message.content = self._content
            self._session.add(self._assistant_message)
            if self._chat is not None:
                self._chat.last_activity_at = datetime.utcnow()
                self._session.add(self._chat)
        _persist_generation_event(
            self._session,
            self._task_id,
            self._sequence_ref,
            "delta",
            {"delta": delta},
        )


def _build_provider_messages(
    *,
    history: list[ChatMessage],
    attachments_by_message: dict[UUID, list[ChatMessageAttachment]],
    model: ChatModel,
    locale: str | None,
    timezone: str | None = None,
    enabled_tool_names: list[str] | None,
    memories: list[dict[str, str]] | None = None,
) -> list[dict]:
    items: list[dict[str, Any]] = []
    latest_user_image_id: UUID | None = None
    for msg in reversed(history):
        if msg.role != "user":
            continue
        msg_attachments = attachments_by_message.get(msg.id, [])
        latest_image = next(
            (
                attachment
                for attachment in reversed(msg_attachments)
                if attachment.content_type.startswith("image/")
            ),
            None,
        )
        if latest_image:
            latest_user_image_id = latest_image.id
            break

    for msg in history:
        if msg.role != "user":
            items.append(provider_chat_message(msg.role, msg.content))
            continue
        msg_attachments = attachments_by_message.get(msg.id, [])
        if not msg_attachments:
            items.append(
                provider_chat_message(msg.role, msg.content, created_at=msg.created_at, page_context=msg.page_context)
            )
            continue
        image_attachments = [
            attachment
            for attachment in msg_attachments
            if attachment.content_type.startswith("image/")
        ]
        # Keep only one latest image across the whole history to reduce remote fetch timeouts.
        if latest_user_image_id is not None:
            image_attachments = [
                attachment for attachment in image_attachments if attachment.id == latest_user_image_id
            ]
        else:
            image_attachments = []
        attachment_lines = _attachment_lines(msg_attachments)
        if not image_attachments or not supports_image_input(model):
            text = msg.content or ""
            if attachment_lines:
                text += (
                    "\n\nAttachments (available in /inputs for code execution):\n"
                    + "\n".join(attachment_lines)
                )
            items.append(
                provider_chat_message(msg.role, text, created_at=msg.created_at, page_context=msg.page_context)
            )
            continue
        content_parts: list[dict[str, Any]] = []
        if msg.content:
            content_parts.append({"type": "text", "text": msg.content})
        if attachment_lines:
            content_parts.append(
                {
                    "type": "text",
                    "text": "Attachments (available in /inputs for code execution):\n"
                    + "\n".join(attachment_lines),
                }
            )
        for attachment in image_attachments:
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": _attachment_image_url(attachment)
                    },
                }
            )
        items.append(
            provider_chat_message(msg.role, content_parts, created_at=msg.created_at, page_context=msg.page_context)
        )
    return _prepend_tool_guidance(
        items,
        locale=locale,
        timezone=timezone,
        enabled_tool_names=enabled_tool_names,
        memories=memories,
    )


def _append_event(
    session: Session,
    task_id: UUID,
    sequence_ref: list[int],
    event_type: str,
    payload: dict | None,
) -> None:
    _persist_generation_event(session, task_id, sequence_ref, event_type, payload)


async def _run_chat_title_job(
    *,
    chat_id: UUID,
    model_id: UUID,
    task_id: UUID,
    sequence_ref: list[int],
    assistant_message_id: UUID | None,
) -> None:
    with Session(engine) as session:
        chat = session.get(Chat, chat_id)
        model = session.get(ChatModel, model_id)
        if not chat or chat.is_deleted or not model:
            return
        history = session.scalars(
            select(ChatMessage)
            .where(ChatMessage.chat_id == chat.id)
            .where(ChatMessage.is_current.is_(True))
            .order_by(ChatMessage.created_at)
        ).all()
        if assistant_message_id:
            history = [msg for msg in history if msg.id != assistant_message_id]
            assistant = session.get(ChatMessage, assistant_message_id)
            if assistant:
                history = [*history, assistant]
        title = await _maybe_update_chat_title(
            session=session,
            chat=chat,
            model=model,
            history=history,
        )
        if not title:
            return
        _append_event(
            session,
            task_id,
            sequence_ref,
            "chat_title",
            {"chat_title": title, "chat_id": str(chat.id)},
        )


def _aggregated_message_usage_payload(
    session: Session, message_id: UUID
) -> dict[str, int | float | None]:
    usage = build_message_usage_map(session, [message_id]).get(message_id)
    if usage is None:
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "thinking_tokens": 0,
            "total_tokens": 0,
            "cost_usd": None,
            "queue_wait_ms": None,
            "time_to_first_token_ms": None,
            "generation_time_ms": None,
            "tokens_per_second": None,
        }
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cached_tokens": usage.cached_tokens,
        "thinking_tokens": usage.thinking_tokens,
        "total_tokens": usage.total_tokens,
        "cost_usd": usage.cost_usd,
        "queue_wait_ms": usage.queue_wait_ms,
        "time_to_first_token_ms": usage.time_to_first_token_ms,
        "generation_time_ms": usage.generation_time_ms,
        "tokens_per_second": usage.tokens_per_second,
    }


def _to_int_scalar(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        return int(value)
    if isinstance(value, tuple):
        return _to_int_scalar(value[0] if value else None, default=default)
    mapping = getattr(value, "_mapping", None)
    if mapping:
        first = next(iter(mapping.values()), None)
        return _to_int_scalar(first, default=default)
    return default


def _ensure_task_not_cancelled(session: Session, task_id: UUID) -> None:
    current = session.get(ChatGenerationTask, task_id)
    if current and current.status == GenerationStatus.cancelled:
        raise GenerationCancelledError("Generation cancelled by user")


async def _maybe_close_provider(provider: Any) -> None:
    async def _close(target: Any) -> bool:
        for method_name in ("aclose", "close"):
            fn = getattr(target, method_name, None)
            if not callable(fn):
                continue
            try:
                result = fn()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.debug(
                    "Provider cleanup failed for %s.%s",
                    target.__class__.__name__,
                    method_name,
                    exc_info=True,
                )
            return True
        return False

    if provider is None:
        return
    if await _close(provider):
        return
    client = getattr(provider, "client", None)
    if client is None:
        return
    await _close(client)


def _message_text_for_summary(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") in {"text", "input_text"} and item.get("text"):
                parts.append(str(item.get("text")))
            elif item.get("type") == "image_url":
                parts.append("[image]")
        return "\n".join(parts)
    return ""


def _build_summary_transcript(messages: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for message in messages:
        role = str(message.get("role", "user")).upper()
        text = _message_text_for_summary(message).strip()
        if not text:
            continue
        lines.append(f"{role}: {text}")
    transcript = "\n\n".join(lines)
    if len(transcript) > SUMMARY_MAX_TRANSCRIPT_CHARS:
        return transcript[-SUMMARY_MAX_TRANSCRIPT_CHARS:]
    return transcript


_CONTEXT_SUMMARY_PREFIX = "chatui:ctxsum:"
_CONTEXT_SUMMARY_TTL_SECONDS = 60 * 60 * 24 * 7


def _messages_hash(messages: list[dict[str, Any]]) -> str:
    raw = json.dumps(
        [(m.get("role"), m.get("content"), m.get("tool_calls")) for m in messages],
        sort_keys=True,
        default=str,
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_context_summary(chat_id: UUID) -> dict[str, Any] | None:
    try:
        from app.services.generation_event_bus import get_sync_redis

        raw = get_sync_redis().get(f"{_CONTEXT_SUMMARY_PREFIX}{chat_id}")
        data = json.loads(raw) if raw else None
        return data if isinstance(data, dict) else None
    except Exception:
        logger.debug("Context summary cache read failed chat=%s", chat_id, exc_info=True)
        return None


def _store_context_summary(chat_id: UUID, data: dict[str, Any]) -> None:
    try:
        from app.services.generation_event_bus import get_sync_redis

        get_sync_redis().set(
            f"{_CONTEXT_SUMMARY_PREFIX}{chat_id}",
            json.dumps(data, ensure_ascii=False),
            ex=_CONTEXT_SUMMARY_TTL_SECONDS,
        )
    except Exception:
        logger.debug("Context summary cache write failed chat=%s", chat_id, exc_info=True)


async def _summarize_context_if_needed(
    *,
    session: Session,
    task_id: UUID,
    sequence_ref: list[int],
    provider: Any,
    model: ChatModel,
    messages: list[dict[str, Any]],
    chat_id: UUID | None = None,
) -> list[dict[str, Any]]:
    token_limit = model.context_length
    if token_limit is None:
        return messages
    if len(messages) <= MAX_CONTEXT_MESSAGES and _estimate_tokens(messages) <= token_limit:
        return messages

    # Never summarize the system prefix (main prompt, project instructions, tools).
    leading_system = 0
    for item in messages:
        if item.get("role") != "system":
            break
        leading_system += 1
    head_len = max(SUMMARY_HEAD_MESSAGES, leading_system)
    head = messages[:head_len]
    tail = messages[-SUMMARY_TAIL_MESSAGES:]
    middle = messages[head_len:-SUMMARY_TAIL_MESSAGES]
    if not middle:
        return _truncate_messages(messages, token_limit=token_limit)

    # Reuse the previous turn's summary when it still covers a prefix of `middle`:
    # without this, every turn of a long chat paid a blocking summary LLM call.
    cached = _load_context_summary(chat_id) if chat_id else None
    prior_summary: str | None = None
    uncovered = middle
    if cached:
        covered = int(cached.get("covered") or 0)
        if 0 < covered <= len(middle) and cached.get("hash") == _messages_hash(middle[:covered]):
            prior_summary = str(cached.get("summary") or "") or None
            uncovered = middle[covered:]
    if prior_summary:
        reduced = [
            *head,
            {"role": "system", "content": f"Conversation summary so far:\n{prior_summary}"},
            *uncovered,
            *tail,
        ]
        if len(reduced) <= MAX_CONTEXT_MESSAGES and _estimate_tokens(reduced) <= token_limit:
            return reduced

    transcript = _build_summary_transcript(uncovered)
    if prior_summary:
        transcript = f"Earlier summary:\n{prior_summary}\n\nLater messages:\n{transcript}"
    if not transcript.strip():
        return _truncate_messages(messages, token_limit=token_limit)

    summary_request = [
        {
            "role": "system",
            "content": (
                "Summarize the earlier chat context so another assistant can continue seamlessly. "
                "Preserve user intent, constraints, decisions, unresolved tasks, and key facts. "
                "Use concise markdown bullets."
            ),
        },
        {
            "role": "user",
            "content": f"Summarize this prior conversation segment:\n\n{transcript}",
        },
    ]
    try:
        summary_response = await chat_with_langchain(provider, model.model_name, summary_request)
        summary_text = (summary_response.content or "").strip()
        summary_usage = getattr(summary_response, "usage", None)
        if summary_usage:
            task_row = session.get(ChatGenerationTask, task_id)
            chat_row = session.get(Chat, task_row.chat_id) if task_row else None
            if chat_row:
                session.add(
                    UsageEvent(
                        org_id=chat_row.org_id,
                        user_id=chat_row.user_id,
                        chat_id=chat_row.id,
                        message_id=task_row.assistant_message_id if task_row else None,
                        model_id=model.id,
                        prompt_tokens=summary_usage.prompt_tokens,
                        completion_tokens=summary_usage.completion_tokens,
                        total_tokens=summary_usage.total_tokens,
                        input_tokens=summary_usage.input_tokens,
                        output_tokens=summary_usage.output_tokens,
                        cached_tokens=summary_usage.cached_tokens,
                        thinking_tokens=summary_usage.thinking_tokens,
                    )
                )
                session.commit()
    except Exception:
        logger.exception("Context summarization failed for task=%s", task_id)
        return _truncate_messages(messages, token_limit=token_limit)

    if not summary_text:
        return _truncate_messages(messages, token_limit=token_limit)
    if chat_id:
        _store_context_summary(
            chat_id,
            {"covered": len(middle), "hash": _messages_hash(middle), "summary": summary_text},
        )

    summary_message = {
        "role": "system",
        "content": f"Conversation summary so far:\n{summary_text}",
    }
    summarized_messages = [*head, summary_message, *tail]
    if _estimate_tokens(summarized_messages) > token_limit:
        summarized_messages = [summary_message, *tail]
    if _estimate_tokens(summarized_messages) > token_limit:
        summarized_messages = _truncate_messages(summarized_messages, token_limit=token_limit)

    _append_event(
        session,
        task_id,
        sequence_ref,
        "tool_event",
        {
            "type": "context_summary",
            "id": str(uuid4()),
            "summary": summary_text,
            "output": {
                "original_message_count": len(messages),
                "used_message_count": len(summarized_messages),
            },
        },
    )
    return summarized_messages



def _persist_generation_usage_on_abort(
    session: Session,
    *,
    task_id: UUID,
    runtime_usage: ChatUsage | None,
    image_usages: list[dict[str, Any]] | None,
) -> None:
    task = session.get(ChatGenerationTask, task_id)
    if task is None:
        return
    chat = session.get(Chat, task.chat_id)
    if chat is None or chat.model_id is None:
        return
    assistant = session.get(ChatMessage, task.assistant_message_id)
    if assistant is None:
        return
    persist_partial_generation_usage(
        session,
        task_id=task.id,
        org_id=chat.org_id,
        user_id=chat.user_id,
        chat_id=chat.id,
        message_id=assistant.id,
        model_id=chat.model_id,
        runtime_usage=runtime_usage,
        image_usages=image_usages,
        metadata_json=task.metadata_json if isinstance(task.metadata_json, dict) else None,
    )


def _start_mcp_prefetch(
    session: Session, *, org_id: UUID, user_id: UUID
) -> "asyncio.Task[Any] | None":
    try:
        resolved = resolve_effective_mcp_servers(session, org_id=org_id, user_id=user_id)
    except Exception:
        logger.warning("MCP server resolution failed for prefetch", exc_info=True)
        return None
    if not resolved:
        return None
    # Own thread + event loop, like register_mcp_tools: MCP client sessions use
    # anyio cancel scopes that must not share the generation loop.
    return asyncio.ensure_future(
        asyncio.to_thread(
            asyncio.run,
            discover_resolved_mcp_snapshots(resolved, org_id=org_id, user_id=user_id),
        )
    )


def _start_agent_retrieval(
    agent_id: UUID | None, history: list[ChatMessage]
) -> "asyncio.Task[Any] | None":
    if not agent_id:
        return None
    latest = next(
        (
            item
            for item in reversed(history)
            if item.role == "user" and item.content and item.content.strip()
        ),
        None,
    )
    if latest is None:
        return None
    query = latest.content

    def _retrieve() -> Any:
        # Own session: runs in a worker thread alongside the main session.
        with Session(engine, expire_on_commit=False) as retrieval_session:
            chunks = retrieve_agent_chunks(
                retrieval_session, agent_id=agent_id, query=query, limit=6
            )
            for chunk, source, _score in chunks:
                # Touch attributes used after the session closes.
                _ = (chunk.content, source.id, source.title, source.url)
            return chunks

    return asyncio.ensure_future(asyncio.to_thread(_retrieve))


async def _run_generation(task_id: UUID) -> None:
    with Session(engine) as session:
        task = session.get(ChatGenerationTask, task_id)
        if not task:
            logger.warning("Generation task not found: %s", task_id)
            return
        if task.status != GenerationStatus.queued:
            logger.info(
                "Skipping task=%s with status=%s (already claimed or finished)",
                task_id,
                task.status,
            )
            return

        chat = session.get(Chat, task.chat_id)
        if not chat or chat.is_deleted:
            task.status = GenerationStatus.failed
            task.error = "Chat not found"
            session.commit()
            return

        model = session.get(ChatModel, chat.model_id) if chat.model_id else None
        if not model:
            task.status = GenerationStatus.failed
            task.error = "Model not found"
            session.commit()
            return
        model = ensure_model_capabilities(session, model)

        org = session.get(Org, chat.org_id)
        if not org:
            task.status = GenerationStatus.failed
            task.error = "Org not found"
            session.commit()
            return

        enabled = model.id in allowed_model_ids(session, chat.org_id, chat.user_id)
        if not enabled:
            task.status = GenerationStatus.failed
            task.error = "Model is not enabled for this organization"
            session.commit()
            return

        # Network/CPU-bound setup runs concurrently with the DB bookkeeping below:
        # MCP discovery (remote handshakes) and project-source retrieval (ONNX).
        mcp_prefetch = _start_mcp_prefetch(session, org_id=chat.org_id, user_id=chat.user_id)

        history = session.scalars(
            select(ChatMessage)
            .where(ChatMessage.chat_id == chat.id)
            .where(ChatMessage.is_current.is_(True))
            .order_by(ChatMessage.created_at)
        ).all()
        history = [msg for msg in history if msg.id != task.assistant_message_id]
        rag_prefetch = _start_agent_retrieval(chat.agent_id, history)
        history_attachments = session.scalars(
            select(ChatMessageAttachment).where(
                ChatMessageAttachment.message_id.in_([message.id for message in history])
            )
        ).all()
        attachments_by_message: dict[UUID, list[ChatMessageAttachment]] = {}
        for attachment in history_attachments:
            attachments_by_message.setdefault(attachment.message_id, []).append(attachment)

        provider: Any | None = None
        provider_config = require_provider_enabled(session, chat.org_id, model.provider)

        prompt_cache_enabled = not chat.is_incognito
        requested_reasoning_effort = (
            (task.metadata_json or {}).get("reasoning_effort")
            if isinstance(task.metadata_json, dict)
            else None
        )
        provider = get_provider_for_org(
            session,
            chat.org_id,
            model.provider,
            org_config=provider_config,
            reasoning_effort=requested_reasoning_effort or model.reasoning_effort,
            prompt_cache_key=f"chat:{chat.id}" if prompt_cache_enabled else None,
            prompt_cache_retention=(
                settings.openai_prompt_cache_retention if prompt_cache_enabled else None
            ),
            prompt_cache_enabled=prompt_cache_enabled,
            prefer_responses_api=prefer_responses_api_for_model(model),
            openrouter_endpoint=model.openrouter_endpoint,
        )

        sequence = session.exec(
            select(func.max(ChatGenerationEvent.sequence)).where(
                ChatGenerationEvent.task_id == task.id
            )
        ).one_or_none()
        sequence_ref = [_to_int_scalar(sequence, default=0)]

        claimed = session.exec(
            update(ChatGenerationTask)
            .where(
                ChatGenerationTask.id == task.id,
                ChatGenerationTask.status == GenerationStatus.queued,
            )
            .values(
                status=GenerationStatus.running,
                started_at=datetime.utcnow(),
                metadata_json={
                    "model_id": str(model.id),
                    "model_name": model.display_name,
                    **(task.metadata_json or {}),
                },
            )
        )
        session.commit()
        if (claimed.rowcount or 0) == 0:
            logger.info("Task=%s was claimed by another worker; skipping", task.id)
            await _maybe_close_provider(provider)
            return
        chat.last_activity_at = datetime.utcnow()
        session.add(chat)
        session.commit()
        task = session.get(ChatGenerationTask, task.id) or task

        assistant_message = session.get(ChatMessage, task.assistant_message_id)
        if not assistant_message:
            task.status = GenerationStatus.failed
            task.error = "Assistant message not found"
            session.commit()
            await _maybe_close_provider(provider)
            return

        task.status = GenerationStatus.streaming
        assistant_message.status = "generating"
        assistant_message.started_at = datetime.utcnow()
        session.add(assistant_message)
        session.commit()

        chat_user = session.get(User, chat.user_id)
        requested_web_enabled = (
            task.metadata_json.get("web_search_enabled")
            if isinstance(task.metadata_json, dict)
            else None
        )
        effective_web_search_enabled = _effective_web_tool_enabled(
            org.web_search_enabled,
            requested_web_enabled,
        )
        effective_web_scrape_enabled = _effective_web_tool_enabled(
            org.web_scrape_enabled,
            requested_web_enabled,
        )
        pending_tool_attachments: list[dict[str, Any]] = []
        is_subagent_chat = bool(chat.is_subagent)
        if mcp_prefetch is not None:
            # Warms the discovery cache; register_mcp_tools then reads it instantly.
            # Bounded: on timeout register_mcp_tools still resolves on its own.
            await asyncio.wait(
                {mcp_prefetch},
                timeout=float(settings.mcp_connect_timeout_seconds) + 5.0,
            )
        tool_registry = _build_tool_registry(
            session,
            chat.org_id,
            chat_id=chat.id,
            preferred_provider=model.provider,
            web_tools_enabled=not _grounding_enabled(org, model.provider),
            web_search_enabled=effective_web_search_enabled,
            web_scrape_enabled=effective_web_scrape_enabled,
            exec_policy=(
                _resolve_exec_policy(
                    org.exec_policy,
                    (task.metadata_json or {}).get("code_execution_enabled"),
                )
            ),
            locale=task.metadata_json.get("locale") if task.metadata_json else None,
            memory_enabled=(
                False
                if is_subagent_chat or chat.is_incognito
                else (chat_user.memory_enabled if chat_user else False)
            ),
            user_id=chat.user_id,
            agent_id=chat.agent_id,
            pending_attachments=pending_tool_attachments,
            allow_subagents=not is_subagent_chat,
            parent_task_id=task.id,
            parent_metadata=task.metadata_json if isinstance(task.metadata_json, dict) else None,
            allow_cowork=not is_subagent_chat,
            generation_task_id=task.id,
        )
        user_memories = None
        if (
            not is_subagent_chat
            and not chat.is_incognito
            and chat_user
            and chat_user.memory_enabled
        ):
            mem_rows = session.scalars(
                select(UserMemory)
                .where(UserMemory.user_id == chat_user.id)
                .order_by(UserMemory.created_at)
            ).all()
            if mem_rows:
                user_memories = [{"id": str(m.id), "content": m.content} for m in mem_rows]
        title_task: asyncio.Task[None] | None = None
        usage: ChatUsage | None = None
        image_usages: list[dict[str, Any]] = []
        try:
            if not is_subagent_chat:
                title_task = asyncio.create_task(
                    _run_chat_title_job(
                        chat_id=chat.id,
                        model_id=model.id,
                        task_id=task.id,
                        sequence_ref=sequence_ref,
                        assistant_message_id=assistant_message.id,
                    )
                )
            messages = _build_provider_messages(
                history=history,
                attachments_by_message=attachments_by_message,
                model=model,
                locale=task.metadata_json.get("locale") if task.metadata_json else None,
                timezone=task.metadata_json.get("timezone") if task.metadata_json else None,
                enabled_tool_names=[spec.name for spec in tool_registry.all_specs()],
                memories=user_memories,
            )
            active_cowork = get_active_document(session, chat.id)
            if active_cowork:
                edit_note = build_user_edit_context_message(active_cowork)
                if edit_note:
                    messages.append({"role": "system", "content": edit_note})
            agent_sources: list[dict[str, Any]] = []
            if chat.agent_id:
                agent = session.get(Agent, chat.agent_id)
                if agent and agent.master_prompt and agent.master_prompt.strip():
                    # Keep index 0 as the main+datetime system message so clock context
                    # stays first if anything keeps only messages[0].
                    insert_at = 1 if messages and messages[0].get("role") == "system" else 0
                    messages.insert(
                        insert_at,
                        {
                            "role": "system",
                            "content": (
                                "Project instructions (always follow these):\n"
                                f"{agent.master_prompt.strip()}"
                            ),
                        },
                    )
                latest_user_message = next(
                    (
                        item
                        for item in reversed(history)
                        if item.role == "user" and item.content and item.content.strip()
                    ),
                    None,
                )
                if latest_user_message:
                    retrieval_event_id = str(uuid4())
                    _append_event(
                        session,
                        task.id,
                        sequence_ref,
                        "tool_event",
                        {
                            "type": "tool_call",
                            "id": retrieval_event_id,
                            "tool_name": "agent_source_retrieval",
                            "state": "start",
                            "input_preview": (latest_user_message.content or "")[:160],
                        },
                    )
                    agent_tool_ctx = AgentToolContext(
                        session=session,
                        agent_id=chat.agent_id,
                        user_id=chat.user_id,
                    )
                    chunks = None
                    if rag_prefetch is not None:
                        try:
                            chunks = await rag_prefetch
                        except Exception:
                            logger.warning(
                                "Prefetched retrieval failed for task=%s", task.id, exc_info=True
                            )
                    if chunks is None:
                        chunks = retrieve_agent_chunks(
                            session,
                            agent_id=chat.agent_id,
                            query=latest_user_message.content,
                            limit=6,
                        )
                    context_blocks: list[str] = []
                    seen_agent_source_ids: set[str] = set()
                    for idx, (chunk, source, _score) in enumerate(chunks, start=1):
                        source_key = str(source.id)
                        if source_key not in seen_agent_source_ids:
                            seen_agent_source_ids.add(source_key)
                            catalog_id = agent_tool_ctx.number_for(source.id)
                            agent_sources.append(
                                {
                                    "source_id": source_key,
                                    "catalog_id": catalog_id,
                                    "host": "project",
                                    "title": source.title,
                                    "url": source.url,
                                    "snippet": chunk.content[:300],
                                }
                            )
                        context_blocks.append(f"[Source {idx}] {source.title}\n{chunk.content}")
                    _append_event(
                        session,
                        task.id,
                        sequence_ref,
                        "tool_event",
                        {
                            "type": "tool_call",
                            "id": retrieval_event_id,
                            "tool_name": "agent_source_retrieval",
                            "state": "end",
                            "output": {
                                "status": "ok",
                                "result_preview": (
                                    f"Retrieved {len(chunks)} source chunks"
                                    if chunks
                                    else "No matching source chunks found"
                                ),
                            },
                        },
                    )
                    all_sources = session.scalars(
                        select(AgentSource)
                        .where(AgentSource.agent_id == chat.agent_id)
                        .order_by(AgentSource.created_at)
                    ).all()
                    catalog_lines = []
                    for idx, source in enumerate(all_sources, start=1):
                        if source.status == AgentSourceStatus.ready:
                            catalog_lines.append(f"- [{idx}] \"{source.title}\"")
                        else:
                            status = (
                                source.status.value
                                if hasattr(source.status, "value")
                                else str(source.status)
                            )
                            catalog_lines.append(
                                f"- [{idx}] \"{source.title}\" (not ready: {status})"
                            )
                    guidance = (
                        "You are answering inside a project that has attached documents "
                        "(\"sources\"). Work like a careful research assistant grounded in "
                        "these sources:\n"
                        "- Each source has a small numeric id (shown below). Refer to sources "
                        "by that number - never invent ids.\n"
                        "- Use `search_project_sources` to find relevant passages, and "
                        "`read_project_source` (passing the numeric id) to read the full "
                        "document when a passage matters. Prefer reading the actual document "
                        "over relying on a single snippet.\n"
                        "- For data analysis, CSV/XLSX processing, plotting, or other "
                        "file-based work on project documents, use `code_execution`. Project "
                        "source files are mounted read-only under `/inputs/project/` as "
                        "`<source_id>_<sanitized_name>` (original file bytes when available).\n"
                        "- Run multiple searches and read more than one source when the "
                        "question is broad or comparative. Do not stop after one search.\n"
                        "- Base your answer on the sources and cite them inline with numeric "
                        "markers like [1] matching the source ids below. If the sources do not "
                        "cover something, say so instead of guessing.\n"
                    )
                    if catalog_lines:
                        guidance += (
                            "\nAvailable sources in this project:\n"
                            + "\n".join(catalog_lines)
                        )
                        project_paths = []
                        for idx, source in enumerate(all_sources, start=1):
                            if source.status != AgentSourceStatus.ready:
                                continue
                            project_paths.append(
                                f"- [{idx}] \"{source.title}\" -> "
                                f"{project_source_exec_path(source)}"
                            )
                        if project_paths:
                            guidance += (
                                "\n\nProject source files for code_execution "
                                "(/inputs/project/):\n" + "\n".join(project_paths)
                            )
                    if context_blocks:
                        guidance += (
                            "\n\nRelevant passages for the latest question (starting point - "
                            "read the full sources if needed):\n"
                            + "\n\n".join(context_blocks)
                        )
                    messages.append({"role": "system", "content": guidance})
            messages = await _summarize_context_if_needed(
                session=session,
                task_id=task.id,
                sequence_ref=sequence_ref,
                provider=provider,
                model=model,
                messages=messages,
                chat_id=None if chat.is_incognito else chat.id,
            )

            usage = ChatUsage(0, 0, 0, 0, 0, 0, 0)
            tool_attachments: list[dict] | None = None
            tool_sources: list[dict] | None = None
            image_usages = []
            feature_events: list[str] = []

            _ensure_task_not_cancelled(session, task.id)
            if _is_image_output_model(model):
                latest_user_message = next(
                    (item for item in reversed(history) if item.role == "user"),
                    None,
                )
                latest_user_attachments = (
                    attachments_by_message.get(latest_user_message.id, [])
                    if latest_user_message
                    else []
                )
                image_prompt = (
                    latest_user_message.content
                    if latest_user_message and latest_user_message.content
                    else (history[-1].content if history else "")
                )
                if latest_user_attachments:
                    attachment_lines = "\n".join(
                        f"- {attachment.file_name} ({attachment.content_type})"
                        for attachment in latest_user_attachments
                    )
                    image_prompt = (
                        f"{image_prompt}\n\nUser-attached files:\n{attachment_lines}"
                    ).strip()
                _append_event(
                    session,
                    task.id,
                    sequence_ref,
                    "activity",
                    {"label": "Generating image", "state": "start"},
                )
                image_context = ImageToolContext(
                    session=session,
                    org_id=str(chat.org_id),
                    chat_id=str(chat.id),
                    user_id=str(chat.user_id),
                )
                if model.provider in {"gemini", "vertex"}:
                    # Conversational image models resolve "edit it" / "the first one"
                    # themselves from turns + images, and may answer in text.
                    image_result = await converse_with_image_model(
                        image_context,
                        model=model,
                        history=list(history),
                        attachments_by_message=attachments_by_message,
                    )
                else:
                    # Images APIs take one prompt: edit the newest chat image (latest-turn
                    # uploads win, extras become references) or generate from scratch.
                    image_catalog = build_chat_image_catalog(session, str(chat.id))
                    latest_turn_images = [
                        entry
                        for entry in image_catalog
                        if latest_user_message
                        and entry.get("message_id") == str(latest_user_message.id)
                    ]
                    if latest_turn_images:
                        edit_base_id = str(latest_turn_images[0]["attachment_id"])
                        edit_reference_ids = [
                            str(entry["attachment_id"]) for entry in latest_turn_images[1:]
                        ]
                    elif image_catalog:
                        edit_base_id = str(image_catalog[-1]["attachment_id"])
                        edit_reference_ids = []
                    else:
                        edit_base_id = None
                        edit_reference_ids = []
                    if edit_base_id:
                        image_result = await edit_image(
                            image_context,
                            prompt=image_prompt,
                            image_id=edit_base_id,
                            reference_image_ids=edit_reference_ids or None,
                            model_override=model,
                        )
                    else:
                        image_result = await generate_image(
                            image_context,
                            prompt=image_prompt,
                            model_override=model,
                        )
                _ensure_task_not_cancelled(session, task.id)
                image_text = str((image_result.output or {}).get("text") or "").strip()
                if not image_result.attachments and not image_text:
                    raise RuntimeError(
                        str(
                            (image_result.output or {}).get("error")
                            or "The image model returned no image."
                        )
                    )
                if image_text:
                    assistant_message.content = image_text
                if image_result.attachments:
                    persist_tool_attachment_dicts(
                        session,
                        chat_id=chat.id,
                        message_id=assistant_message.id,
                        items=list(image_result.attachments),
                    )
                usage_event = UsageEvent(
                    org_id=chat.org_id,
                    user_id=chat.user_id,
                    chat_id=chat.id,
                    message_id=assistant_message.id,
                    model_id=model.id,
                    **image_usage_token_fields(image_result.output),
                    image_width=image_result.output.get("image_width"),
                    image_height=image_result.output.get("image_height"),
                    image_count=image_result.output.get("image_count"),
                    image_format=image_result.output.get("image_format"),
                )
                session.add(usage_event)
                session.commit()
                mark_generation_usage_persisted(session, task.id)
                # Do not await title before done — that leaves the stop button
                # stuck after the answer is already on screen. finally awaits it.
                if image_result.attachments:
                    _append_event(
                        session,
                        task.id,
                        sequence_ref,
                        "tool_event",
                        {
                            "type": "tool_call",
                            "id": f"image:{assistant_message.id}",
                            "tool_name": "generate_image",
                            "state": "end",
                            "action_summary": "Generating image",
                            "output": {
                                "status": "ok",
                                "attachments": image_result.attachments,
                            },
                        },
                    )
                completed_at = datetime.utcnow()
                assistant_message.status = "done"
                assistant_message.completed_at = completed_at
                session.add(assistant_message)
                task.status = GenerationStatus.completed
                task.completed_at = completed_at
                session.commit()
                if image_text:
                    _append_event(
                        session, task.id, sequence_ref, "delta", {"delta": image_text}
                    )
                _append_event(
                    session,
                    task.id,
                    sequence_ref,
                    "done",
                    {
                        "done": True,
                        "message_id": str(assistant_message.id),
                        "content": image_text,
                        "model_name": model.display_name,
                        "model_id": str(model.id),
                        "attachments": image_result.attachments or [],
                        "usage": _aggregated_message_usage_payload(
                            session, assistant_message.id
                        ),
                    },
                )
                _queue_project_chat_index(session, chat)
                return

            grounding_enabled = _grounding_enabled(org, model.provider)
            if grounding_enabled and hasattr(provider, "chat_grounded"):
                response = await provider.chat_grounded(model.model_name, messages)
                _ensure_task_not_cancelled(session, task.id)
                response.sources = await _normalize_sources(response.sources or [])
                assistant_message.content = response.content or ""
                session.add(assistant_message)
                session.commit()
                usage = response.usage
                tool_sources = response.sources or None
                _append_event(
                    session,
                    task.id,
                    sequence_ref,
                    "delta",
                    {"delta": assistant_message.content},
                )
            elif tool_registry and hasattr(provider, "chat_with_tools"):
                activity_sender = _DbEventSender(session, task.id, sequence_ref)
                tool_event_sender = _DbToolEventSender(
                    session,
                    task.id,
                    sequence_ref,
                    chat_id=chat.id,
                    message_id=assistant_message.id,
                )
                delta_sender = _DbDeltaSender(
                    session,
                    task.id,
                    sequence_ref,
                    assistant_message=assistant_message,
                    chat=chat,
                )
                from app.services.integrations.write_approval import (
                    get_always_allow_providers,
                    upsert_always_allow,
                )
                from app.services.integrations.write_approval_context import (
                    WriteApprovalContext,
                )

                def _get_always() -> set[str]:
                    return get_always_allow_providers(
                        session, user_id=chat.user_id, org_id=chat.org_id
                    )

                def _set_always(providers: set[str]) -> None:
                    upsert_always_allow(
                        session,
                        user_id=chat.user_id,
                        org_id=chat.org_id,
                        provider_ids=providers,
                    )

                def _set_awaiting(payload: dict) -> None:
                    task_row = session.get(ChatGenerationTask, task.id)
                    if not task_row:
                        return
                    task_row.status = GenerationStatus.awaiting_approval
                    meta = dict(task_row.metadata_json or {})
                    meta["write_approval"] = payload
                    task_row.metadata_json = meta
                    session.add(task_row)
                    session.commit()

                def _set_streaming() -> None:
                    task_row = session.get(ChatGenerationTask, task.id)
                    if not task_row:
                        return
                    if task_row.status == GenerationStatus.awaiting_approval:
                        task_row.status = GenerationStatus.streaming
                    meta = dict(task_row.metadata_json or {})
                    meta.pop("write_approval", None)
                    task_row.metadata_json = meta
                    session.add(task_row)
                    session.commit()

                write_ctx = WriteApprovalContext(
                    task_id=task.id,
                    chat_id=chat.id,
                    org_id=chat.org_id,
                    user_id=chat.user_id,
                    get_always_providers=_get_always,
                    set_always_providers=_set_always,
                    set_task_awaiting=_set_awaiting,
                    set_task_streaming=_set_streaming,
                )
                task_meta = (
                    task.metadata_json if isinstance(task.metadata_json, dict) else None
                )
                agent_checkpoint = load_agent_checkpoint(task_meta)
                resume_state = agent_checkpoint
                if agent_checkpoint:
                    from app.services.chat_filespace import filespace_chat_id
                    from app.services.tools.exec_session import (
                        close_exec_session,
                        exec_session_key,
                    )

                    close_exec_session(
                        exec_session_key(generation_task_id=str(task.id), exec_session_id=None),
                        filespace_id=str(filespace_chat_id(chat, chat_id=chat.id)),
                    )
                    pending_tool_attachments = list(
                        agent_checkpoint.get("attachments") or pending_tool_attachments
                    )

                async def _on_step_checkpoint(state: dict[str, Any]) -> None:
                    persist_agent_checkpoint(
                        session,
                        task.id,
                        build_checkpoint_payload(
                            next_step=int(state["next_step"]),
                            messages=state["messages"],
                            attachments=state["attachments"],
                            scrape_sources=state["scrape_sources"],
                            other_sources=state["other_sources"],
                            image_usages=state["image_usages"],
                            usage=state.get("usage"),
                            consecutive_empty=int(state.get("consecutive_empty") or 0),
                            consecutive_length=int(state.get("consecutive_length") or 0),
                        ),
                    )

                content, tool_attachments, tool_sources, image_usages, last_usage = (
                    await _run_agentic_loop(
                        provider=provider,
                        model=model,
                        messages=messages,
                        tool_registry=tool_registry,
                        pending_attachments=pending_tool_attachments,
                        activity_sender=activity_sender,
                        tool_event_sender=tool_event_sender,
                        delta_sender=delta_sender,
                        write_approval=write_ctx,
                        feature_events=feature_events,
                        resume_state=resume_state,
                        on_step_checkpoint=_on_step_checkpoint,
                    )
                )
                _ensure_task_not_cancelled(session, task.id)
                assistant_message.content = content
                session.add(assistant_message)
                session.commit()
                usage = last_usage or usage
                if tool_sources:
                    tool_sources = await _normalize_sources(tool_sources)
                merged_sources: list[dict[str, Any]] = []
                if tool_sources:
                    merged_sources.extend(tool_sources)
                if agent_sources:
                    merged_sources.extend(agent_sources)
                if merged_sources:
                    assistant_message.sources = _dedupe_sources(merged_sources)
                    session.add(assistant_message)
                    session.commit()
                if tool_attachments:
                    pending_inline = [
                        item
                        for item in tool_attachments
                        if isinstance(item, dict)
                        and isinstance(item.get("data_base64"), str)
                        and item.get("data_base64")
                        and str(item.get("file_name") or "").strip()
                    ]
                    if pending_inline:
                        existing_names = set(
                            session.scalars(
                                select(ChatMessageAttachment.file_name).where(
                                    ChatMessageAttachment.message_id
                                    == assistant_message.id
                                )
                            ).all()
                        )
                        remaining = [
                            item
                            for item in pending_inline
                            if str(item.get("file_name")).strip()
                            not in existing_names
                        ]
                    else:
                        remaining = []
                    if remaining:
                        persist_tool_attachment_dicts(
                            session,
                            chat_id=chat.id,
                            message_id=assistant_message.id,
                            items=list(remaining),
                        )
                if not delta_sender.emitted:
                    _append_event(
                        session,
                        task.id,
                        sequence_ref,
                        "delta",
                        {"delta": content},
                    )
            else:
                if hasattr(provider, "chat_stream"):
                    assistant_content = ""
                    episode_reasoning = ""
                    episode_id = "reasoning_0"
                    last_emitted_reasoning_len = 0
                    async for chunk in chat_stream_with_langchain(provider, model.model_name, messages):
                        _ensure_task_not_cancelled(session, task.id)
                        if getattr(chunk, "reasoning_content", None):
                            chunk_episode = getattr(chunk, "reasoning_id", None) or "reasoning_0"
                            if chunk_episode != episode_id:
                                if episode_reasoning:
                                    _append_event(
                                        session,
                                        task.id,
                                        sequence_ref,
                                        "tool_event",
                                        {
                                            "type": "reasoning",
                                            "id": episode_id,
                                            "content": episode_reasoning,
                                        },
                                    )
                                episode_id = chunk_episode
                                episode_reasoning = ""
                                last_emitted_reasoning_len = 0
                            piece = chunk.reasoning_content
                            if not episode_reasoning:
                                episode_reasoning = piece
                            elif piece.startswith(episode_reasoning):
                                episode_reasoning = piece
                            elif episode_reasoning.endswith(piece):
                                piece = ""
                            else:
                                episode_reasoning += piece
                            if piece and (
                                last_emitted_reasoning_len == 0
                                or len(episode_reasoning) - last_emitted_reasoning_len >= 80
                            ):
                                last_emitted_reasoning_len = len(episode_reasoning)
                                _append_event(
                                    session,
                                    task.id,
                                    sequence_ref,
                                    "tool_event",
                                    {
                                        "type": "reasoning",
                                        "id": episode_id,
                                        "content": episode_reasoning,
                                    },
                                )
                        if chunk.content:
                            assistant_content += chunk.content
                            assistant_message.content = assistant_content
                            session.add(assistant_message)
                            chat.last_activity_at = datetime.utcnow()
                            session.add(chat)
                            session.commit()
                            _append_event(
                                session,
                                task.id,
                                sequence_ref,
                                "delta",
                                {"delta": chunk.content},
                            )
                        if chunk.usage:
                            usage = chunk.usage
                    if episode_reasoning:
                        _append_event(
                            session,
                            task.id,
                            sequence_ref,
                            "tool_event",
                            {
                                "type": "reasoning",
                                "id": episode_id,
                                "content": episode_reasoning,
                            },
                        )
                    assistant_message.content = assistant_content
                    session.add(assistant_message)
                    session.commit()
                else:
                    response = await chat_with_langchain(provider, model.model_name, messages)
                    _ensure_task_not_cancelled(session, task.id)
                    assistant_message.content = response.content or ""
                    session.add(assistant_message)
                    session.commit()
                    usage = response.usage
                    reasoning_content = getattr(response, "reasoning_content", None)
                    if reasoning_content:
                        _append_event(
                            session,
                            task.id,
                            sequence_ref,
                            "tool_event",
                            {
                                "type": "reasoning",
                                "id": "reasoning_0",
                                "content": reasoning_content,
                            },
                        )
                    _append_event(
                        session,
                        task.id,
                        sequence_ref,
                        "delta",
                        {"delta": assistant_message.content},
                    )

            usage_event = UsageEvent(
                org_id=chat.org_id,
                user_id=chat.user_id,
                chat_id=chat.id,
                message_id=assistant_message.id,
                model_id=model.id,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens,
                thinking_tokens=usage.thinking_tokens,
            )
            session.add(usage_event)
            session.commit()
            mark_generation_usage_persisted(session, task.id)
            if image_usages:
                persist_tool_model_usage_events(
                    session,
                    org_id=chat.org_id,
                    user_id=chat.user_id,
                    chat_id=chat.id,
                    message_id=assistant_message.id,
                    items=image_usages,
                )
                session.commit()
            if feature_events:
                persist_feature_events(
                    session,
                    org_id=chat.org_id,
                    user_id=chat.user_id,
                    chat_id=chat.id,
                    features=feature_events,
                )
                session.commit()

            # Emit done before awaiting the title job so the client can clear
            # the stop button as soon as the answer is finished. Title still
            # runs in finally and updates chat.title in the DB for refetch.
            completed_at = datetime.utcnow()
            assistant_message.status = "done"
            assistant_message.completed_at = completed_at
            session.add(assistant_message)
            task.status = GenerationStatus.completed
            task.completed_at = completed_at
            session.commit()
            clear_agent_checkpoint(session, task.id)
            stored_attachments = session.scalars(
                select(ChatMessageAttachment).where(
                    ChatMessageAttachment.message_id == assistant_message.id
                )
            ).all()
            client_attachments = [
                {
                    "id": str(item.id),
                    "file_name": item.file_name,
                    "content_type": item.content_type,
                    "content_url": _attachment_content_url(item.id),
                }
                for item in stored_attachments
            ]
            _append_event(
                session,
                task.id,
                sequence_ref,
                "done",
                {
                    "done": True,
                    "message_id": str(assistant_message.id),
                    "content": assistant_message.content,
                    "model_name": model.display_name,
                    "model_id": str(model.id),
                    "attachments": client_attachments or tool_attachments or [],
                    "sources": assistant_message.sources or [],
                    "usage": _aggregated_message_usage_payload(
                        session, assistant_message.id
                    ),
                },
            )
            synced_doc = mark_assistant_synced(session, chat.id)
            if synced_doc:
                _append_event(
                    session,
                    task.id,
                    sequence_ref,
                    "tool_event",
                    {
                        "type": "coworking",
                        "action": "update",
                        "document_id": str(synced_doc.id),
                        "title": synced_doc.title,
                        "file_name": synced_doc.file_name,
                        "format": (
                            synced_doc.format.value
                            if hasattr(synced_doc.format, "value")
                            else synced_doc.format
                        ),
                        "language": synced_doc.language,
                        "version": synced_doc.version,
                        "last_assistant_version": synced_doc.last_assistant_version,
                        "user_edited": False,
                        "content": synced_doc.content
                        if len(synced_doc.content or "") <= 50_000
                        else None,
                        "output": {"status": "ok", "synced": True},
                    },
                )
            _queue_project_chat_index(session, chat)
        except GenerationCancelledError:
            logger.info("Generation cancelled for task=%s", task_id)
            try:
                session.rollback()
            except Exception:
                pass
            _persist_generation_usage_on_abort(
                session,
                task_id=task_id,
                runtime_usage=usage,
                image_usages=image_usages,
            )
            return
        except Exception as exc:  # noqa: BLE001
            exc_name = type(exc).__name__
            if exc_name in ("SoftTimeLimitExceeded", "TimeLimitExceeded"):
                logger.error("Generation timed out for task=%s", task_id)
                exc = Exception("Generation timed out. The request took too long to complete.")
            else:
                logger.exception("Generation failed for task=%s", task_id)
            # Clear failed transaction state before any ORM writes.
            try:
                session.rollback()
            except Exception:
                pass
            _persist_generation_usage_on_abort(
                session,
                task_id=task_id,
                runtime_usage=usage,
                image_usages=image_usages,
            )
            task = session.get(ChatGenerationTask, task_id) or task
            assistant_message = session.get(ChatMessage, task.assistant_message_id) or assistant_message
            error_text = str(exc) or "Generation failed"
            assistant_message.status = "failed"
            assistant_message.completed_at = datetime.utcnow()
            assistant_message.error_message = error_text
            if not (assistant_message.content or "").strip():
                assistant_message.content = error_text
            session.add(assistant_message)
            task.status = GenerationStatus.failed
            task.error = error_text
            session.commit()
            # Emit before waiting on the title job so the client leaves "streaming".
            _append_event(
                session,
                task.id,
                sequence_ref,
                "error",
                {"error": error_text},
            )
            if title_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(title_task), timeout=5.0)
                except asyncio.TimeoutError:
                    logger.debug("Chat title job still running after generation error")
                except Exception:
                    logger.debug("Chat title job failed", exc_info=True)
        finally:
            try:
                from app.services.chat_filespace import filespace_chat_id
                from app.services.tools.exec_session import (
                    close_exec_session,
                    exec_session_key,
                )

                close_exec_session(
                    exec_session_key(generation_task_id=str(task_id), exec_session_id=None),
                    filespace_id=str(filespace_chat_id(chat, chat_id=chat.id)),
                )
            except Exception:
                logger.debug("Exec session cleanup failed task=%s", task_id, exc_info=True)
            if title_task is not None and not title_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(title_task), timeout=30.0)
                except asyncio.TimeoutError:
                    logger.debug("Chat title job timed out after generation finished")
                    title_task.cancel()
                except Exception:
                    logger.debug("Chat title job failed", exc_info=True)
            try:
                persist_responses_api_discovery(session, model, provider)
            except Exception:
                logger.debug(
                    "Failed to persist uses_responses_api for model=%s",
                    getattr(model, "id", None),
                    exc_info=True,
                )
            await _maybe_close_provider(provider)
            try:
                # Delay so clients still replaying the tail of the stream finish first.
                compact_generation_events.apply_async(
                    args=[str(task_id)], countdown=_DELTA_COMPACTION_DELAY_SECONDS
                )
            except Exception:
                logger.debug("Failed to schedule delta compaction task=%s", task_id, exc_info=True)


_DELTA_COMPACTION_DELAY_SECONDS = 120


@celery_app.task(name="chatui.compact_generation_events")
def compact_generation_events(task_id: str) -> int:
    from app.services.generation_event_compaction import compact_task_delta_events

    with Session(engine) as session:
        return compact_task_delta_events(session, UUID(task_id))


@celery_app.task(name="chatui.compact_generation_events_backlog")
def compact_generation_events_backlog() -> dict[str, int]:
    from app.services.generation_event_compaction import compact_backlog

    with Session(engine) as session:
        return compact_backlog(session)


# Reuse one event loop per Celery worker process. asyncio.run() creates and
# closes a loop per task; OpenAI's httpx wrapper then schedules aclose() on the
# *next* running loop during GC, which raises "Event loop is closed".
_worker_loop: asyncio.AbstractEventLoop | None = None


def _run_coro(coro: Any) -> Any:
    global _worker_loop
    if _worker_loop is None or _worker_loop.is_closed():
        _worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_worker_loop)
    return _worker_loop.run_until_complete(coro)


@celery_app.task(
    name="chatui.generate_chat_response",
    queue="generation",
    soft_time_limit=60 * 15,
    time_limit=60 * 20,
)
def generate_chat_response(task_id: str) -> None:
    _run_coro(_run_generation(UUID(task_id)))


@celery_app.task(
    name="chatui.reindex_agent_source",
    queue="embedding",
    soft_time_limit=60 * 60 * 12,
    time_limit=60 * 60 * 12 + 300,
)
def reindex_agent_source(source_id: str) -> None:
    with Session(engine) as session:
        source = session.get(AgentSource, UUID(source_id))
        if not source:
            logger.warning("Agent source not found for reindex: %s", source_id)
            return
        chunks_count, error = reindex_source(session, source)
        session.commit()
        if error:
            logger.error(
                "Agent source reindex failed source_id=%s error=%s",
                source_id,
                error,
            )
            raise RuntimeError(f"Agent source reindex failed: {error}")
        logger.info(
            "Agent source reindex complete source_id=%s chunks=%s",
            source_id,
            chunks_count,
        )


@celery_app.task(
    name="chatui.index_project_chat",
    queue="embedding",
    soft_time_limit=60 * 30,
    time_limit=60 * 35,
)
def index_project_chat(chat_id: str) -> None:
    with Session(engine) as session:
        chat = session.get(Chat, UUID(chat_id))
        if not chat or chat.is_deleted or chat.is_incognito or not chat.agent_id:
            return
        source = upsert_project_chat_source(session, chat)
        if source is None:
            session.commit()
            return
        chunks_count, error = reindex_source(session, source)
        session.commit()
        if error:
            logger.error(
                "Project chat index failed chat_id=%s source_id=%s error=%s",
                chat_id,
                source.id,
                error,
            )
            raise RuntimeError(f"Project chat index failed: {error}")
        logger.info(
            "Project chat index complete chat_id=%s source_id=%s chunks=%s",
            chat_id,
            source.id,
            chunks_count,
        )


# Legacy task name kept so in-flight/queued jobs from before the rename still run.
@celery_app.task(
    name="chatui.index_space_chat",
    queue="embedding",
    soft_time_limit=60 * 30,
    time_limit=60 * 35,
)
def index_space_chat(chat_id: str) -> None:
    return index_project_chat.run(chat_id)


def _delete_chat_files(session: Session, chat_ids: list[UUID]) -> None:
    if not chat_ids:
        return

    uploads = session.scalars(
        select(ChatUpload).where(ChatUpload.chat_id.in_(chat_ids))
    ).all()
    for upload in uploads:
        delete_file(upload.file_path)
    session.exec(delete(ChatUpload).where(ChatUpload.chat_id.in_(chat_ids)))

    message_ids = session.scalars(
        select(ChatMessage.id).where(ChatMessage.chat_id.in_(chat_ids))
    ).all()
    if not message_ids:
        return
    attachments = session.scalars(
        select(ChatMessageAttachment).where(
            ChatMessageAttachment.message_id.in_(message_ids)
        )
    ).all()
    for attachment in attachments:
        delete_file(attachment.file_path)
    session.exec(
        delete(ChatMessageAttachment).where(
            ChatMessageAttachment.message_id.in_(message_ids)
        )
    )


def _delete_expired_chat(session: Session, chat: Chat) -> None:
    _delete_chat_files(session, [chat.id])
    message_ids = session.scalars(
        select(ChatMessage.id).where(ChatMessage.chat_id == chat.id)
    ).all()
    session.exec(
        update(UsageEvent)
        .where(UsageEvent.chat_id == chat.id)
        .values(chat_id=None)
    )
    if message_ids:
        session.exec(
            update(UsageEvent)
            .where(UsageEvent.message_id.in_(message_ids))
            .values(message_id=None)
        )
    task_ids = session.scalars(
        select(ChatGenerationTask.id).where(ChatGenerationTask.chat_id == chat.id)
    ).all()
    if task_ids:
        session.exec(
            delete(ChatGenerationEvent).where(ChatGenerationEvent.task_id.in_(task_ids))
        )
    session.exec(delete(ChatGenerationTask).where(ChatGenerationTask.chat_id == chat.id))
    session.exec(delete(ChatViewEvent).where(ChatViewEvent.chat_id == chat.id))
    session.exec(
        delete(ChatCoworkDocument).where(ChatCoworkDocument.chat_id == chat.id)
    )
    if message_ids:
        session.exec(
            update(ChatMessage)
            .where(ChatMessage.id.in_(message_ids))
            .values(parent_id=None)
        )
        session.exec(delete(ChatMessage).where(ChatMessage.id.in_(message_ids)))
    session.delete(chat)


@celery_app.task(name="chatui.cleanup_incognito_chats")
def cleanup_incognito_chats() -> None:
    """Permanently remove Incognito chats after 30 minutes of inactivity."""
    cutoff = datetime.utcnow() - timedelta(minutes=30)
    with Session(engine) as session:
        expired_chats = session.scalars(
            select(Chat).where(
                Chat.is_incognito.is_(True),
                Chat.last_activity_at < cutoff,
            )
        ).all()
        for chat in expired_chats:
            _delete_expired_chat(session, chat)
        session.commit()


# Queued rows can outlive their Celery broker message (Redis flush, worker
# downtime, send_task failure after DB commit). Active rows can stay forever if
# a worker is killed before it writes a terminal status.
STALE_QUEUED_AFTER = timedelta(days=1)
STALE_ACTIVE_AFTER = timedelta(days=1)
# No generation event / started_at newer than this → treat as orphaned by a
# worker kill (compose rebuild). Keeps multi-replica peers from racing.
INTERRUPTED_IDLE_AFTER = timedelta(seconds=60)
RESUME_ACTIVITY_LABEL = "Resuming after worker restart"


def _fail_stale_generation_task(
    session: Session, task: ChatGenerationTask, error: str
) -> None:
    now = datetime.utcnow()
    task.status = GenerationStatus.failed
    task.error = error
    task.completed_at = now
    session.add(task)
    assistant = session.get(ChatMessage, task.assistant_message_id)
    if not assistant:
        return
    if assistant.status in {"completed", "failed", "cancelled"}:
        return
    assistant.status = "failed"
    assistant.completed_at = now
    assistant.error_message = error
    if not (assistant.content or "").strip():
        assistant.content = error
    session.add(assistant)


@celery_app.task(name="chatui.cleanup_stale_generation_tasks")
def cleanup_stale_generation_tasks() -> dict[str, int]:
    """Mark orphaned generation tasks as failed so they stop blocking diagnostics/UI."""
    from app.services.tools.exec_session import purge_leaked_exec_containers

    purged_exec = 0
    try:
        purged_exec = purge_leaked_exec_containers()
    except Exception:
        logger.debug("Exec container purge during stale-gen cleanup failed", exc_info=True)

    now = datetime.utcnow()
    queued_cutoff = now - STALE_QUEUED_AFTER
    active_cutoff = now - STALE_ACTIVE_AFTER
    failed_queued = 0
    failed_active = 0
    with Session(engine) as session:
        stale_queued = session.scalars(
            select(ChatGenerationTask).where(
                ChatGenerationTask.status == GenerationStatus.queued,
                ChatGenerationTask.created_at < queued_cutoff,
            )
        ).all()
        for task in stale_queued:
            _fail_stale_generation_task(
                session,
                task,
                "Timed out waiting for a worker (task never started)",
            )
            failed_queued += 1

        # awaiting_approval waits on the user (up to ~5m) — do not mark stale.
        stale_active = session.scalars(
            select(ChatGenerationTask).where(
                ChatGenerationTask.status.in_(
                    [GenerationStatus.running, GenerationStatus.streaming]
                ),
                ChatGenerationTask.started_at.is_not(None),
                ChatGenerationTask.started_at < active_cutoff,
            )
        ).all()
        stale_active_no_start = session.scalars(
            select(ChatGenerationTask).where(
                ChatGenerationTask.status.in_(
                    [GenerationStatus.running, GenerationStatus.streaming]
                ),
                ChatGenerationTask.started_at.is_(None),
                ChatGenerationTask.created_at < active_cutoff,
            )
        ).all()
        for task in [*stale_active, *stale_active_no_start]:
            _fail_stale_generation_task(
                session,
                task,
                "Generation timed out (worker stopped without finishing)",
            )
            failed_active += 1

        if failed_queued or failed_active:
            session.commit()
            logger.info(
                "Cleaned stale generation tasks queued=%s active=%s",
                failed_queued,
                failed_active,
            )
    return {"queued": failed_queued, "active": failed_active, "exec_purged": purged_exec}


def _task_last_activity_at(session: Session, task: ChatGenerationTask) -> datetime:
    last_event_at = session.scalar(
        select(func.max(ChatGenerationEvent.created_at)).where(
            ChatGenerationEvent.task_id == task.id
        )
    )
    return last_event_at or task.started_at or task.created_at


def _enqueue_generation_task_id(task_id: UUID) -> None:
    celery_app.send_task(
        "chatui.generate_chat_response",
        args=[str(task_id)],
        task_id=str(task_id),
    )


def requeue_interrupted_generation_tasks(
    *,
    idle_after: timedelta = INTERRUPTED_IDLE_AFTER,
    now: datetime | None = None,
) -> dict[str, int]:
    """Reset orphaned running/streaming gens to queued and re-enqueue them.

    Called on worker boot after a SIGKILL (compose rebuild past grace). Skips
    ``awaiting_approval`` and anything with recent activity (still alive).
    """
    clock = now or datetime.utcnow()
    idle_cutoff = clock - idle_after
    requeued_ids: list[UUID] = []
    with Session(engine) as session:
        candidates = session.scalars(
            select(ChatGenerationTask).where(
                ChatGenerationTask.status.in_(
                    [GenerationStatus.running, GenerationStatus.streaming]
                )
            )
        ).all()
        for task in candidates:
            last_activity = _task_last_activity_at(session, task)
            if last_activity is None or last_activity >= idle_cutoff:
                continue

            claimed = session.exec(
                update(ChatGenerationTask)
                .where(
                    ChatGenerationTask.id == task.id,
                    ChatGenerationTask.status.in_(
                        [GenerationStatus.running, GenerationStatus.streaming]
                    ),
                )
                .values(
                    status=GenerationStatus.queued,
                    error=None,
                    completed_at=None,
                    started_at=None,
                )
            )
            if (claimed.rowcount or 0) == 0:
                continue

            assistant = session.get(ChatMessage, task.assistant_message_id)
            if assistant is not None and assistant.status not in {
                "completed",
                "failed",
                "cancelled",
                "done",
            }:
                assistant.error_message = None
                assistant.status = "generating"
                assistant.completed_at = None
                session.add(assistant)

            max_sequence = session.exec(
                select(func.max(ChatGenerationEvent.sequence)).where(
                    ChatGenerationEvent.task_id == task.id
                )
            ).one_or_none()
            sequence_ref = [_to_int_scalar(max_sequence, default=0)]
            _persist_generation_event(
                session,
                task.id,
                sequence_ref,
                "activity",
                {"label": RESUME_ACTIVITY_LABEL, "state": "start"},
            )
            requeued_ids.append(task.id)

        if requeued_ids:
            session.commit()
            logger.info(
                "Requeued interrupted generation tasks count=%s",
                len(requeued_ids),
            )

    for task_id in requeued_ids:
        try:
            _enqueue_generation_task_id(task_id)
        except Exception:
            logger.exception(
                "Failed to enqueue resumed generation task_id=%s", task_id
            )
    return {"requeued": len(requeued_ids)}


@celery_app.task(name="chatui.refresh_model_capabilities")
def refresh_model_capabilities() -> int:
    """Re-read image capabilities from open model catalogs for non-overridden models."""
    from app.services.model_capabilities import refresh_models_capabilities_from_catalog

    with Session(engine) as session:
        changed = refresh_models_capabilities_from_catalog(session)
    logger.info("Model capabilities refreshed from catalogs changed=%s", changed)
    return changed


@celery_app.task(name="chatui.cleanup_retained_data")
def cleanup_retained_data() -> None:
    """Permanently remove expired chat files and chat history for each organization."""
    now = datetime.utcnow()
    with Session(engine) as session:
        orgs = session.scalars(select(Org)).all()
        for org in orgs:
            if org.file_retention_days is not None:
                file_cutoff = now - timedelta(days=org.file_retention_days)
                expired_file_chats = session.scalars(
                    select(Chat.id).where(
                        Chat.org_id == org.id,
                        Chat.last_activity_at < file_cutoff,
                    )
                ).all()
                _delete_chat_files(session, expired_file_chats)

            if org.chat_retention_days is not None:
                chat_cutoff = now - timedelta(days=org.chat_retention_days)
                expired_chats = session.scalars(
                    select(Chat).where(
                        Chat.org_id == org.id,
                        Chat.last_activity_at < chat_cutoff,
                    )
                ).all()
                for chat in expired_chats:
                    _delete_expired_chat(session, chat)
            session.commit()
