from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx2
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from pydantic import AnyUrl

from app.core.config import settings
from app.core.exceptions import format_exception_detail
from app.services.mcp.types import McpServerConfig

logger = logging.getLogger(__name__)


def _timeout_seconds(seconds: int | float | None = None) -> float:
    value = settings.mcp_call_timeout_seconds if seconds is None else seconds
    return float(max(1, int(value)))


def _contains_timeout(exc: BaseException) -> bool:
    """True when exc is (or wraps) a timeout — including ExceptionGroup cleanup paths."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_contains_timeout(item) for item in exc.exceptions)
    cause = exc.__cause__
    if cause is not None and cause is not exc and _contains_timeout(cause):
        return True
    ctx = exc.__context__
    if (
        ctx is not None
        and ctx is not exc
        and not getattr(exc, "__suppress_context__", False)
        and _contains_timeout(ctx)
    ):
        return True
    return False


@asynccontextmanager
async def open_mcp_session(
    server: McpServerConfig,
    *,
    timeout_seconds: int | float | None = None,
) -> AsyncIterator[ClientSession]:
    """Open a short-lived MCP client session for the configured transport."""
    timeout_s = _timeout_seconds(timeout_seconds)
    if server.transport == "http":
        assert server.url
        http_timeout = httpx2.Timeout(timeout_s, read=timeout_s)
        # Always HTTP — do not ASGI-call the embed from another event loop
        # (Celery / ThreadPoolExecutor asyncio.run). That fights FastAPI's
        # StreamableHTTPSessionManager lifespan (cancel-scope errors).
        async with create_mcp_http_client(
            headers=server.headers or None,
            timeout=http_timeout,
        ) as http_client:
            async with streamable_http_client(
                server.url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(
                    read, write, read_timeout_seconds=timeout_s
                ) as session:
                    await session.initialize()
                    yield session
        return

    if server.transport == "sse":
        assert server.url
        async with sse_client(
            server.url,
            headers=server.headers or None,
            timeout=timeout_s,
            sse_read_timeout=timeout_s,
        ) as (read, write):
            async with ClientSession(
                read, write, read_timeout_seconds=timeout_s
            ) as session:
                await session.initialize()
                yield session
        return

    if server.transport == "stdio":
        assert server.command
        params = StdioServerParameters(
            command=server.command,
            args=list(server.args),
            env=server.env or None,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(
                read, write, read_timeout_seconds=timeout_s
            ) as session:
                await session.initialize()
                yield session
        return

    raise ValueError(f"Unsupported MCP transport: {server.transport}")


def _tool_to_dict(tool: Any) -> dict[str, Any]:
    schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None) or {
        "type": "object",
        "properties": {},
    }
    if hasattr(schema, "model_dump"):
        schema = schema.model_dump(mode="json")
    elif hasattr(schema, "dict"):
        schema = schema.dict()
    return {
        "name": str(getattr(tool, "name", "") or ""),
        "description": str(getattr(tool, "description", "") or ""),
        "input_schema": schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
    }


def _resource_to_dict(resource: Any) -> dict[str, Any]:
    return {
        "uri": str(getattr(resource, "uri", "") or ""),
        "name": str(getattr(resource, "name", "") or ""),
        "description": str(getattr(resource, "description", "") or ""),
        "mime_type": getattr(resource, "mimeType", None) or getattr(resource, "mime_type", None),
    }


def _template_to_dict(template: Any) -> dict[str, Any]:
    return {
        "uri_template": str(
            getattr(template, "uriTemplate", None)
            or getattr(template, "uri_template", "")
            or ""
        ),
        "name": str(getattr(template, "name", "") or ""),
        "description": str(getattr(template, "description", "") or ""),
        "mime_type": getattr(template, "mimeType", None) or getattr(template, "mime_type", None),
    }


def _prompt_to_dict(prompt: Any) -> dict[str, Any]:
    arguments = []
    for arg in getattr(prompt, "arguments", None) or []:
        arguments.append(
            {
                "name": str(getattr(arg, "name", "") or ""),
                "description": str(getattr(arg, "description", "") or ""),
                "required": bool(getattr(arg, "required", False)),
            }
        )
    return {
        "name": str(getattr(prompt, "name", "") or ""),
        "description": str(getattr(prompt, "description", "") or ""),
        "arguments": arguments,
    }


def _log_optional_mcp_capability(server_id: str, capability: str, exc: BaseException) -> None:
    """Resources/prompts are optional; Graph MCP often omits them entirely."""
    msg = str(exc)
    if "Method not found" in msg or "has no attribute" in msg:
        logger.debug("MCP %s unavailable for %s: %s", capability, server_id, exc)
        return
    logger.warning("MCP %s failed for %s: %s", capability, server_id, exc)


async def discover_server_capabilities(server: McpServerConfig) -> dict[str, Any]:
    """List tools/resources/prompts for one server."""
    tools: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []
    templates: list[dict[str, Any]] = []
    prompts: list[dict[str, Any]] = []

    async with open_mcp_session(
        server, timeout_seconds=settings.mcp_connect_timeout_seconds
    ) as session:
        caps = getattr(session, "server_capabilities", None)
        if caps is None:
            getter = getattr(session, "get_server_capabilities", None)
            caps = getter() if callable(getter) else None
        if server.include.tools:
            try:
                listed = await session.list_tools()
                tools = [_tool_to_dict(tool) for tool in (listed.tools or [])]
            except Exception as exc:
                logger.warning("MCP list_tools failed for %s: %s", server.id, exc)

        if server.include.resources:
            try:
                listed = await session.list_resources()
                resources = [_resource_to_dict(item) for item in (listed.resources or [])]
            except Exception as exc:
                _log_optional_mcp_capability(server.id, "list_resources", exc)
            try:
                listed_templates = await session.list_resource_templates()
                raw_templates = (
                    getattr(listed_templates, "resourceTemplates", None)
                    or getattr(listed_templates, "resource_templates", None)
                    or []
                )
                templates = [_template_to_dict(item) for item in raw_templates]
            except Exception as exc:
                _log_optional_mcp_capability(
                    server.id, "list_resource_templates", exc
                )

        if server.include.prompts:
            try:
                listed = await session.list_prompts()
                prompts = [_prompt_to_dict(item) for item in (listed.prompts or [])]
            except Exception as exc:
                _log_optional_mcp_capability(server.id, "list_prompts", exc)

    return {
        "server": server,
        "capabilities": caps,
        "tools": tools,
        "resources": resources,
        "resource_templates": templates,
        "prompts": prompts,
    }


def content_blocks_to_json(content: Any) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if content is None:
        return blocks
    items = content if isinstance(content, list) else [content]
    for item in items:
        if isinstance(item, dict):
            blocks.append(item)
            continue
        type_name = getattr(item, "type", None) or item.__class__.__name__
        if hasattr(item, "model_dump"):
            blocks.append(item.model_dump(mode="json"))
            continue
        text = getattr(item, "text", None)
        if text is not None:
            blocks.append({"type": "text", "text": str(text)})
            continue
        data = getattr(item, "data", None)
        mime = getattr(item, "mimeType", None) or getattr(item, "mime_type", None)
        if data is not None:
            blocks.append({"type": str(type_name), "mime_type": mime, "data": data})
            continue
        blocks.append({"type": str(type_name), "value": str(item)})
    return blocks


def _maybe_parse_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "[{":
        return value
    try:
        return json.loads(text)
    except Exception:
        return value


def compact_mcp_tool_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Collapse duplicate content/structured_content into one parsed body.

    Many MCP servers put the same JSON in both a text content block and
    structuredContent (often as a string under ``result``). Passing both to the
    model doubles token use with no extra information.
    """
    is_error = bool(payload.get("is_error"))
    content = payload.get("content")
    structured = payload.get("structured_content")

    structured = _maybe_parse_json(structured)
    if isinstance(structured, dict) and "result" in structured and len(structured) <= 2:
        structured = _maybe_parse_json(structured.get("result"))

    content_body: Any = None
    non_text_blocks: list[dict[str, Any]] = []
    if isinstance(content, list) and content:
        texts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            else:
                non_text_blocks.append(block)
        if len(texts) == 1:
            content_body = _maybe_parse_json(texts[0])
        elif texts:
            content_body = [_maybe_parse_json(item) for item in texts]

    # Prefer structured when present; otherwise parsed text; keep raw content only
    # when we could not unwrap a body (or when there are non-text blocks).
    if structured is not None:
        body = structured
    elif content_body is not None:
        body = content_body
    else:
        body = None

    out: dict[str, Any] = {"is_error": is_error}
    error = payload.get("error")
    if error is not None:
        out["error"] = error
    elif is_error:
        out["error"] = "MCP tool returned an error"
    if body is not None:
        out["data"] = body
    if non_text_blocks:
        out["content"] = non_text_blocks
    elif body is None and content is not None:
        out["content"] = content
    return out


