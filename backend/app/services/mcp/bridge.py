from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlmodel import Session

from app.core.config import settings
from app.services.mcp.client import (
    call_mcp_tool,
    discover_server_capabilities,
    get_mcp_prompt,
    lift_mcp_image_attachments,
    read_mcp_resource,
)
from app.services.mcp.registry import resolve_effective_mcp_servers
from app.services.mcp.spill import maybe_spill_mcp_output, register_mcp_data_tools
from app.services.mcp.types import McpServerConfig
from app.services.tools.registry import ToolRegistry, ToolResult, ToolSpec

logger = logging.getLogger(__name__)

META_LIST_RESOURCES = "list_resources"
META_READ_RESOURCE = "read_resource"
META_LIST_PROMPTS = "list_prompts"
META_GET_PROMPT = "get_prompt"


@dataclass
class DiscoveredMcpTool:
    server: McpServerConfig
    remote_name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class McpServerSnapshot:
    server: McpServerConfig
    tools: list[DiscoveredMcpTool] = field(default_factory=list)
    resources: list[dict[str, Any]] = field(default_factory=list)
    resource_templates: list[dict[str, Any]] = field(default_factory=list)
    prompts: list[dict[str, Any]] = field(default_factory=list)
    has_resources: bool = False
    has_prompts: bool = False


_discovery_cache: dict[str, tuple[McpServerSnapshot, float]] = {}
_discovery_lock = threading.Lock()
_active_snapshots: ContextVar[list[McpServerSnapshot] | None] = ContextVar(
    "mcp_active_snapshots", default=None
)


def mcp_tool_name(server_id: str, remote_name: str) -> str:
    return f"{server_id}__{remote_name}"


def parse_mcp_tool_name(name: str) -> tuple[str, str] | None:
    if "__" not in name:
        return None
    server_id, remote = name.split("__", 1)
    if not server_id or not remote:
        return None
    return server_id, remote


