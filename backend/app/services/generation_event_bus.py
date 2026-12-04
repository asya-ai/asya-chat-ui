from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import redis
import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

CHANNEL_PREFIX = "chatui:gen:"
# How long to wait for a pub/sub message before falling back to a DB poll.
SUBSCRIBE_TIMEOUT_SECONDS = 2.0

_sync_client: redis.Redis | None = None


def _broker_url() -> str:
    return os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")


def generation_channel(task_id: UUID | str) -> str:
    return f"{CHANNEL_PREFIX}{task_id}"


def get_sync_redis() -> redis.Redis:
    global _sync_client
    if _sync_client is None:
        _sync_client = redis.Redis.from_url(_broker_url(), decode_responses=True)
    return _sync_client


def publish_generation_event(
    task_id: UUID | str,
    *,
    sequence: int,
    event_type: str,
    payload: dict[str, Any] | None,
) -> None:
    """Best-effort notify live subscribers after an event is persisted."""
    try:
        client = get_sync_redis()
        client.publish(
            generation_channel(task_id),
            json.dumps(
                {
                    "sequence": sequence,
                    "event_type": event_type,
                    "payload": payload,
                },
                ensure_ascii=False,
            ),
        )
    except Exception:
        logger.debug(
            "Failed to publish generation event task=%s seq=%s",
            task_id,
            sequence,
            exc_info=True,
        )


async def iter_generation_notifications(
    task_id: UUID | str,
    *,
    timeout_seconds: float = SUBSCRIBE_TIMEOUT_SECONDS,
) -> AsyncIterator[dict[str, Any] | None]:
    """
    Yield pub/sub payloads for a generation task.

    Yields ``None`` when ``timeout_seconds`` elapses without a message so callers
    can fall back to a DB catch-up poll.
    """
    client: aioredis.Redis | None = None
    pubsub: aioredis.client.PubSub | None = None
    try:
        client = aioredis.from_url(_broker_url(), decode_responses=True)
        pubsub = client.pubsub()
        await pubsub.subscribe(generation_channel(task_id))
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=timeout_seconds,
            )
            if message is None:
                yield None
                continue
            data = message.get("data")
            if not isinstance(data, str):
                continue
            try:
                parsed = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                yield parsed
    finally:
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(generation_channel(task_id))
                await pubsub.aclose()
            except Exception:
                logger.debug("Failed to close generation pubsub", exc_info=True)
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                logger.debug("Failed to close generation redis client", exc_info=True)


class GenerationSubscription:
    """Subscribe *before* reading the DB backlog so no event falls in between.

    ``async with GenerationSubscription(task_id) as sub: await sub.next(timeout)``
    returns a parsed payload, or ``None`` on timeout. Raises if Redis is down so
    callers can fall back to DB polling.
    """

    def __init__(self, task_id: UUID | str) -> None:
        self._channel = generation_channel(task_id)
        self._client: aioredis.Redis | None = None
        self._pubsub: aioredis.client.PubSub | None = None

    async def __aenter__(self) -> "GenerationSubscription":
        self._client = aioredis.from_url(_broker_url(), decode_responses=True)
        self._pubsub = self._client.pubsub()
        try:
            await self._pubsub.subscribe(self._channel)
        except Exception:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def next(self, timeout_seconds: float) -> dict[str, Any] | None:
        assert self._pubsub is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            message = await self._pubsub.get_message(
                ignore_subscribe_messages=True, timeout=remaining
            )
            if message is None:
                return None
            data = message.get("data")
            if not isinstance(data, str):
                continue
            try:
                parsed = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed

    async def __aexit__(self, *_exc: object) -> None:
        if self._pubsub is not None:
            try:
                await self._pubsub.unsubscribe(self._channel)
                await self._pubsub.aclose()
            except Exception:
                logger.debug("Failed to close generation pubsub", exc_info=True)
            self._pubsub = None
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                logger.debug("Failed to close generation redis client", exc_info=True)
            self._client = None
