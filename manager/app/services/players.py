"""Live player counts, asked of each running server.

Nothing is stored: like container status, a count is only ever what the server
says right now. Servers are asked in parallel so one that hangs until its timeout
does not hold up every other card on the page.
"""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor

from ..instances import Instance


class PlayerProbe:
    def __init__(self, host: str, timeout: float = 1.0, workers: int = 8) -> None:
        self.host = host
        self.timeout = timeout
        self._pool = ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="players")

    def count(self, instance: Instance, cfg: dict) -> int | None:
        query = getattr(instance.adapter, "query_players", None)
        if query is None:
            return None  # a game with no way to ask
        return query(self.host, cfg, self.timeout)

    def counts(self, targets: Iterable[tuple[Instance, dict]]) -> dict[str, int | None]:
        """Player count per instance id. Pass only instances that are running."""
        futures = {instance.id: self._pool.submit(self.count, instance, cfg)
                   for instance, cfg in targets}
        return {instance_id: future.result() for instance_id, future in futures.items()}

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
