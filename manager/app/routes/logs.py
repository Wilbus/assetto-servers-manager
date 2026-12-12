"""A server's container log, as a page and as a live SSE stream."""

from __future__ import annotations

import threading
from queue import Queue

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from ..auth import requires_auth
from ..streams import SSE_HEADERS, STREAM_END, drain, offer
from ..web import InstanceDep, Svc, render

router = APIRouter(dependencies=[Depends(requires_auth)])

# Lines buffered per log viewer; a stalled tab drops its oldest.
LOG_BUFFER = 1000


@router.get("/instances/{instance_id}/logs", response_class=HTMLResponse)
def logs_page(request: Request, instance: InstanceDep):
    # The log itself arrives over the stream, which starts with the recent tail:
    # rendering that tail here as well would show it twice.
    return render(request, "logs.html", instance=instance)


@router.get("/instances/{instance_id}/logs/stream")
async def logs_stream(instance: InstanceDep, services: Svc):
    """Container log as SSE: `line` events, then `end` when the container stops.
    Docker is read on a thread of its own, and leaving the page closes the Docker
    stream under it so that thread exits too."""
    follower = services.docker.follow(instance)
    queue: Queue = Queue(maxsize=LOG_BUFFER)

    def pump() -> None:
        try:
            for line in follower:
                offer(queue, {"event": "line", "data": line})
        except Exception as exc:  # noqa: BLE001 - surface it in the pane
            offer(queue, {"event": "line", "data": f"(log stream failed: {exc})"})
        finally:
            offer(queue, {"event": "end"})
            offer(queue, STREAM_END)

    async def events():
        threading.Thread(target=pump, daemon=True, name=f"logs-{instance.id}").start()
        try:
            async for frame in drain(queue):
                yield frame
        finally:
            follower.close()

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers=SSE_HEADERS)
