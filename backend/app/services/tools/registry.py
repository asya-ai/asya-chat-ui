import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolResult:
    name: str
    output: dict[str, Any]
    attachments: list[dict[str, Any]] | None = None


ToolHandler = Callable[[dict[str, Any]], Awaitable[ToolResult]]

logger = logging.getLogger(__name__)


TOOL_SEARCH_NAME = "tool_search"
TOOL_SEARCH_MAX_RESULTS = 8


def _tokens(text: str) -> set[str]:
    return {tok for tok in re.split(r"[^0-9a-z]+", (text or "").lower()) if len(tok) > 1}


class ToolRegistry:
    """Tool registry with optional deferred tools.

    Deferred tools are executable but not sent to the model until activated via
    ``tool_search`` (or because the chat history already used them). This keeps
    the per-step prompt small when many MCP tools are configured.
    """

    def __init__(self) -> None:
        self._tools: dict[str, tuple[ToolSpec, ToolHandler]] = {}
        self._deferred: set[str] = set()
        # Insertion-ordered so activated tools append in a stable order (prompt cache).
        self._activated: dict[str, None] = {}
        self._search_registered = False

    def register(
        self, spec: ToolSpec, handler: ToolHandler, *, deferred: bool = False
    ) -> None:
        self._tools[spec.name] = (spec, handler)
        if deferred:
            self._deferred.add(spec.name)
            self._ensure_search_tool()
        else:
            self._deferred.discard(spec.name)

    def list_specs(self) -> list[ToolSpec]:
        """Specs to send to the model: eager tools, then activated deferred tools."""
        eager = [
            spec
            for name, (spec, _handler) in self._tools.items()
            if name not in self._deferred
        ]
        activated = [
            self._tools[name][0]
            for name in self._activated
            if name in self._tools and name in self._deferred
        ]
        specs = eager + activated
        if self._search_registered:
            specs = [
                self._search_spec_with_catalog() if spec.name == TOOL_SEARCH_NAME else spec
                for spec in specs
            ]
        return specs

    def _search_spec_with_catalog(self) -> ToolSpec:
        """tool_search description listing every deferred tool by name.

        Names only (no schemas) keep the prompt small while letting the model
        see which connected sources exist, so it reaches for them instead of
        defaulting to web search.
        """
        base = self._tools[TOOL_SEARCH_NAME][0]
        by_server: dict[str, list[str]] = {}
        for name in sorted(self._deferred):
            server, _, remote = name.partition("__")
            if not remote:
                server, remote = "other", name
            by_server.setdefault(server, []).append(remote)
        lines = [
            base.description,
            "",
            "Tools available to load (server: tools). Load with names=[\"server__tool\", ...]:",
        ]
        for server, remotes in by_server.items():
            lines.append(f"- {server}: {', '.join(remotes)}")
        return ToolSpec(name=base.name, description="\n".join(lines), parameters=base.parameters)

    def all_specs(self) -> list[ToolSpec]:
        return [tool[0] for tool in self._tools.values()]

    def has_deferred(self) -> bool:
        return any(name not in self._activated for name in self._deferred)

    def activate(self, names: Iterable[str]) -> list[str]:
        added: list[str] = []
        for name in names:
            if name in self._deferred and name not in self._activated:
                self._activated[name] = None
                added.append(name)
        return added

    def search_deferred(self, query: str, limit: int = TOOL_SEARCH_MAX_RESULTS) -> list[ToolSpec]:
        query_tokens = _tokens(query)
        raw_query = (query or "").strip().lower()
        scored: list[tuple[float, ToolSpec]] = []
        for name in self._deferred:
            spec = self._tools[name][0]
            if raw_query and raw_query == name.lower():
                scored.append((1000.0, spec))
                continue
            name_tokens = _tokens(name)
            desc_tokens = _tokens(spec.description)
            score = 3.0 * len(query_tokens & name_tokens) + len(query_tokens & desc_tokens)
            if raw_query and raw_query in name.lower():
                score += 5.0
            if score > 0:
                scored.append((score, spec))
        scored.sort(key=lambda item: (-item[0], item[1].name))
        return [spec for _score, spec in scored[: max(1, limit)]]

    def _ensure_search_tool(self) -> None:
        if self._search_registered:
            return
        self._search_registered = True

        async def _search_handler(args: dict[str, Any]) -> ToolResult:
            query = str(args.get("query") or "").strip()
            names = args.get("names")
            matches: list[ToolSpec] = []
            if isinstance(names, list):
                matches.extend(
                    self._tools[str(n)][0]
                    for n in names
                    if str(n) in self._deferred
                )
            if query:
                for spec in self.search_deferred(query):
                    if spec not in matches:
                        matches.append(spec)
            loaded = self.activate(spec.name for spec in matches)
            return ToolResult(
                name=TOOL_SEARCH_NAME,
                output={
                    "loaded": [
                        {"name": spec.name, "description": spec.description[:300]}
                        for spec in matches
                    ],
                    "newly_loaded": loaded,
                    "note": (
                        "Loaded tools are now callable from the next step."
                        if matches
                        else "No matching tools. Try other keywords (service or action names)."
                    ),
                },
            )

        self._tools[TOOL_SEARCH_NAME] = (
            ToolSpec(
                name=TOOL_SEARCH_NAME,
                description=(
                    "Load tools from connected data sources (MCP servers). They are not "
                    "callable until loaded. When the user's question falls in a listed "
                    "source's domain, load and use that source's tools BEFORE web_search: "
                    "they hold authoritative data. Pass exact names, or keywords as query."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Keywords, e.g. 'gmail send email' or 'calendar events'.",
                        },
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Exact tool names to load, if known.",
                        },
                    },
                },
            ),
            _search_handler,
        )

    async def execute(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        if name not in self._tools:
            return ToolResult(
                name=name,
                output={"error": f"Tool not found: {name}"},
            )
        spec, handler = self._tools[name]
        if name in self._deferred:
            # Model called a deferred tool by name (e.g. from MCP guidance) — expose it.
            self.activate([name])
        logger.info(
            "Tool start name=%s args_keys=%s", name, list(arguments.keys())
        )
        try:
            result = await handler(arguments)
        except Exception as exc:
            logger.warning("Tool handler failed name=%s: %s", name, exc, exc_info=True)
            return ToolResult(
                name=name,
                output={"error": f"{type(exc).__name__}: {exc}"},
            )
        if not isinstance(result, ToolResult):
            logger.warning(
                "Tool handler returned non-ToolResult name=%s type=%s",
                name,
                type(result).__name__,
            )
            return ToolResult(
                name=name,
                output={
                    "error": (
                        f"Tool handler returned {type(result).__name__} "
                        "instead of ToolResult"
                    ),
                    "raw": str(result)[:500],
                },
            )
        if not isinstance(result.output, dict):
            result = ToolResult(
                name=result.name or name,
                output={"error": "Tool returned non-object output", "raw": result.output},
                attachments=result.attachments,
            )
        output_keys = list(result.output.keys())
        logger.info(
            "Tool done name=%s output_keys=%s has_attachments=%s",
            name,
            output_keys,
            bool(result.attachments),
        )
        return result
