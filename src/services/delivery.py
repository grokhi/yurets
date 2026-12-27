"""Short-lived evidence of MP3 delivery. The radio runs in one Uvicorn process."""

import time
from collections import deque
from threading import Lock


class Delivery:
    def __init__(self, chunk_seconds: float):
        self._gap = max(2.0, chunk_seconds * 2)
        self._streams = {}
        self._lock = Lock()

    def sent(self, stream_id, *, now=None):
        # No database or network operations on the streaming path.
        now = time.time() if now is None else now
        with self._lock:
            spans = self._streams.get(stream_id)
            if spans is None:
                spans = self._streams[stream_id] = deque(maxlen=512)
            if spans and now - spans[-1][1] <= self._gap:
                spans[-1] = (spans[-1][0], now)
            else:
                spans.append((now, now))

    def spans(self, stream_id):
        with self._lock:
            return list(self._streams.get(stream_id, ()))

    def active(self, now):
        with self._lock:
            return {
                key: spans[-1][0]
                for key, spans in self._streams.items()
                if spans[-1][1] > now - self._gap
            }

    def purge(self, now):
        with self._lock:
            self._streams = {
                key: spans for key, spans in self._streams.items() if spans[-1][1] > now - 3600
            }


def played_intervals(spans, since, now, progress):
    """Intersect playback with delivery. Allow a short tail for buffered audio."""
    for index, (start, end) in enumerate(spans):
        if index == len(spans) - 1 and now - end <= 20:
            end += 20
        start = max(start, since)
        end = min(end, now, start + progress)
        if end > start:
            yield start, end
            progress -= end - start
        if progress <= 0:
            break
