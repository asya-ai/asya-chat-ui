from __future__ import annotations

import logging
import os

from celery import Celery
from celery.signals import worker_process_init


def _get_broker_url() -> str:
    return os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")


def _get_backend_url() -> str:
    return os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")


# Redis BRPOP checks queues in listed order, so workers must subscribe with
# generation before embedding to prefer chat answers over reindex work.
QUEUE_GENERATION = "generation"
QUEUE_EMBEDDING = "embedding"
QUEUE_DEFAULT = "celery"
WORKER_QUEUES = f"{QUEUE_GENERATION},{QUEUE_DEFAULT},{QUEUE_EMBEDDING}"


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# Prefork children keep ONNX + allocator growth forever unless recycled.
# Defaults: replace after 40 tasks, or after ~2.5GiB RSS (KiB).
_MAX_TASKS_PER_CHILD = _positive_int_env("CELERY_MAX_TASKS_PER_CHILD", 40)
_MAX_MEMORY_PER_CHILD_KB = _positive_int_env(
    "CELERY_MAX_MEMORY_PER_CHILD_KB", 2_560_000
)

celery_app = Celery("chatui", broker=_get_broker_url(), backend=_get_backend_url())
celery_app.conf.update(
    task_track_started=True,
    # High ceiling for long embedding/reindex jobs; chat generation overrides down.
    task_time_limit=60 * 60 * 12 + 300,
    task_soft_time_limit=60 * 60 * 12,
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=_MAX_TASKS_PER_CHILD,
    worker_max_memory_per_child=_MAX_MEMORY_PER_CHILD_KB,
    task_default_queue=QUEUE_DEFAULT,
    task_routes={
        "chatui.generate_chat_response": {"queue": QUEUE_GENERATION},
        "chatui.reindex_agent_source": {"queue": QUEUE_EMBEDDING},
        "chatui.index_project_chat": {"queue": QUEUE_EMBEDDING},
        "chatui.index_space_chat": {"queue": QUEUE_EMBEDDING},  # legacy alias
    },
    beat_schedule={
        "cleanup-incognito-chats": {
            "task": "chatui.cleanup_incognito_chats",
            "schedule": 60 * 5,
        },
        "cleanup-stale-generation-tasks": {
            "task": "chatui.cleanup_stale_generation_tasks",
            "schedule": 60 * 5,
        },
        "compact-generation-events-backlog": {
            "task": "chatui.compact_generation_events_backlog",
            "schedule": 60 * 10,
        },
        "refresh-model-capabilities-daily": {
            "task": "chatui.refresh_model_capabilities",
            "schedule": 60 * 60 * 24,
        },
        "cleanup-retained-data-daily": {
            "task": "chatui.cleanup_retained_data",
            "schedule": 60 * 60 * 24,
        },
    },
)

celery_app.autodiscover_tasks(["app.workers"])

@worker_process_init.connect
def _reset_db_pool_in_child(**_kwargs: object) -> None:
    """Never share the parent's pooled DB sockets with prefork children."""
    from app.db.session import reset_engine_after_fork

    reset_engine_after_fork()


# Register worker lifecycle hooks (scraper DNS probe, interrupted-gen resume).
from app.workers import generation_resume as _generation_resume  # noqa: E402,F401
from app.workers import scraper_dns as _scraper_dns  # noqa: E402,F401
