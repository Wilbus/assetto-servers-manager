"""Server-sent-event plumbing shared by the steamcmd job and container logs.

Both feeds have the same shape: a producer thread puts event dicts
({"event": ..., "data": ...}) on a bounded queue, and an async generator turns
them into SSE frames for one browser connection.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from queue import Empty, Full, Queue

# Queued to a subscriber to mean "this stream will never produce another event".
STREAM_END = object()

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

_POLL_INTERVAL = 0.2
# Well under the idle timeouts of common reverse proxies.
_PING_INTERVAL = 15.0


def offer(queue: Queue, item) -> None:
    """Put without ever blocking: a full queue drops its oldest item.

    A wedged browser tab must never stall the producer, so a slow subscriber
    loses old events rather than backing the producer up.
    """
    try:
        queue.put_nowait(item)
    except Full:
        with suppress(Empty):
            queue.get_nowait()  # drop oldest
        with suppress(Full):
            queue.put_nowait(item)


def sse(event: str, data: str | None = None) -> str:
    """One SSE frame.

    A line break inside `data` would end the field early and the browser would
    misread the rest, so each line gets its own `data:` field; the browser joins
    them back with newlines.

    A frame with no `data:` field at all is silently discarded by EventSource
    (its data buffer is empty at dispatch), so a bare signal like `guard` or
    `end` still carries an empty `data:` line or the listener never fires.
    """
    frame = f"event: {event}\n"
    if data is None:
        return frame + "data:\n\n"
    for line in data.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        frame += f"data: {line}\n"
    return frame + "\n"


async def drain(queue: Queue) -> AsyncIterator[str]:
    """Forward queued event dicts as SSE frames until STREAM_END.

    Polls the queue instead of blocking in an executor: a blocked executor
    thread cannot be cancelled when the client disconnects. Sends a comment
    frame on quiet stretches so proxies do not drop the idle connection.
    """
    since_ping = 0.0
    while True:
        while True:
            try:
                event = queue.get_nowait()
            except Empty:
                break
            if event is STREAM_END:
                return
            data = event.get("data")
            yield sse(event["event"], None if data is None else str(data))
            since_ping = 0.0
        await asyncio.sleep(_POLL_INTERVAL)
        since_ping += _POLL_INTERVAL
        if since_ping >= _PING_INTERVAL:
            since_ping = 0.0
            yield ": ping\n\n"
