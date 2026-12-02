"""Whether anyone is using the site right now.

Background work (price refreshes, forecasts, history downloads) only matters to people
looking at the results, so the serverless scheduler skips its runs while nobody is
around. Every visitor request refreshes one Redis key that expires after the activity
window; the scheduler checks that key, either through Upstash's REST API straight from
the Cloudflare Worker (so an idle site never wakes the backend) or via ``/tick``.
"""

from __future__ import annotations

import time

from app.core.kv import KeyValueStore
from app.core.timeutil import utcnow

ACTIVITY_KEY = "activity:last_seen"
# Each process writes the key at most this often, however busy it is.
TOUCH_INTERVAL_SECONDS = 60


class ActivityTracker:
    def __init__(self, kv: KeyValueStore, window_seconds: int) -> None:
        self._kv = kv
        self._window = window_seconds
        self._last_touch: float | None = None

    async def touch(self) -> None:
        """Record a visit. Never raises: the KV layer swallows Redis outages."""
        now = time.monotonic()
        if self._last_touch is not None and now - self._last_touch < TOUCH_INTERVAL_SECONDS:
            return
        self._last_touch = now
        await self._kv.set(ACTIVITY_KEY, utcnow().isoformat(), ttl=self._window)

    async def is_active(self) -> bool:
        return await self._kv.get(ACTIVITY_KEY) is not None