def _filter_tools(
    server: McpServerConfig, tools: list[dict[str, Any]]
) -> list[DiscoveredMcpTool]:
    discovered: list[DiscoveredMcpTool] = []
    for tool in tools:
        remote_name = str(tool.get("name") or "").strip()
        if not remote_name:
            continue
        if server.tool_allowlist is not None and remote_name not in server.tool_allowlist:
            continue
        if server.tool_blocklist is not None and remote_name in server.tool_blocklist:
            continue
        schema = tool.get("input_schema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        description = str(tool.get("description") or "").strip()
        if server.description:
            description = (
                f"[{server.name}] {description}" if description else f"[{server.name}]"
            )
        discovered.append(
            DiscoveredMcpTool(
                server=server,
                remote_name=remote_name,
                description=description or f"MCP tool {remote_name} on {server.name}",
                input_schema=schema,
            )
        )
    return discovered


def _cache_key(org_id: UUID, user_id: UUID, slug: str, auth_fingerprint: str) -> str:
    return f"{org_id}:{user_id}:{slug}:{auth_fingerprint}"


def _snapshot_from_discovered(server: McpServerConfig, discovered: dict[str, Any]) -> McpServerSnapshot:
    tools = _filter_tools(server, discovered.get("tools") or [])
    resources = list(discovered.get("resources") or [])
    templates = list(discovered.get("resource_templates") or [])
    prompts = list(discovered.get("prompts") or [])
    caps = discovered.get("capabilities")
    resources_cap = getattr(caps, "resources", None) if caps is not None else None
    prompts_cap = getattr(caps, "prompts", None) if caps is not None else None
    has_resources = server.include.resources and (
        bool(resources or templates) or resources_cap is not None
    )
    has_prompts = server.include.prompts and (bool(prompts) or prompts_cap is not None)
    return McpServerSnapshot(
        server=server,
        tools=tools,
        resources=resources,
        resource_templates=templates,
        prompts=prompts,
        has_resources=has_resources,
        has_prompts=has_prompts,
    )


_REDIS_CACHE_PREFIX = "chatui:mcp:discovery:"
# Shared cache outlives the soft TTL so a stale snapshot can be served while a
# background refresh runs (stale-while-revalidate) instead of blocking a chat turn.
_REDIS_HARD_TTL_MULTIPLIER = 12
_refreshing: set[str] = set()
# Failed handshakes are remembered briefly so a dead server does not add its
# full connect timeout to every chat turn.
_FAILURE_TTL_SECONDS = 60.0
_discovery_failures: dict[str, float] = {}


def _discovered_to_cache(discovered: dict[str, Any]) -> dict[str, Any]:
    caps = discovered.get("capabilities")
    return {
        "tools": list(discovered.get("tools") or []),
        "resources": list(discovered.get("resources") or []),
        "resource_templates": list(discovered.get("resource_templates") or []),
        "prompts": list(discovered.get("prompts") or []),
        "resources_cap": getattr(caps, "resources", None) is not None if caps is not None else False,
        "prompts_cap": getattr(caps, "prompts", None) is not None if caps is not None else False,
        "stored_at": time.time(),
    }


def _discovered_from_cache(data: dict[str, Any]) -> dict[str, Any]:
    from types import SimpleNamespace

    return {
        "tools": data.get("tools") or [],
        "resources": data.get("resources") or [],
        "resource_templates": data.get("resource_templates") or [],
        "prompts": data.get("prompts") or [],
        "capabilities": SimpleNamespace(
            resources=True if data.get("resources_cap") else None,
            prompts=True if data.get("prompts_cap") else None,
        ),
    }


def _redis_get(key: str) -> dict[str, Any] | None:
    try:
        from app.services.generation_event_bus import get_sync_redis

        raw = get_sync_redis().get(_REDIS_CACHE_PREFIX + key)
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        logger.debug("MCP discovery redis read failed", exc_info=True)
        return None


def _redis_set(key: str, data: dict[str, Any], ttl: int) -> None:
    try:
        from app.services.generation_event_bus import get_sync_redis

        get_sync_redis().set(
            _REDIS_CACHE_PREFIX + key,
            json.dumps(data, ensure_ascii=False, default=str),
            ex=max(ttl * _REDIS_HARD_TTL_MULTIPLIER, ttl),
        )
    except Exception:
        logger.debug("MCP discovery redis write failed", exc_info=True)


async def _discover_live(
    key: str, server: McpServerConfig, ttl: int
) -> McpServerSnapshot | None:
    started = time.perf_counter()
    try:
        discovered = await discover_server_capabilities(server)
    except Exception as exc:
        logger.warning("MCP discovery failed for %s: %s", server.id, exc, exc_info=True)
        with _discovery_lock:
            _discovery_failures[key] = time.monotonic()
        return None
    snapshot = _snapshot_from_discovered(server, discovered)
    with _discovery_lock:
        _discovery_cache[key] = (snapshot, time.monotonic())
        _discovery_failures.pop(key, None)
    await asyncio.to_thread(_redis_set, key, _discovered_to_cache(discovered), ttl)
    logger.info(
        "MCP server ready id=%s tools=%s resources=%s prompts=%s discover_ms=%s",
        server.id,
        len(snapshot.tools),
        len(snapshot.resources) + len(snapshot.resource_templates),
        len(snapshot.prompts),
        int((time.perf_counter() - started) * 1000),
    )
    return snapshot


def _refresh_in_background(key: str, server: McpServerConfig, ttl: int) -> None:
    with _discovery_lock:
        if key in _refreshing:
            return
        _refreshing.add(key)

    def _run() -> None:
        try:
            asyncio.run(_discover_live(key, server, ttl))
        except Exception:
            logger.debug("MCP background refresh failed for %s", server.id, exc_info=True)
        finally:
            with _discovery_lock:
                _refreshing.discard(key)

    threading.Thread(target=_run, name=f"mcp-refresh-{server.id}", daemon=True).start()


async def _discover_snapshot(
    *,
    org_id: UUID,
    user_id: UUID,
    slug: str,
    auth_fingerprint: str,
    server: McpServerConfig,
    force: bool,
) -> McpServerSnapshot | None:
    key = _cache_key(org_id, user_id, slug, auth_fingerprint)
    ttl = max(1, int(settings.mcp_cache_ttl_seconds))
    if not force:
        with _discovery_lock:
            cached = _discovery_cache.get(key)
        if cached and (time.monotonic() - cached[1]) < ttl:
            return cached[0]
        # Shared across Celery children / API workers (in-process cache dies on recycle).
        shared = await asyncio.to_thread(_redis_get, key)
        if shared is not None:
            snapshot = _snapshot_from_discovered(server, _discovered_from_cache(shared))
            age = max(0.0, time.time() - float(shared.get("stored_at") or 0))
            with _discovery_lock:
                _discovery_cache[key] = (snapshot, time.monotonic() - min(age, ttl))
            if age >= ttl:
                _refresh_in_background(key, server, ttl)
            return snapshot
        if cached:
            # Stale in-process copy beats blocking the turn on a live handshake.
            _refresh_in_background(key, server, ttl)
            return cached[0]
        with _discovery_lock:
            failed_at = _discovery_failures.get(key)
        if failed_at is not None and (time.monotonic() - failed_at) < _FAILURE_TTL_SECONDS:
            return None
    return await _discover_live(key, server, ttl)


async def discover_mcp_snapshots(
    session: Session,
    *,
    org_id: UUID,
    user_id: UUID,
    force: bool = False,
) -> list[McpServerSnapshot]:
    resolved = resolve_effective_mcp_servers(session, org_id=org_id, user_id=user_id)
    return await discover_resolved_mcp_snapshots(
        resolved, org_id=org_id, user_id=user_id, force=force
    )


async def discover_resolved_mcp_snapshots(
    resolved: list[Any],
    *,
    org_id: UUID,
    user_id: UUID,
    force: bool = False,
) -> list[McpServerSnapshot]:
    """Discover all servers concurrently (was sequential: N handshakes back to back)."""
    results = await asyncio.gather(
        *(
            _discover_snapshot(
                org_id=org_id,
                user_id=user_id,
                slug=item.config.id,
                auth_fingerprint=item.auth_fingerprint,
                server=item.config,
                force=force,
            )
            for item in resolved
        ),
        return_exceptions=True,
    )
    snapshots: list[McpServerSnapshot] = []
    for item, result in zip(resolved, results):
        if isinstance(result, BaseException):
            logger.warning("MCP discovery failed for %s: %s", item.config.id, result)
            continue
        if result is not None:
            snapshots.append(result)
    return snapshots


def _run_coroutine_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coro).result()