def lift_mcp_image_attachments(
    output: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    """Move MCP image blocks onto tool attachments so the model can see them.

    Base64 left inside the tool JSON is text, not an image. Vision input is a
    separate image part built from attachments.
    """
    content = output.get("content")
    if not isinstance(content, list):
        return output, None
    default_name = "image"
    data = output.get("data")
    if isinstance(data, dict):
        file_obj = data.get("file")
        if isinstance(file_obj, dict):
            name = str(file_obj.get("name") or "").strip()
            if name:
                default_name = name
    attachments: list[dict[str, Any]] = []
    kept: list[Any] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "image":
            kept.append(block)
            continue
        encoded = block.get("data")
        if not isinstance(encoded, str) or not encoded:
            kept.append(block)
            continue
        mime = str(block.get("mime_type") or block.get("mimeType") or "image/png")
        mime = mime.split(";", 1)[0].strip() or "image/png"
        if not mime.startswith("image/"):
            kept.append(block)
            continue
        file_name = str(block.get("file_name") or "").strip() or default_name
        if attachments and file_name == default_name:
            file_name = f"{default_name}-{len(attachments) + 1}"
        attachments.append(
            {
                "file_name": file_name,
                "content_type": mime,
                "data_base64": encoded,
            }
        )
    if not attachments:
        return output, None
    lifted = dict(output)
    if kept:
        lifted["content"] = kept
    else:
        lifted.pop("content", None)
    lifted["vision_attached"] = True
    if isinstance(data, dict):
        data_copy = dict(data)
        data_copy["vision_attached"] = True
        data_copy.setdefault("message", "Image attached for vision.")
        lifted["data"] = data_copy
    return lifted, attachments


def truncate_json_text(value: Any, *, max_chars: int) -> Any:
    """Soft per-string cap only — does not drop structured fields."""
    if max_chars <= 0:
        return value
    if isinstance(value, str):
        if len(value) <= max_chars:
            return value
        return value[: max_chars - 14] + "...[truncated]"
    if isinstance(value, list):
        return [truncate_json_text(item, max_chars=max_chars) for item in value]
    if isinstance(value, dict):
        return {
            key: truncate_json_text(item, max_chars=max_chars)
            for key, item in value.items()
        }
    return value


def _mcp_error_text(content: list[dict[str, Any]] | None, fallback: str) -> str:
    if not content:
        return fallback
    texts: list[str] = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            text = block["text"].strip()
            if text:
                texts.append(text)
    if not texts:
        return fallback
    joined = " | ".join(texts)
    return joined if len(joined) <= 500 else joined[:497] + "..."


async def call_mcp_tool(
    server: McpServerConfig, tool_name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    timeout_seconds = max(1, int(settings.mcp_call_timeout_seconds))
    try:
        async with open_mcp_session(server) as session:
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments=arguments or {}),
                timeout=timeout_seconds,
            )
    except Exception as exc:
        if _contains_timeout(exc):
            raise TimeoutError(
                f"MCP tool timed out after {timeout_seconds}s "
                f"(server={server.id} tool={tool_name})"
            ) from exc
        raise RuntimeError(
            f"MCP tool call failed (server={server.id} tool={tool_name}): "
            f"{format_exception_detail(exc)}"
        ) from exc

    structured = getattr(result, "structuredContent", None) or getattr(
        result, "structured_content", None
    )
    is_error = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))
    content = content_blocks_to_json(getattr(result, "content", None))
    payload: dict[str, Any] = {
        "content": content,
        "is_error": is_error,
    }
    if is_error:
        payload["error"] = _mcp_error_text(
            content, f"MCP tool {server.id}__{tool_name} returned an error"
        )
    if structured is not None:
        if hasattr(structured, "model_dump"):
            structured = structured.model_dump(mode="json")
        payload["structured_content"] = structured
    # Deduplicate only — do not slim or hard-truncate the entity payload.
    return compact_mcp_tool_payload(payload)


