"""ASGI entrypoint with bounded sync executor and dispatch worker lifespan.

Architecture note (Phase 1 audit fix):
- Django 6.1's default `BaseHandler._get_response_async()` wraps synchronous
  views and `response.render()` with `sync_to_async(..., thread_sensitive=True)`,
  serializing all DRF requests onto a single thread under Uvicorn.
- Alternatives considered and rejected:
  1. Multiple Uvicorn workers (`--workers N`): breaks the in-memory SSE
     `OrderEventHub` across processes (requiring Redis Pub/Sub and extra Upstash
     command usage) and multiplies RAM / DB connections on Render Free.
  2. Custom ASGI/WSGI split (`WsgiToAsgi` or separate WSGI server): adds
     protocol translation overhead or a second process without solving event hub
     sharing.
- Chosen approach: single Uvicorn worker (`--workers 1`) with a `ThreadedASGIHandler`
  subclass that executes synchronous stateless JWT/DRF views on a bounded
  `ThreadPoolExecutor(max_workers=ASGI_SYNC_EXECUTOR_WORKERS)` with
  `thread_sensitive=False` and explicit `close_old_connections()` cleanup.
  Async views (SSE `/api/orders/:id/track`) stay directly on the asyncio event loop.
"""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import iscoroutinefunction, sync_to_async
from django.conf import settings
from django.core.asgi import ASGIHandler
from django.db import close_old_connections

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

_sync_executor: ThreadPoolExecutor | None = None


def _get_sync_executor() -> ThreadPoolExecutor:
    global _sync_executor
    if _sync_executor is None:
        _sync_executor = ThreadPoolExecutor(
            max_workers=max(2, int(settings.ASGI_SYNC_EXECUTOR_WORKERS)),
            thread_name_prefix="tomato-sync",
        )
    return _sync_executor


def _shutdown_sync_executor() -> None:
    global _sync_executor
    if _sync_executor is not None:
        _sync_executor.shutdown(wait=True, cancel_futures=False)
        _sync_executor = None


def _run_sync_with_db_cleanup(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    finally:
        close_old_connections()


class ThreadedASGIHandler(ASGIHandler):
    """ASGIHandler that runs sync views on a bounded non-thread-sensitive pool."""

    async def _get_response_async(self, request):
        response = None
        callback, callback_args, callback_kwargs = self.resolve_request(request)

        for middleware_method in self._view_middleware:
            response = await middleware_method(
                request, callback, callback_args, callback_kwargs
            )
            if response:
                break

        if response is None:
            wrapped_callback = self.make_view_atomic(callback)
            if iscoroutinefunction(wrapped_callback):
                coro = wrapped_callback(request, *callback_args, **callback_kwargs)
            else:
                executor = _get_sync_executor()
                coro = sync_to_async(
                    _run_sync_with_db_cleanup,
                    thread_sensitive=False,
                    executor=executor,
                )(wrapped_callback, request, *callback_args, **callback_kwargs)
            try:
                response = await coro
            except Exception as e:
                executor = _get_sync_executor()
                response = await sync_to_async(
                    _run_sync_with_db_cleanup,
                    thread_sensitive=False,
                    executor=executor,
                )(self.process_exception_by_middleware, e, request)
                if response is None:
                    raise

        self.check_response(response, callback)

        if hasattr(response, "render") and callable(response.render):
            for middleware_method in self._template_response_middleware:
                response = await middleware_method(request, response)
                self.check_response(
                    response,
                    middleware_method,
                    name="%s.process_template_response"
                    % (middleware_method.__self__.__class__.__name__,),
                )
            try:
                if iscoroutinefunction(response.render):
                    response = await response.render()
                else:
                    executor = _get_sync_executor()
                    response = await sync_to_async(
                        _run_sync_with_db_cleanup,
                        thread_sensitive=False,
                        executor=executor,
                    )(response.render)
            except Exception as e:
                executor = _get_sync_executor()
                response = await sync_to_async(
                    _run_sync_with_db_cleanup,
                    thread_sensitive=False,
                    executor=executor,
                )(self.process_exception_by_middleware, e, request)
                if response is None:
                    raise

        if asyncio.iscoroutine(response):
            raise RuntimeError("Response is still a coroutine.")
        return response


django_asgi_app = ThreadedASGIHandler()
django_asgi_app.load_middleware(is_async=True)


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        from apps.dispatch.worker import start_worker_thread, stop_worker_thread

        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                _get_sync_executor()
                if settings.DISPATCH_WORKER_AUTOSTART:
                    start_worker_thread()
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                if settings.DISPATCH_WORKER_AUTOSTART:
                    stop_worker_thread()
                _shutdown_sync_executor()
                await send({"type": "lifespan.shutdown.complete"})
                return
    else:
        await django_asgi_app(scope, receive, send)