def get_mcp_snapshots() -> list[McpServerSnapshot]:
    active = _active_snapshots.get()
    if active is not None:
        return list(active)
    return []


def set_active_mcp_snapshots(snapshots: list[McpServerSnapshot]) -> None:
    _active_snapshots.set(list(snapshots))


def mcp_cache_age_seconds() -> float | None:
    return None


def mcp_cache_is_stale() -> bool:
    return True


def mcp_guidance_for_tools(enabled_tool_names: list[str] | set[str] | None) -> str | None:
    names = set(enabled_tool_names or [])
    snapshots = get_mcp_snapshots()
    if not snapshots:
        return None
    active = [
        snap
        for snap in snapshots
        if any(name.startswith(f"{snap.server.id}__") for name in names)
    ]
    if not active:
        return None
    lines = [
        "Configured MCP data sources are available as tools named `{server_id}__{tool}`.",
        "Their tools may not be loaded yet: `tool_search` lists every available `{server_id}__{tool}` name. "
        "When a question touches a server's domain, load its tools with `tool_search` and use them before web_search.",
        "Prefer these over web_search when the question is about that source's domain.",
        "Servers may also expose list_resources/read_resource and list_prompts/get_prompt meta-tools.",
        "Large MCP responses are stored as JSON under /workspace/data/; the tool returns shape + sample + artifact_id.",
        "Use mcp_data_list / mcp_data_get to read only needed slices, or code_execution to load the file.",
        "",
        "Enabled MCP servers:",
    ]
    for snap in active:
        blurb = snap.server.description or snap.server.name
        lines.append(f"- {snap.server.id} ({snap.server.name}): {blurb}")
    return "\n".join(lines)