async def read_mcp_resource(server: McpServerConfig, uri: str) -> dict[str, Any]:
    timeout_seconds = max(1, int(settings.mcp_call_timeout_seconds))
    try:
        async with open_mcp_session(server) as session:
            result = await asyncio.wait_for(
                session.read_resource(AnyUrl(uri)),
                timeout=timeout_seconds,
            )
    except Exception as exc:
        if _contains_timeout(exc):
            raise TimeoutError(
                f"MCP resource read timed out after {timeout_seconds}s "
                f"(server={server.id} uri={uri})"
            ) from exc
        raise RuntimeError(
            f"MCP resource read failed (server={server.id} uri={uri}): "
            f"{format_exception_detail(exc)}"
        ) from exc
    contents = []
    for item in getattr(result, "contents", None) or []:
        if hasattr(item, "model_dump"):
            contents.append(item.model_dump(mode="json"))
        else:
            contents.append(
                {
                    "uri": str(getattr(item, "uri", "") or uri),
                    "mime_type": getattr(item, "mimeType", None)
                    or getattr(item, "mime_type", None),
                    "text": getattr(item, "text", None),
                    "blob": getattr(item, "blob", None),
                }
            )
    return truncate_json_text(
        {"uri": uri, "contents": contents},
        max_chars=settings.mcp_max_result_chars,
    )


