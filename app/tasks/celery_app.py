from celery import Celery
from celery.signals import worker_init
from celery.schedules import crontab
from app.config import get_settings

settings = get_settings()

celery_app = Celery(
    "litmusic",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=[
        "app.tasks.notification_tasks",
        "app.tasks.download_tasks",
        "app.tasks.scheduled_tasks",
        "app.tasks.ai_tasks",
        "app.tasks.upload_tasks",
        "app.tasks.render_tasks",
        "app.tasks.price_sync_tasks",
        "app.tasks.deletion_tasks",
    ],
)

celery_app.conf.broker_connection_retry_on_startup = True
celery_app.conf.broker_connection_timeout = 3
celery_app.conf.broker_transport_options = {
    "socket_connect_timeout": 3,
    "socket_timeout": 3,
    "retry_on_timeout": False,
}
celery_app.conf.task_publish_retry_policy = {
    "max_retries": 2,
    "interval_start": 0,
    "interval_step": 0.2,
    "interval_max": 0.5,
}


@worker_init.connect
def _unpooled_db_sessions(**_):
    # Runs in the worker's main process before it forks its pool, so every
    # child inherits it. The API imports this module too (to call .delay()),
    # but never fires worker_init, so its connection pool is left alone.
    from app.database import use_null_pool

    use_null_pool()

celery_app.conf.beat_schedule = {
    "cleanup-expired-downloads-hourly": {
        "task": "app.tasks.download_tasks.cleanup_expired_downloads",
        "schedule": 3600.0,
    },
    # Third-party deletions that did not go through first time. Frequent because
    # each row carries its own backoff — the sweep only acts on what is due, and
    # an empty queue costs one indexed SELECT.
    "retry-deletion-propagation": {
        "task": "app.tasks.deletion_tasks.retry_pending_deletion_propagation",
        "schedule": 300.0,
    },
    # Email/password sign-ups that never entered their code. The cutoff is
    # UNVERIFIED_ACCOUNT_TTL_HOURS; running hourly just keeps each batch small.
    "purge-unverified-accounts": {
        "task": "app.tasks.scheduled_tasks.purge_unverified_accounts",
        "schedule": 3600.0,
    },
    "reconcile-store-prices": {
        "task": "app.tasks.price_sync_tasks.reconcile_store_prices",
        "schedule": float(settings.price_sync_interval_seconds),
    },
    # One roundup a day rather than an email per upload. A fixed hour, not an
    # interval, so it lands at a predictable time for readers; the task sends
    # nothing at all when there is nothing new.
    "new-content-digest": {
        "task": "app.tasks.notification_tasks.send_content_digest",
        "schedule": crontab(hour=settings.content_digest_hour_utc, minute=0),
    },
}
celery_app.conf.timezone = "UTC"