async def refresh_mcp_cache(*, force: bool = False) -> list[McpServerSnapshot]:
    return []


def ensure_mcp_cache_sync(*, force: bool = False) -> list[McpServerSnapshot]:
    return get_mcp_snapshots()


def register_mcp_tools(
    registry: ToolRegistry,
    *,
    session: Session,
    org_id: UUID,
    user_id: UUID,
    chat_id: UUID | str | None = None,
) -> None:
    snapshots = _run_coroutine_sync(
        discover_mcp_snapshots(session, org_id=org_id, user_id=user_id)
    )
    set_active_mcp_snapshots(snapshots)
    chat_key = str(chat_id) if chat_id else None
    total_tools = sum(len(snap.tools) for snap in snapshots)
    deferred = bool(
        settings.tool_search_enabled
        and total_tools >= max(1, int(settings.tool_search_min_tools))
    )
    _register_snapshots(registry, snapshots, chat_id=chat_key, deferred=deferred)
    if chat_key and snapshots:
        register_mcp_data_tools(registry, chat_id=chat_key)


def _register_snapshots(
    registry: ToolRegistry,
    snapshots: list[McpServerSnapshot],
    *,
    chat_id: str | None = None,
    deferred: bool = False,
) -> None:
    for snap in snapshots:
        server = snap.server
        for tool in snap.tools:
            tool_name = mcp_tool_name(server.id, tool.remote_name)
            remote_name = tool.remote_name

            async def _handler(
                args: dict,
                *,
                _server: McpServerConfig = server,
                _remote: str = remote_name,
                _chat_id: str | None = chat_id,
            ) -> ToolResult:
                try:
                    output = await call_mcp_tool(_server, _remote, args or {})
                    if output.get("is_error") or output.get("error"):
                        error = output.get("error") or "MCP tool returned an error"
                        return ToolResult(
                            name=mcp_tool_name(_server.id, _remote),
                            output={**output, "error": str(error)},
                        )
                    output, image_attachments = lift_mcp_image_attachments(output)
                    spilled = maybe_spill_mcp_output(
                        output,
                        chat_id=_chat_id,
                        server_id=_server.id,
                        tool_name=_remote,
                    )
                    if (
                        image_attachments
                        and isinstance(spilled, dict)
                        and not spilled.get("vision_attached")
                    ):
                        spilled = {**spilled, "vision_attached": True}
                    return ToolResult(
                        name=mcp_tool_name(_server.id, _remote),
                        output=spilled,
                        attachments=image_attachments,
                    )
                except Exception as exc:
                    logger.warning(
                        "MCP tool call failed server=%s tool=%s: %s",
                        _server.id,
                        _remote,
                        exc,
                        exc_info=True,
                    )
                    return ToolResult(
                        name=mcp_tool_name(_server.id, _remote),
                        output={
                            "error": str(exc),
                            "server_id": _server.id,
                            "tool": _remote,
                        },
                    )

            registry.register(
                ToolSpec(
                    name=tool_name,
                    description=tool.description,
                    parameters=tool.input_schema,
                ),
                _handler, deferred=deferred)

        if snap.has_resources:
            list_name = mcp_tool_name(server.id, META_LIST_RESOURCES)
            read_name = mcp_tool_name(server.id, META_READ_RESOURCE)

            async def _list_resources_handler(
                args: dict, *, _snap: McpServerSnapshot = snap
            ) -> ToolResult:
                return ToolResult(
                    name=mcp_tool_name(_snap.server.id, META_LIST_RESOURCES),
                    output={
                        "resources": _snap.resources,
                        "resource_templates": _snap.resource_templates,
                    },
                )

            async def _read_resource_handler(
                args: dict,
                *,
                _server: McpServerConfig = server,
                _chat_id: str | None = chat_id,
            ) -> ToolResult:
                uri = str((args or {}).get("uri") or "").strip()
                if not uri:
                    return ToolResult(
                        name=mcp_tool_name(_server.id, META_READ_RESOURCE),
                        output={"error": "uri is required"},
                    )
                try:
                    output = await read_mcp_resource(_server, uri)
                    return ToolResult(
                        name=mcp_tool_name(_server.id, META_READ_RESOURCE),
                        output=maybe_spill_mcp_output(
                            output,
                            chat_id=_chat_id,
                            server_id=_server.id,
                            tool_name=META_READ_RESOURCE,
                        ),
                    )
                except Exception as exc:
                    logger.warning(
                        "MCP read_resource failed server=%s: %s",
                        _server.id,
                        exc,
                        exc_info=True,
                    )
                    return ToolResult(
                        name=mcp_tool_name(_server.id, META_READ_RESOURCE),
                        output={"error": str(exc)},
                    )

            registry.register(
                ToolSpec(
                    name=list_name,
                    description=(
                        f"List MCP resources and URI templates from {server.name} "
                        f"({server.id})."
                    ),
                    parameters={"type": "object", "properties": {}},
                ),
                _list_resources_handler, deferred=deferred)
            registry.register(
                ToolSpec(
                    name=read_name,
                    description=(
                        f"Read an MCP resource by URI from {server.name} ({server.id})."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "uri": {
                                "type": "string",
                                "description": "Resource URI (or filled URI template)",
                            }
                        },
                        "required": ["uri"],
                    },
                ),
                _read_resource_handler, deferred=deferred)

        if snap.has_prompts:
            list_name = mcp_tool_name(server.id, META_LIST_PROMPTS)
            get_name = mcp_tool_name(server.id, META_GET_PROMPT)

            async def _list_prompts_handler(
                args: dict, *, _snap: McpServerSnapshot = snap
            ) -> ToolResult:
                return ToolResult(
                    name=mcp_tool_name(_snap.server.id, META_LIST_PROMPTS),
                    output={"prompts": _snap.prompts},
                )

            async def _get_prompt_handler(
                args: dict,
                *,
                _server: McpServerConfig = server,
                _chat_id: str | None = chat_id,
            ) -> ToolResult:
                prompt_name = str((args or {}).get("name") or "").strip()
                if not prompt_name:
                    return ToolResult(
                        name=mcp_tool_name(_server.id, META_GET_PROMPT),
                        output={"error": "name is required"},
                    )
                raw_args = (args or {}).get("arguments")
                prompt_args: dict[str, str] | None = None
                if isinstance(raw_args, dict):
                    prompt_args = {str(key): str(value) for key, value in raw_args.items()}
                try:
                    output = await get_mcp_prompt(_server, prompt_name, prompt_args)
                    return ToolResult(
                        name=mcp_tool_name(_server.id, META_GET_PROMPT),
                        output=maybe_spill_mcp_output(
                            output,
                            chat_id=_chat_id,
                            server_id=_server.id,
                            tool_name=META_GET_PROMPT,
                        ),
                    )
                except Exception as exc:
                    logger.warning(
                        "MCP get_prompt failed server=%s: %s",
                        _server.id,
                        exc,
                        exc_info=True,
                    )
                    return ToolResult(
                        name=mcp_tool_name(_server.id, META_GET_PROMPT),
                        output={"error": str(exc)},
                    )

            registry.register(
                ToolSpec(
                    name=list_name,
                    description=(
                        f"List MCP prompt templates from {server.name} ({server.id})."
                    ),
                    parameters={"type": "object", "properties": {}},
                ),
                _list_prompts_handler, deferred=deferred)
            registry.register(
                ToolSpec(
                    name=get_name,
                    description=(
                        f"Fetch an MCP prompt template from {server.name} ({server.id})."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "Prompt name from list_prompts",
                            },
                            "arguments": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Prompt arguments as string values",
                            },
                        },
                        "required": ["name"],
                    },
                ),
                _get_prompt_handler, deferred=deferred)