async def get_mcp_prompt(
    server: McpServerConfig,
    name: str,
    arguments: dict[str, str] | None = None,
) -> dict[str, Any]:
    timeout_seconds = max(1, int(settings.mcp_call_timeout_seconds))
    try:
        async with open_mcp_session(server) as session:
            result = await asyncio.wait_for(
                session.get_prompt(name, arguments=arguments or {}),
                timeout=timeout_seconds,
            )
    except Exception as exc:
        if _contains_timeout(exc):
            raise TimeoutError(
                f"MCP prompt fetch timed out after {timeout_seconds}s "
                f"(server={server.id} name={name})"
            ) from exc
        raise RuntimeError(
            f"MCP prompt fetch failed (server={server.id} name={name}): "
            f"{format_exception_detail(exc)}"
        ) from exc
    messages = []
    for message in getattr(result, "messages", None) or []:
        if hasattr(message, "model_dump"):
            messages.append(message.model_dump(mode="json"))
        else:
            messages.append(
                {
                    "role": getattr(message, "role", None),
                    "content": content_blocks_to_json(getattr(message, "content", None)),
                }
            )
    return truncate_json_text(
        {
            "name": name,
            "description": getattr(result, "description", None),
            "messages": messages,
        },
        max_chars=settings.mcp_max_result_chars,
    )


def _message_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        text = content.get("text")
        return text.strip() if isinstance(text, str) else ""
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            text = block["text"].strip()
            if text:
                parts.append(text)
        elif isinstance(block, str) and block.strip():
            parts.append(block.strip())
    return "\n".join(parts).strip()


def flatten_mcp_prompt_messages(messages: list[dict[str, Any]] | None) -> str:
    """Turn MCP get_prompt messages into composer-insertable text."""
    if not messages:
        return ""
    sections: list[tuple[str | None, str]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        text = _message_text_content(message.get("content"))
        if not text:
            continue
        role = message.get("role")
        role_str = str(role).strip().lower() if role else None
        sections.append((role_str, text))
    if not sections:
        return ""
    if len(sections) == 1:
        role, text = sections[0]
        if role in {None, "", "user"}:
            return text
        return f"{role.capitalize()}:\n{text}"
    parts: list[str] = []
    for role, text in sections:
        label = (role or "user").capitalize()
        parts.append(f"{label}:\n{text}")
    return "\n\n".join(parts)
