"""ASGI entrypoint with lifespan management for the async dispatch worker."""

import os

from django.conf import settings
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

django_asgi_app = get_asgi_application()


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        from apps.dispatch.worker import start_worker_thread, stop_worker_thread

        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                if settings.DISPATCH_WORKER_AUTOSTART:
                    start_worker_thread()
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                if settings.DISPATCH_WORKER_AUTOSTART:
                    stop_worker_thread()
                await send({"type": "lifespan.shutdown.complete"})
                return
    else:
        await django_asgi_app(scope, receive, send)
