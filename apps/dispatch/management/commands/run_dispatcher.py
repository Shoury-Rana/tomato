"""Standalone management command to run the async dispatch worker."""

import signal
import threading

from django.core.management.base import BaseCommand

from apps.dispatch.worker import notify_worker, run_worker_loop


class Command(BaseCommand):
    help = "Run the Tomato Live PostgreSQL SKIP LOCKED dispatch worker."

    def handle(self, *args, **options):
        stop_event = threading.Event()

        def _handle_stop(signum, frame):
            stop_event.set()
            notify_worker()

        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)
        run_worker_loop(stop_event)
