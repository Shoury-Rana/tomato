"""PostgreSQL SKIP LOCKED async dispatch worker."""

import logging
import threading

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from apps.dispatch.models import DispatchJob, JobStatus, JobType
from apps.dispatch.services import create_next_offer_for_order, expire_offer

logger = logging.getLogger(__name__)

_wake_event = threading.Event()
_stop_event = threading.Event()
_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None


def notify_worker() -> None:
    """Wake the in-process dispatch worker immediately after commit."""
    _wake_event.set()


def process_one_job() -> bool:
    """Claim and process a single due DispatchJob using FOR UPDATE SKIP LOCKED.

    Returns True if a job was claimed and processed, False if queue was empty.
    """
    now = timezone.now()
    with transaction.atomic():
        job = (
            DispatchJob.objects.select_for_update(skip_locked=True)
            .filter(status=JobStatus.PENDING, run_at__lte=now)
            .order_by("run_at", "created_at")
            .first()
        )
        if not job:
            return False
        job.status = JobStatus.RUNNING
        job.attempts += 1
        job.save(update_fields=["status", "attempts", "updated_at"])

    try:
        if job.job_type == JobType.DISPATCH_ORDER:
            create_next_offer_for_order(job.order_id)
        elif job.job_type == JobType.EXPIRE_OFFER and job.offer_id:
            expire_offer(job.offer_id)
        else:
            logger.warning("Ignoring unknown job %s (%s)", job.id, job.job_type)
        DispatchJob.objects.filter(id=job.id).update(
            status=JobStatus.DONE, updated_at=timezone.now()
        )
    except Exception as exc:
        logger.exception("DispatchJob %s failed: %s", job.id, exc)
        next_status = (
            JobStatus.FAILED if job.attempts >= job.max_attempts else JobStatus.PENDING
        )
        DispatchJob.objects.filter(id=job.id).update(
            status=next_status,
            last_error=str(exc),
            run_at=timezone.now() + timezone.timedelta(seconds=2),
            updated_at=timezone.now(),
        )
    return True


def run_worker_loop(stop_event: threading.Event | None = None) -> None:
    """Run the continuous worker loop until stop_event is set."""
    stop = stop_event or _stop_event
    poll_interval = float(settings.DISPATCH_POLL_INTERVAL_SECONDS)
    logger.info("Dispatch worker started (poll_interval=%.2fs)", poll_interval)
    while not stop.is_set():
        try:
            close_old_connections()
            did_work = process_one_job()
            if not did_work:
                _wake_event.wait(timeout=poll_interval)
                _wake_event.clear()
        except Exception:
            logger.exception("Unhandled error in dispatch worker loop")
            _wake_event.wait(timeout=1.0)
            _wake_event.clear()
        finally:
            close_old_connections()
    logger.info("Dispatch worker stopped")


def start_worker_thread() -> None:
    """Start the background dispatch worker thread (idempotent)."""
    global _worker_thread
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _stop_event.clear()
        _worker_thread = threading.Thread(
            target=run_worker_loop,
            args=(_stop_event,),
            name="tomato-dispatch-worker",
            daemon=True,
        )
        _worker_thread.start()


def stop_worker_thread(timeout: float = 5.0) -> None:
    """Signal the background dispatch worker thread to stop."""
    global _worker_thread
    _stop_event.set()
    _wake_event.set()
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            _worker_thread.join(timeout=timeout)
        _worker_thread = None
