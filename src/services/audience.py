"""Report only playback time, with one timeline per anonymous browser."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from itertools import groupby
from statistics import median


def summarize(intervals, cutoff, now, active_streams):
    daily = defaultdict(Counter)
    countries = defaultdict(Counter)
    listeners, sessions, diagnostics = [], [], []
    live = set()
    observations = Counter()
    for visitor, rows in groupby(intervals, key=lambda row: row["visitor_id"]):
        days = set()
        seconds = 0
        until = cutoff
        last = None
        seen = set()
        for row in rows:
            start, end = max(cutoff, row["start"]), min(now, row["end"])
            if end <= start:
                continue
            streaming_since = active_streams.get((visitor, row["stream_id"]))
            if (
                row["advancing"]
                and row["ended_at"] is None
                and (
                    end > now - 20
                    or (streaming_since is not None and streaming_since <= row["last_seen"])
                )
            ):
                live.add(visitor)
            if row["id"] not in seen:
                seen.add(row["id"])
                observations[row["status"]] += 1
                diagnostics.append(
                    {
                        "visitor_id": visitor,
                        "at": row["last_seen"],
                        "ip": row["ip"],
                        "user_agent": row["user_agent"],
                        "observation_status": row["status"],
                    }
                )
            # Rows are ordered by start. Charge overlapping tabs only once, even
            # when a suspended tab reports an earlier interval out of order.
            start = max(start, until)
            if end <= start:
                continue
            if last is None or start - until > 60:
                sessions.append(0.0)
            sessions[-1] += end - start
            seconds += end - start
            countries[row["country"] or "unknown"][visitor] += end - start
            until, last = end, row
            while start < end:
                day = datetime.fromtimestamp(start, UTC).date().isoformat()
                boundary = min(end, (start // 86400 + 1) * 86400)
                daily[day][visitor] += boundary - start
                days.add(day)
                start = boundary
        if last is not None:
            listeners.append(
                {
                    "visitor_id": visitor,
                    "country": last["country"],
                    "days": len(days),
                    "listening_seconds": seconds,
                }
            )

    def breakdown(key, groups):
        return [
            {key: name, "listeners": len(times), "listening_seconds": sum(times.values())}
            for name, times in groups.items()
        ]

    returning = sum(person["days"] >= 2 for person in listeners)
    return {
        "totals": {
            "listening_now": len(live),
            "listeners": len(listeners),
            "listening_seconds": sum(person["listening_seconds"] for person in listeners),
            "sessions": len(sessions),
            "sessions_over_minute": sum(s >= 60 for s in sessions),
            "median_seconds": median(sessions) if sessions else 0,
            "returning_listeners": returning,
            "returning_percent": round(100 * returning / len(listeners), 1) if listeners else 0,
        },
        "listeners": sorted(listeners, key=lambda r: -r["listening_seconds"])[:50],
        "countries": sorted(breakdown("country", countries), key=lambda r: -r["listening_seconds"]),
        "daily": sorted(breakdown("day", daily), key=lambda r: r["day"], reverse=True),
        "details": sorted(diagnostics, key=lambda r: -r["at"])[:100],
        "observation": {"mode": "observe_only", "counts": dict(observations)},
    }
