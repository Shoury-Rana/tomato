"""PostgreSQL SKIP LOCKED async dispatch worker with lease-based crash recovery."""

import logging
import os
import threading
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from apps.dispatch.models import DispatchJob, JobStatus, JobType
from apps.dispatch.services import create_next_offer_for_order, expire_offer

logger = logging.getLogger(__name__)

_wake_event = threading.Event()
_stop_event = threading.Event()
_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None


def _make_worker_id() -> str:
    return f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def notify_worker() -> None:
    """Wake the in-process dispatch worker immediately after commit."""
    _wake_event.set()


def recover_stale_jobs(lease_seconds: int | None = None) -> int:
    """Reset RUNNING jobs whose lease has expired back to PENDING (or FAILED).

    Jobs actively held by a healthy worker within `lease_seconds` are untouched.
    """
    lease = (
        int(settings.DISPATCH_JOB_LEASE_SECONDS)
        if lease_seconds is None
        else int(lease_seconds)
    )
    now = timezone.now()
    cutoff = now - timedelta(seconds=lease)
    recovered = 0

    with transaction.atomic():
        stale_jobs = list(
            DispatchJob.objects.select_for_update(skip_locked=True).filter(
                status=JobStatus.RUNNING,
                locked_at__lte=cutoff,
            )
        )
        # Also recover legacy RUNNING rows that have locked_at=None
        null_locked = list(
            DispatchJob.objects.select_for_update(skip_locked=True).filter(
                status=JobStatus.RUNNING,
                locked_at__isnull=True,
                updated_at__lte=cutoff,
            )
        )
        for job in stale_jobs + null_locked:
            job.status = (
                JobStatus.FAILED
                if job.attempts >= job.max_attempts
                else JobStatus.PENDING
            )
            job.locked_at = None
            job.locked_by = ""
            job.run_at = now
            job.last_error = "Recovered after worker lease expiration."
            job.save(
                update_fields=[
                    "status",
                    "locked_at",
                    "locked_by",
                    "run_at",
                    "last_error",
                    "updated_at",
                ]
            )
            recovered += 1

    if recovered:
        logger.warning("Recovered %d stale RUNNING dispatch job(s)", recovered)
    return recovered


def process_one_job(worker_id: str | None = None) -> bool:
    """Claim and process a single due DispatchJob using FOR UPDATE SKIP LOCKED.

    Lease-based claiming prevents reclaiming jobs actively processed by a healthy
    worker, while automatically reclaiming jobs whose lease expired after a crash.
    Fencing via `locked_by=worker_id` ensures a zombie worker cannot overwrite
    state after losing its lease.
    """
    wid = worker_id or _make_worker_id()
    now = timezone.now()
    lease_seconds = int(settings.DISPATCH_JOB_LEASE_SECONDS)
    lease_cutoff = now - timedelta(seconds=lease_seconds)

    with transaction.atomic():
        job = (
            DispatchJob.objects.select_for_update(skip_locked=True)
            .filter(
                Q(status=JobStatus.PENDING, run_at__lte=now)
                | Q(status=JobStatus.RUNNING, locked_at__lte=lease_cutoff)
            )
            .order_by("run_at", "created_at")
            .first()
        )
        if not job:
            return False
        job.status = JobStatus.RUNNING
        job.attempts += 1
        job.locked_at = now
        job.locked_by = wid
        job.save(
            update_fields=["status", "attempts", "locked_at", "locked_by", "updated_at"]
        )

    try:
        if job.job_type == JobType.DISPATCH_ORDER:
            create_next_offer_for_order(job.order_id)
        elif job.job_type == JobType.EXPIRE_OFFER and job.offer_id:
            expire_offer(job.offer_id)
        else:
            logger.warning("Ignoring unknown job %s (%s)", job.id, job.job_type)
        DispatchJob.objects.filter(id=job.id, locked_by=wid).update(
            status=JobStatus.DONE,
            locked_at=None,
            locked_by="",
            updated_at=timezone.now(),
        )
    except Exception as exc:
        logger.exception("DispatchJob %s failed: %s", job.id, exc)
        next_status = (
            JobStatus.FAILED if job.attempts >= job.max_attempts else JobStatus.PENDING
        )
        DispatchJob.objects.filter(id=job.id, locked_by=wid).update(
            status=next_status,
            locked_at=None,
            locked_by="",
            last_error=str(exc),
            run_at=timezone.now() + timezone.timedelta(seconds=2),
            updated_at=timezone.now(),
        )
    return True


def run_worker_loop(stop_event: threading.Event | None = None) -> None:
    """Run the continuous worker loop until stop_event is set."""
    stop = stop_event or _stop_event
    worker_id = _make_worker_id()
    poll_interval = float(settings.DISPATCH_POLL_INTERVAL_SECONDS)
    reaper_interval = float(settings.DISPATCH_JOB_REAPER_INTERVAL_SECONDS)
    last_reap = 0.0

    logger.info(
        "Dispatch worker %s started (poll=%.2fs, lease=%ds)",
        worker_id,
        poll_interval,
        int(settings.DISPATCH_JOB_LEASE_SECONDS),
    )

    try:
        close_old_connections()
        recover_stale_jobs()
        last_reap = time.monotonic()
    except Exception:
        logger.exception("Initial stale job recovery failed")

    while not stop.is_set():
        try:
            close_old_connections()
            now_mono = time.monotonic()
            if now_mono - last_reap >= reaper_interval:
                recover_stale_jobs()
                last_reap = now_mono

            did_work = process_one_job(worker_id=worker_id)
            if not did_work:
                _wake_event.wait(timeout=poll_interval)
                _wake_event.clear()
        except Exception:
            logger.exception("Unhandled error in dispatch worker loop")
            _wake_event.wait(timeout=1.0)
            _wake_event.clear()
        finally:
            close_old_connections()
    logger.info("Dispatch worker %s stopped", worker_id)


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
