from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.langchain_runtime.agentic_loop import _tool_names_in_history
from app.services.tools.registry import TOOL_SEARCH_NAME, ToolRegistry, ToolResult, ToolSpec


def _spec(name: str, description: str = "") -> ToolSpec:
    return ToolSpec(name=name, description=description, parameters={"type": "object", "properties": {}})


async def _ok(_args: dict) -> ToolResult:
    return ToolResult(name="x", output={"ok": True})


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(_spec("web_search", "Search the web"), _ok)
    registry.register(_spec("gmail__send_message", "[Gmail] Send an email"), _ok, deferred=True)
    registry.register(_spec("calendar__list_events", "[Calendar] List events"), _ok, deferred=True)
    return registry


@pytest.mark.asyncio
async def test_deferred_tools_hidden_until_searched() -> None:
    registry = _registry()
    names = [spec.name for spec in registry.list_specs()]
    assert names == ["web_search", TOOL_SEARCH_NAME]
    assert {spec.name for spec in registry.all_specs()} >= {"gmail__send_message"}

    result = await registry.execute(TOOL_SEARCH_NAME, {"query": "send email gmail"})
    assert "gmail__send_message" in result.output["newly_loaded"]
    names = [spec.name for spec in registry.list_specs()]
    assert names[-1] == "gmail__send_message"
    assert "calendar__list_events" not in names


@pytest.mark.asyncio
async def test_calling_deferred_tool_by_name_activates_it() -> None:
    registry = _registry()
    result = await registry.execute("calendar__list_events", {})
    assert result.output == {"ok": True}
    assert "calendar__list_events" in [spec.name for spec in registry.list_specs()]


def test_no_search_tool_without_deferred_tools() -> None:
    registry = ToolRegistry()
    registry.register(_spec("web_search"), _ok)
    assert [spec.name for spec in registry.list_specs()] == ["web_search"]


def test_tool_names_in_history() -> None:
    messages = [
        {"role": "assistant", "tool_calls": [{"id": "1", "name": "gmail__send_message"}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "calendar__list_events"}}]},
        {"role": "user", "content": "hi"},
    ]
    assert _tool_names_in_history(messages) == ["gmail__send_message", "calendar__list_events"]


@pytest.mark.asyncio
async def test_context_summary_reused_across_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.workers import tasks

    store: dict[str, dict] = {}
    monkeypatch.setattr(tasks, "_load_context_summary", lambda chat_id: store.get(str(chat_id)))
    monkeypatch.setattr(
        tasks, "_store_context_summary", lambda chat_id, data: store.__setitem__(str(chat_id), data)
    )
    monkeypatch.setattr(tasks, "_append_event", lambda *a, **k: None)
    calls: list[int] = []

    async def _fake_summary(_provider, _model, request):
        calls.append(1)
        return SimpleNamespace(content="SUMMARY", usage=None)

    monkeypatch.setattr(tasks, "chat_with_langchain", _fake_summary)
    model = SimpleNamespace(context_length=1_000_000, model_name="m", id=uuid4())
    chat_id = uuid4()
    history = [{"role": "system", "content": "sys"}] + [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        for i in range(70)
    ]

    async def _run(msgs):
        return await tasks._summarize_context_if_needed(
            session=None,
            task_id=uuid4(),
            sequence_ref=[0],
            provider=None,
            model=model,
            messages=msgs,
            chat_id=chat_id,
        )

    first = await _run(history)
    assert len(calls) == 1
    assert any("SUMMARY" in str(m.get("content")) for m in first)

    # Next turn: two more messages. The cached summary still covers a prefix.
    history2 = history + [
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": "reply"},
    ]
    second = await _run(history2)
    assert len(calls) == 1, "summary should be reused, not recomputed"
    assert second[0] == {"role": "system", "content": "sys"}
    assert second[-1] == {"role": "assistant", "content": "reply"}


@pytest.mark.asyncio
async def test_stream_synthesizes_done_when_terminal_without_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import chats

    task_id = uuid4()
    monkeypatch.setattr(chats, "_TERMINAL_EVENT_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(chats, "_load_events_and_terminal", lambda _tid, _after: ([], True))
    monkeypatch.setattr(
        chats,
        "_synthesized_terminal_payload",
        lambda tid: {"done": True, "content": "final", "task_id": str(tid)},
    )

    class _NoRedis:
        def __init__(self, *_a):
            pass

        async def __aenter__(self):
            raise RuntimeError("no redis")

    monkeypatch.setattr(chats, "GenerationSubscription", _NoRedis)

    payloads = [p async for p in chats._iter_task_event_payloads(task_id)]
    assert payloads == [{"done": True, "content": "final", "task_id": str(task_id)}]
