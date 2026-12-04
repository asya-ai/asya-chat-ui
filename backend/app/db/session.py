from sqlmodel import Session, create_engine

from app.core.config import settings

# Server-side safety net: a transaction left open (e.g. a connection whose
# protocol stream got corrupted) would otherwise hold row locks forever and
# queue every request touching those rows until the API pool is exhausted.
# Generations hold transactions across LLM awaits, so keep this well above
# the 20-minute Celery hard time limit.
_IDLE_IN_TRANSACTION_TIMEOUT_MS = 30 * 60 * 1000

engine = create_engine(
    settings.database_url,
    echo=False,
    pool_pre_ping=True,
    connect_args={
        "options": f"-c idle_in_transaction_session_timeout={_IDLE_IN_TRANSACTION_TIMEOUT_MS}"
    },
)


def reset_engine_after_fork() -> None:
    """Drop pooled connections inherited from the parent process.

    A forked child shares the parent's sockets. If two processes use the same
    pooled connection, psycopg reports "lost synchronization with server" and
    Postgres keeps a transaction open that never ends, holding its locks.
    ``close=False`` leaves the parent's sockets alone and just forgets them here.
    """
    engine.dispose(close=False)


def SessionLocal() -> Session:
    return Session(engine)


def get_session():
    with Session(engine) as session:
        yield session
