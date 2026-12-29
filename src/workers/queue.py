"""Shared ARQ Redis enqueue helper with fast-fail defaults."""
from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

from arq import create_pool
from arq.connections import RedisSettings

from src.core.config import get_settings
from src.core.security import normalize_local_redis_url


def _fast_redis_settings() -> RedisSettings:
    rs = RedisSettings.from_dsn(normalize_local_redis_url(get_settings().redis_url))
    rs.conn_timeout = 2
    rs.conn_retries = 0
    rs.conn_retry_delay = 0
    return rs


async def enqueue_arq_job(
    job_name: str,
    *args: Any,
    _defer_by: timedelta | None = None,
    pool_factory: Callable[[RedisSettings], Any] | None = None,
) -> bool:
    """Enqueue one background ARQ job, failing fast when Redis is offline in dev/test."""
    return (
        await enqueue_arq_jobs(
            [(job_name, args, _defer_by)],
            pool_factory=pool_factory,
        )
        > 0
    )


async def enqueue_arq_jobs(
    jobs: list[tuple[str, tuple[Any, ...], timedelta | None]],
    *,
    pool_factory: Callable[[RedisSettings], Any] | None = None,
) -> int:
    """Enqueue a batch of ARQ jobs using a single pooled Redis connection."""
    if not jobs:
        return 0
    factory = pool_factory or create_pool
    try:
        pool = await factory(_fast_redis_settings())
        try:
            for job_name, job_args, defer_by in jobs:
                if defer_by is not None:
                    await pool.enqueue_job(job_name, *job_args, _defer_by=defer_by)
                else:
                    await pool.enqueue_job(job_name, *job_args)
        finally:
            await pool.aclose()
        return len(jobs)
    except Exception:
        return 0
