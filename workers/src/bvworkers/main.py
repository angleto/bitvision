"""Arq worker entry point.

Run with: `uv run arq bvworkers.main.WorkerSettings`
"""

from urllib.parse import parse_qs, urlparse

from arq.connections import RedisSettings
from arq.cron import cron
from bvphoenix.db.engine import make_async_engine

from bvworkers.config import get_settings
from bvworkers.tasks import registry

_settings = get_settings()


def _redis_settings(dsn: str) -> RedisSettings:
    """RedisSettings from URL, honouring ssl_cert_reqs query param.

    arq's ``RedisSettings.from_dsn`` ignores query params, so a
    ``rediss://...?ssl_cert_reqs=none`` URL is parsed but the cert
    verification stays strict. Scaleway Managed Redis ships a
    self-signed cert, which fails strict verification — match what
    redis-py's ``from_url`` does and propagate the param manually.
    The arq dataclass declares ``ssl_cert_reqs: str``, so the value
    must be a string ('none', 'optional', 'required'); the integer
    enum (``ssl.CERT_NONE``) breaks redis-py's RedisSSLContext on
    Python 3.12+.
    """
    rs = RedisSettings.from_dsn(dsn)
    if rs.ssl:
        q = parse_qs(urlparse(dsn).query)
        v = (q.get("ssl_cert_reqs") or [""])[0].lower()
        if v in ("none", "optional", "required"):
            rs.ssl_cert_reqs = v
    return rs


async def startup(ctx: dict) -> None:  # type: ignore[type-arg]
    """Per-worker startup — database pool, S3 client, model loading go here."""
    ctx["settings"] = _settings
    # ONE bounded DB engine per worker process, shared by the high-volume
    # embed tasks (embed_bge_m3 / embed_text_ml / embed_text). The older
    # pattern created a fresh engine (and pool) PER JOB and disposed it only
    # on the happy path, so a backfill flood leaked a connection on every
    # error and exhausted Postgres. A single bounded pool caps this worker
    # to ``pool_size`` connections regardless of ``max_jobs``.
    ctx["db_engine"] = make_async_engine(
        _settings.database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=0,
        pool_recycle=1800,
    )


async def shutdown(ctx: dict) -> None:  # type: ignore[type-arg]
    """Per-worker teardown."""
    engine = ctx.get("db_engine")
    if engine is not None:
        await engine.dispose()
    return None