def mcp_action_summary(name: str, arguments: dict[str, Any] | None = None) -> str | None:
    parsed = parse_mcp_tool_name(name)
    if not parsed:
        return None
    server_id, remote = parsed
    args = arguments if isinstance(arguments, dict) else {}
    if remote == META_LIST_RESOURCES:
        return f"Listing {server_id} resources"
    if remote == META_READ_RESOURCE:
        uri = str(args.get("uri") or "").strip()
        return f"Reading {server_id} resource" + (f": {uri[:80]}" if uri else "")
    if remote == META_LIST_PROMPTS:
        return f"Listing {server_id} prompts"
    if remote == META_GET_PROMPT:
        prompt_name = str(args.get("name") or "").strip()
        return f"Loading {server_id} prompt" + (f": {prompt_name}" if prompt_name else "")
    # Prefer a short verb-ish line for write tools (approval cards).
    label = remote.replace("_", " ")
    hint_parts: list[str] = []
    for key in (
        "to",
        "subject",
        "title",
        "summary",
        "name",
        "sheet_title",
        "a1_range",
        "display_name",
        "query",
    ):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            hint_parts.append(value.strip()[:60])
            break
    if hint_parts:
        return f"{label}: {hint_parts[0]}"
    return label


_URL_KEYS = frozenset(
    {"url", "uri", "link", "href", "homepage", "source_url", "web_url", "dataset_url"}
)
_TITLE_KEYS = frozenset({"title", "name", "label", "dataset_title"})


