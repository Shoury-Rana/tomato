"""In-process async pub/sub hub for SSE order tracking (single Uvicorn worker)."""

import asyncio
import json
import threading
import time
from collections import defaultdict
from typing import Any


class OrderEventHub:
    """Fan-out broker mapping order_id -> set of (loop, asyncio.Queue) subscribers.

    Thread-safe `publish()` so sync DRF views and the dispatch worker thread can
    push events directly to async SSE generator coroutines without extra Redis
    Pub/Sub command overhead on free-tier Upstash.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = (
            defaultdict(list)
        )

    def subscribe(self, order_id: str) -> asyncio.Queue:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        with self._lock:
            self._subscribers[str(order_id)].append((loop, queue))
        return queue

    def unsubscribe(self, order_id: str, queue: asyncio.Queue) -> None:
        key = str(order_id)
        with self._lock:
            subs = self._subscribers.get(key)
            if not subs:
                return
            self._subscribers[key] = [pair for pair in subs if pair[1] is not queue]
            if not self._subscribers[key]:
                del self._subscribers[key]

    @staticmethod
    def _enqueue(queue: asyncio.Queue, item: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def publish(self, order_id: str, event_type: str, data: dict[str, Any]) -> None:
        message = {
            "event": event_type,
            "data": data,
            "ts": time.time(),
        }
        with self._lock:
            targets = list(self._subscribers.get(str(order_id), ()))
        for loop, queue in targets:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(self._enqueue, queue, message)
                except RuntimeError:
                    # Event loop closed between is_closed() check and enqueue
                    pass


def format_sse(event_type: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, default=str)
    return f"event: {event_type}\ndata: {payload}\n\n"


event_hub = OrderEventHub()