# Cron schedule for periodic maintenance tasks. Two responsibilities:
#
#   1. Drain the ``jobs`` table + S3 artifacts past ``expires_at``.
#      Per-row TTL is days; hourly would be enough on its own.
#   2. Reap stale ``running`` / ``queued`` rows whose worker died
#      mid-flight. The reaper window is 5 min (see
#      ``cleanup_jobs._STALE_AFTER``); firing the cron only hourly
#      would let a "ghost" in-progress job sit in the user's panel
#      for up to an hour after a rolling restart killed the runner.
#
# Compromise: every 5 minutes. The cleanup batch is bounded
# (``_BATCH_SIZE`` rows) and the reaper is a single statement-level
# UPDATE, so the job stays cheap; the wasted work in a quiet system
# is negligible.
CRON_JOBS = [
    cron(
        "bvworkers.tasks.cleanup_jobs.cleanup_expired_jobs",
        minute={2, 7, 12, 17, 22, 27, 32, 37, 42, 47, 52, 57},
        run_at_startup=False,
    ),
    # Sprint 3 (ADR 0006): hard-purge soft-deleted patient documents
    # past their retention window. Nightly at 03:13 to avoid the
    # cleanup_expired_jobs slot.
    cron(
        "bvworkers.tasks.purge_documents.purge_expired_documents",
        hour=3,
        minute=13,
        run_at_startup=False,
    ),
    # Nightly, away from the slots above: addresses and password hashes of
    # changes of address that are over.
    cron(
        "bvworkers.tasks.purge_email_changes.purge_email_changes",
        hour=3,
        minute=24,
        run_at_startup=False,
    ),
    # Sprint C (v3.5): outbound notification dispatcher. Scans
    # ``notification_dispatches`` for pending rows past their
    # scheduled time and ships them through the configured channel
    # (Scaleway TEM via SMTP for email, plus webhook backends when
    # enabled). Every 5 minutes — same cadence as cleanup_expired_jobs,
    # offset by one minute so the two crons don't lock the same DB
    # connection at exactly the same instant. The dispatcher itself
    # is idempotent; safe to retry on a worker restart.
    cron(
        "bvworkers.tasks.dispatch_notification.notification_safety_net",
        minute={3, 8, 13, 18, 23, 28, 33, 38, 43, 48, 53, 58},
        run_at_startup=False,
    ),
    # Resumable-upload Phase 3 GC (DESIGN.md §11.6): reap abandoned
    # upload_sessions — abort their S3 multipart uploads + delete staged
    # objects, then drop the rows. Offset by 1 minute from the other crons so
    # they don't lock the same DB connection at once. The 1-hour STALE_WINDOW
    # (vs the jobs reaper's 5 min) is deliberate: a user may legitimately pause
    # mid-upload for minutes; append_chunk bumps updated_at so an actively
    # progressing upload is never reaped.
    # Outbound email ledger drain. Rows land in ``email_deliveries``
    # before their first send; when the relay is reachable that attempt
    # succeeds inline and this cron finds nothing. It exists for the
    # case that actually happened on 2026-07-31, when the SMTP port was
    # blackholed and undelivered messages had nobody owning the retry.
    # Offset by 2 minutes from the other crons so they don't contend on
    # the same DB connection.
    cron(
        "bvworkers.tasks.drain_email_deliveries.drain_email_deliveries",
        minute={2, 7, 12, 17, 22, 27, 32, 37, 42, 47, 52, 57},
        run_at_startup=False,
    ),
    cron(
        "bvworkers.tasks.cleanup_upload_sessions.cleanup_upload_sessions",
        minute={1, 6, 11, 16, 21, 26, 31, 36, 41, 46, 51, 56},
        run_at_startup=False,
    ),
    # Patient inbox recovery + retention sweep (task fbbf5270): re-issue
    # lost staging/promotion enqueues, re-queue stale auto-check runs,
    # expire undecided items + purge raw .eml past retention. Each batch
    # is bounded (100 rows per concern); offset to minute 4 so it never
    # collides with the other 5-minute crons on the same tick.
    cron(
        "bvworkers.tasks.inbox.inbox_maintenance",
        minute={4, 9, 14, 19, 24, 29, 34, 39, 44, 49, 54, 59},
        run_at_startup=False,
    ),
    # Self-healing Visual Search indexer (task: "indicizzazione automatica").
    # Enqueues embed_series for any embeddable image series still missing a
    # biomedclip-v1 vector, so /api/similar-to indexing converges with NO
    # manual backfill. The import-time enqueue (services.ingest_jobs) is
    # best-effort and was silently lost on a Redis blip / workers-down; this
    # cron is the sweep that heals it. Bounded per tick + job-id deduped, so
    # it is cheap when nothing is missing and never piles duplicates (see
    # reconcile_embeddings). Minute 0/5/.. is the only free 5-minute slot,
    # clear of the other crons' minutes. run_at_startup so a fresh deploy /
    # large import starts draining immediately instead of waiting a tick.
    cron(
        "bvworkers.tasks.reconcile_embeddings.reconcile_missing_embeddings",
        minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
        run_at_startup=True,
    ),
    # Public-contribution recovery sweep: re-queue stale auto-check runs and
    # re-enqueue lost promotions (an ``accepted`` submission whose promote
    # enqueue was dropped would otherwise stick forever). Low traffic — every
    # 30 minutes is plenty, and the odd minutes stay clear of the 5-minute
    # crons above.
    cron(
        "bvworkers.tasks.public_contribution.contribution_maintenance",
        minute={16, 46},
        run_at_startup=False,
    ),
]


class WorkerSettings:
    functions = registry.FUNCTIONS
    cron_jobs = CRON_JOBS
    redis_settings = _redis_settings(_settings.redis_url)
    on_startup = startup
    on_shutdown = shutdown
    max_jobs = 10
    job_timeout = 60 * 30  # 30 min — DICOM ingestion can be long
    keep_result = 60 * 60