def _host_for_url(url: str) -> str:
    if url.startswith("mcp://"):
        return url.removeprefix("mcp://") or "mcp"
    try:
        from urllib.parse import urlparse

        return urlparse(url).hostname or url
    except Exception:
        return url


def _normalize_url_key(url: str) -> str:
    return url.strip().rstrip("/")


def _is_usable_citation_url(url: str, *, exclude: set[str] | None = None) -> bool:
    """True when a URL is safe to show as a user-facing source citation."""
    text = (url or "").strip()
    if not text.startswith(("http://", "https://")):
        return False
    if exclude and _normalize_url_key(text) in exclude:
        return False
    from app.core.url_safety import is_blocked_http_url

    # Literal SSRF checks only — citations must not expose private MCP endpoints.
    return not is_blocked_http_url(text, resolve_dns=False)


def _walk_http_urls(value: Any, *, depth: int = 0) -> list[tuple[str, str | None]]:
    if depth > 8 or value is None:
        return []
    found: list[tuple[str, str | None]] = []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("http://", "https://")) and len(text) < 2000:
            found.append((text, None))
        return found
    if isinstance(value, list):
        for item in value:
            found.extend(_walk_http_urls(item, depth=depth + 1))
        return found
    if isinstance(value, dict):
        title: str | None = None
        for key in _TITLE_KEYS:
            raw = value.get(key)
            if isinstance(raw, str) and raw.strip():
                title = raw.strip()
                break
        for key, item in value.items():
            key_l = str(key).lower()
            if key_l in _URL_KEYS and isinstance(item, str):
                text = item.strip()
                if text.startswith(("http://", "https://")):
                    found.append((text, title))
                    continue
            found.extend(_walk_http_urls(item, depth=depth + 1))
        return found
    return found


def mcp_source_items_from_tool_result(
    tool_name: str, output: object
) -> list[dict[str, Any]]:
    """Build citation sources from an MCP tool result.

    Never cite the MCP server endpoint itself (integration MCP URLs are
    internal). Only surface usable http(s) URLs found in the tool payload.
    """
    parsed = parse_mcp_tool_name(tool_name)
    if not parsed:
        return []
    if isinstance(output, dict):
        if output.get("is_error") is True:
            return []
        if output.get("error") and not (
            output.get("content")
            or output.get("structured_content")
            or output.get("data")
            or output.get("contents")
        ):
            return []

    server_id, _remote = parsed
    server: McpServerConfig | None = None
    for snap in get_mcp_snapshots():
        if snap.server.id == server_id:
            server = snap.server
            break

    exclude: set[str] = set()
    if server is not None and (server.url or "").strip():
        exclude.add(_normalize_url_key(server.url or ""))

    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for url, title in _walk_http_urls(output):
        key = _normalize_url_key(url)
        if key in seen_urls:
            continue
        if not _is_usable_citation_url(url, exclude=exclude):
            continue
        seen_urls.add(key)
        items.append(
            {
                "url": url,
                "title": title,
                "host": _host_for_url(url),
            }
        )
    return items
