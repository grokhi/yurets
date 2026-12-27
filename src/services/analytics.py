from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import time
from pathlib import Path

import maxminddb

from src.services.audience import summarize
from src.services.database import Database
from src.services.delivery import Delivery, played_intervals
from src.settings import Settings
from src.services.traffic import known_bot


class Analytics:
    cookie_name = "yurets_listener"

    def __init__(self, settings: Settings, database: Database):
        self.settings, self.database = settings, database
        secret_path = Path(settings.data_dir) / "listener-cookie.key"
        try:
            descriptor = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "wb") as output:
                output.write(secrets.token_bytes(32))
        self._key = secret_path.read_bytes()
        if len(self._key) != 32:
            raise ValueError("Invalid listener cookie key")
        self._trusted = [ipaddress.ip_network(cidr) for cidr in settings.trusted_proxy_cidrs]
        self._geo = (
            maxminddb.open_database(settings.geoip_database)
            if settings.geoip_database and Path(settings.geoip_database).is_file()
            else None
        )
        self.delivery = Delivery(
            settings.broadcast_chunk_size * 8 / (settings.assumed_bitrate_kbps * 1000)
        )
        self.purge()

    def close(self):
        if self._geo:
            self._geo.close()

    def signed(self, visitor: str):
        signature = hmac.new(self._key, visitor.encode(), hashlib.sha256).hexdigest()
        return visitor + "." + signature

    def identify(self, cookie: str | None, stream_id: str | None = None):
        if cookie and re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{64}", cookie):
            visitor = cookie.split(".")[0]
            if hmac.compare_digest(cookie, self.signed(visitor)):
                return visitor
        if stream_id:
            # Cookies disabled: maintain continuity only within this page.
            return hmac.new(self._key, f"page:{stream_id}".encode(), hashlib.sha256).hexdigest()[
                :32
            ]
        return secrets.token_hex(16)

    def location(self, peer: str, forwarded: str = ""):
        try:
            address = ipaddress.ip_address(peer)
        except ValueError:
            return "unknown", None
        # Walk right-to-left, accepting headers only from explicitly trusted hops.
        if any(address in network for network in self._trusted):
            for hop in reversed(forwarded.split(",")):
                if not any(address in network for network in self._trusted):
                    break
                try:
                    address = ipaddress.ip_address(hop.strip())
                except ValueError:
                    break
        country = None
        if self._geo and address.is_global:
            record = self._geo.get(str(address)) or {}
            country = record.get("country", {}).get("iso_code")
        return str(address), country

    def listening(
        self,
        visitor: str,
        action: str,
        session_id: str | None,
        position: float,
        ip: str,
        country: str | None,
        *,
        stream_id: str,
        user_agent: str = "",
        now: float | None = None,
    ):
        if known_bot(user_agent):
            return None
        now = time.time() if now is None else now
        spans = self.delivery.spans((visitor, stream_id))
        with self.database.transaction() as db:
            if action == "start":
                if not spans or spans[-1][1] < now - 20:
                    return None
                # One native player per page. A new play supersedes an unreported stop.
                db.execute(
                    """UPDATE listening_sessions SET ended_at=last_seen
                       WHERE visitor_id=? AND stream_id=? AND ended_at IS NULL""",
                    (visitor, stream_id),
                )
                db.execute(
                    """INSERT INTO visitors (id, first_seen, last_seen) VALUES (?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen""",
                    (visitor, now, now),
                )
                session_id = secrets.token_hex(16)
                db.execute(
                    """INSERT INTO listening_sessions
                    (id,visitor_id,started_at,last_seen,position,ip,country,user_agent,stream_id)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        session_id,
                        visitor,
                        now,
                        now,
                        position,
                        ip,
                        country,
                        user_agent[:512],
                        stream_id,
                    ),
                )
                return session_id
            session = db.execute(
                """SELECT * FROM listening_sessions WHERE id=? AND visitor_id=?
                   AND stream_id=? AND ended_at IS NULL""",
                (session_id, visitor, stream_id),
            ).fetchone()
            if session is None:
                return None
            if now < session["last_seen"]:
                return session_id
            since = session["last_seen"]
            if session["advancing"]:
                # Small variations in HTTP latency should not subtract time on
                # every heartbeat. Carry the player's timeline across that jitter.
                previous = db.execute(
                    """SELECT end FROM playback_intervals WHERE session_id=?
                       ORDER BY start DESC LIMIT 1""",
                    (session_id,),
                ).fetchone()
                if previous and 0 <= since - previous["end"] <= 1:
                    since = previous["end"]
            credit = 0.0
            for start, end in played_intervals(spans, since, now, position - session["position"]):
                credit += end - start
                # Keep continuous playback compact instead of storing every heartbeat.
                updated = db.execute(
                    """UPDATE playback_intervals SET end=?
                       WHERE session_id=? AND end=? AND country IS ?""",
                    (end, session_id, start, country),
                ).rowcount
                if not updated:
                    db.execute(
                        "INSERT INTO playback_intervals VALUES (?,?,?,?)",
                        (session_id, start, end, country),
                    )
            db.execute(
                """UPDATE listening_sessions SET last_seen=?,position=?,seconds=seconds+?,
                          ended_at=?,advancing=?,ip=?,country=? WHERE id=?""",
                (
                    now,
                    position,
                    credit,
                    now if action == "stop" else None,
                    credit > 0,
                    ip,
                    country,
                    session_id,
                ),
            )
            db.execute("UPDATE visitors SET last_seen=? WHERE id=?", (now, visitor))
            return session_id

    def purge(self):
        now = time.time()
        self.delivery.purge(now)
        cutoff = now - self.settings.analytics_retention_days * 86400
        with self.database.transaction() as db:
            db.execute("DELETE FROM visits WHERE at < ?", (cutoff,))
            db.execute("DELETE FROM playback_intervals WHERE end < ?", (cutoff,))
            db.execute("DELETE FROM listening_sessions WHERE last_seen < ?", (cutoff,))
            db.execute(
                """DELETE FROM visitors WHERE last_seen < ?
                       AND id NOT IN (SELECT visitor_id FROM visits)
                       AND id NOT IN (SELECT visitor_id FROM listening_sessions)""",
                (cutoff,),
            )

    def summary(self, days: int, *, now: float | None = None):
        now = time.time() if now is None else now
        cutoff = (now // 86400 - days + 1) * 86400
        # Old builds recorded only accumulated seconds. Approximate their
        # placement by anchoring at last_seen, never counting the whole span.
        with self.database.transaction() as db:
            rows = db.execute(
                """SELECT s.id,s.visitor_id,s.stream_id,s.advancing,s.last_seen,s.ended_at,
                          s.ip,s.user_agent,COALESCE(o.status,'not_checked') AS status,
                          CASE WHEN s.stream_id IS NULL THEN s.country ELSE p.country END AS country,
                          COALESCE(p.start, max(s.started_at,s.last_seen-s.seconds)) AS start,
                          COALESCE(p.end,s.last_seen) AS end
                   FROM audience_sessions s
                   LEFT JOIN playback_intervals p ON p.session_id=s.id
                   LEFT JOIN listening_observations o ON o.session_id=s.id
                   WHERE s.last_seen>=? AND s.seconds>0 AND (p.end>? OR s.stream_id IS NULL)
                   ORDER BY s.visitor_id, start, end, s.id""",
                (cutoff, cutoff),
            ).fetchall()
        result = summarize(rows, cutoff, now, self.delivery.active(now))
        result["observation"]["enabled"] = bool(
            self.settings.turnstile_site_key
            and self.settings.turnstile_secret_key.get_secret_value()
        )
        return {
            **result,
            "days": days,
            "timezone": "UTC",
            "geoip_available": self._geo is not None,
            "geoip_provider": (
                "DB-IP Lite"
                if self._geo and self._geo.metadata().database_type.upper().startswith("DBIP")
                else None
            ),
            "retention_days": self.settings.analytics_retention_days,
        }
