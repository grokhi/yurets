import tempfile
import time
import unittest
from pathlib import Path

from src.services.analytics import Analytics
from src.services.database import Database
from src.settings import Settings
from src.services.traffic import known_bot


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            _env_file=None, _env_prefix="YURETS_TEST_", data_dir=self.temp.name, geoip_database=""
        )
        self.db = Database(Path(self.temp.name) / "radio.sqlite3")
        self.analytics = Analytics(self.settings, self.db)
        self.now = time.time()
        self.visitor = self.analytics.identify(None)
        self.now = int(self.now // 86400) * 86400 + 3600

    def tearDown(self):
        self.analytics.close()
        self.db.close()
        self.temp.cleanup()

    def audio(self, start, end, stream="tab", visitor=None):
        for second in range(start, end + 1):
            self.analytics.delivery.sent((visitor or self.visitor, stream), now=self.now + second)

    def event(
        self,
        action,
        session=None,
        position=0,
        elapsed=0,
        visitor=None,
        *,
        stream="tab",
        ip="8.8.8.8",
        country="US",
        agent="Safari",
    ):
        return self.analytics.listening(
            visitor or self.visitor,
            action,
            session,
            position,
            ip,
            country,
            stream_id=stream,
            user_agent=agent,
            now=self.now + elapsed,
        )

    def summary(self, elapsed=0):
        return self.analytics.summary(30, now=self.now + elapsed)

    def test_no_stream_or_no_progress_is_not_a_listener(self):
        self.assertIsNone(self.event("start"))
        self.audio(0, 1)
        self.assertIsNone(self.event("start", stream="other"))
        self.assertIsNone(self.event("start", visitor="other"))
        self.assertIsNone(self.event("start", agent="Googlebot/2.1"))
        session = self.event("start")
        self.assertIsNotNone(session)
        self.event("heartbeat", session, 0, 1)
        result = self.summary(1)
        self.assertNotIn("visits", result)
        for key in ("listeners", "daily", "countries", "details"):
            self.assertEqual(result[key], [])
        self.assertFalse(any(result["totals"].values()))
        self.assertEqual(result["observation"]["counts"], {})

    def test_historical_listening_survives_and_known_bots_are_filtered(self):
        with self.db.transaction() as db:
            for visitor, agent in [("person", "Mozilla"), ("robot", "Googlebot/2.1")]:
                db.execute("INSERT INTO visitors VALUES (?,?,?,0)", (visitor, self.now, self.now))
                db.execute(
                    "INSERT INTO visits(visitor_id,at,ip,user_agent) VALUES (?,?,'ip',?)",
                    (visitor, self.now, agent),
                )
                db.execute(
                    """INSERT INTO listening_sessions
                    (id,visitor_id,started_at,last_seen,position,seconds,ip,country)
                    VALUES (?,?,?,?,20,15,'ip','DE')""",
                    (visitor, visitor, self.now - 100, self.now),
                )
        result = self.summary()
        self.assertEqual(result["totals"]["listening_seconds"], 15)
        self.assertEqual(result["listeners"][0]["visitor_id"], "person")
        self.assertEqual(
            result["countries"], [{"country": "DE", "listeners": 1, "listening_seconds": 15}]
        )
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM listening_sessions").fetchone()[0], 2)

    def test_scanners_observed_on_site_are_excluded_without_blocking_real_browsers(self):
        for agent in [
            "Mozilla/5.0 (compatible; Infrawatch/1.0)",
            "Mozilla/5.0 (compatible; CensysInspect/1.1)",
            "Mozilla/5.0 (compatible; CyberConvoyScout/1.0)",
            "Mozilla/5.0 zgrab/0.x",
            "Googlebot/2.1",
            "curl/8.0",
        ]:
            self.assertTrue(known_bot(agent), agent)
        for agent in [
            "",
            "WhatsApp/2.0",
            "Mozilla/5.0 HeadlessChrome/156.0",
            "Mozilla/5.0 (Android; Spider) Chrome/156.0",
            "Mozilla/5.0 (Linux; Android 10; CUBOT) Chrome/156.0 Mobile Safari/537.36",
            "Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 Safari/604.1",
            "Mozilla/5.0 (Macintosh) Claude/4.29.0 Chrome/152.0 Safari/537.36",
        ]:
            self.assertFalse(known_bot(agent), agent)

    def test_existing_database_can_be_migrated_without_losing_history(self):
        import sqlite3

        legacy_path = Path(self.temp.name) / "legacy.sqlite3"
        with sqlite3.connect(legacy_path) as db:
            db.executescript("""
                CREATE TABLE visitors (id TEXT PRIMARY KEY, first_seen REAL NOT NULL,
                    last_seen REAL NOT NULL, credited_until REAL NOT NULL DEFAULT 0);
                CREATE TABLE visits (id INTEGER PRIMARY KEY, visitor_id TEXT NOT NULL,
                    at REAL NOT NULL, ip TEXT NOT NULL, country TEXT, user_agent TEXT NOT NULL);
                CREATE TABLE listening_sessions (id TEXT PRIMARY KEY, visitor_id TEXT NOT NULL,
                    started_at REAL NOT NULL, last_seen REAL NOT NULL, ended_at REAL,
                    position REAL NOT NULL, seconds REAL NOT NULL DEFAULT 0, ip TEXT NOT NULL, country TEXT);
                INSERT INTO visitors VALUES ('old', 1, 1, 0);
                INSERT INTO visits VALUES (1, 'old', 1, '8.8.8.8', 'US', 'Safari');
            """)
        migrated = Database(legacy_path)
        try:
            with migrated.transaction() as db:
                self.assertEqual(
                    db.execute("SELECT traffic_state FROM visits").fetchone()[0], "legacy"
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM audience_visits").fetchone()[0], 1
                )
        finally:
            migrated.close()

    def test_short_playback_and_stop_is_final(self):
        self.audio(0, 10)
        session = self.event("start")
        self.event("heartbeat", session, 2, 2)
        self.assertEqual(self.summary(2)["totals"]["listening_now"], 1)
        self.event("heartbeat", session, 2, 6)
        self.assertEqual(self.summary(6)["totals"]["listening_now"], 0)
        self.event("stop", session, 2.5, 7)
        self.assertIsNone(self.event("heartbeat", session, 10, 10))
        totals = self.summary(10)["totals"]
        self.assertEqual(totals["listening_seconds"], 2.5)
        self.assertEqual(totals["sessions_over_minute"], 0)
        self.assertEqual(totals["listening_now"], 0)

    def test_background_playback_requires_delivery_and_progress(self):
        self.audio(0, 10)
        session = self.event("start")
        self.event("heartbeat", session, 10, 10)
        self.audio(11, 310)
        self.assertEqual(self.summary(310)["totals"]["listening_now"], 1)
        self.event("heartbeat", session, 310, 310)
        self.assertEqual(self.summary(310)["totals"]["listening_seconds"], 310)
        self.assertEqual(self.summary(350)["totals"]["listening_now"], 0)
        self.audio(400, 410)
        self.event("stop", session, 410, 410)
        totals = self.summary(410)["totals"]
        self.assertEqual(totals["listening_seconds"], 320)
        self.assertEqual(totals["sessions"], 2)

    def test_vpn_change_and_reconnect_exclude_gap_but_keep_one_session(self):
        self.audio(0, 30)
        first = self.event("start")
        self.event("stop", first, 30, 30)
        self.audio(90, 120)
        second = self.event("start", elapsed=90, country="JP")
        self.event("heartbeat", second, 20, 110, ip="1.1.1.1", country="JP")
        self.event("stop", second, 30, 120, ip="1.0.0.1", country="DE")
        data = self.summary(120)
        self.assertEqual(data["totals"]["listeners"], 1)
        self.assertEqual(data["totals"]["sessions"], 1)
        self.assertEqual(data["totals"]["sessions_over_minute"], 1)
        self.assertEqual(data["totals"]["median_seconds"], 60)
        self.assertEqual(data["listeners"][0]["country"], "DE")
        self.assertEqual([c["listening_seconds"] for c in data["countries"]], [30, 20, 10])

    def test_midnight_clipping_and_return_rate(self):
        self.now -= 3610
        self.audio(0, 30)
        a = self.event("start")
        self.event("stop", a, 30, 30)
        self.audio(15, 25, visitor="b")
        b = self.event("start", elapsed=15, visitor="b")
        self.event("stop", b, 10, 25, visitor="b")
        data = self.summary(30)
        self.assertEqual([d["listeners"] for d in data["daily"]], [2, 1])
        self.assertEqual([d["listening_seconds"] for d in data["daily"]], [30, 10])
        self.assertEqual(data["totals"]["median_seconds"], 20)
        self.assertEqual(data["totals"]["returning_percent"], 50)
        today = self.analytics.summary(1, now=self.now + 30)
        self.assertEqual(today["totals"]["listening_seconds"], 30)
        self.assertEqual(today["totals"]["returning_listeners"], 0)

    def test_stalled_and_delayed_heartbeats_do_not_invent_time(self):
        self.audio(0, 15)
        session = self.event("start")
        self.event("heartbeat", session, position=0, elapsed=15)
        self.assertEqual(self.summary(15)["totals"]["listening_seconds"], 0)
        self.event("heartbeat", session, position=1000, elapsed=1000)
        self.assertLessEqual(self.summary(1000)["totals"]["listening_seconds"], 20)

    def test_latency_variations_do_not_erode_each_minute(self):
        self.audio(0, 60)
        session = self.event("start")
        for i in range(10, 60, 10):
            self.event("heartbeat", session, i, i + (i % 20) / 20)
        self.event("stop", session, 60, 60)
        self.assertEqual(self.summary(60)["totals"]["listening_seconds"], 60)

    def test_reopened_stream_does_not_revive_abandoned_session(self):
        self.audio(0, 10)
        session = self.event("start")
        self.event("heartbeat", session, 10, 10)
        self.audio(90, 95)
        self.assertEqual(self.summary(95)["totals"]["listening_now"], 0)

    def test_overlapping_tabs_reporting_out_of_order(self):
        self.audio(0, 120)
        self.audio(40, 150, stream="second")
        a = self.event("start")
        b = self.event("start", elapsed=40, stream="second")
        self.event("heartbeat", b, 40, 80, stream="second")
        self.event("stop", a, 120, 120)
        self.event("stop", b, 110, 150, stream="second")
        data = self.summary(150)
        self.assertEqual(data["totals"]["listening_seconds"], 150)
        self.assertEqual(data["totals"]["sessions"], 1)
        self.assertEqual(data["daily"][0]["listening_seconds"], 150)
        self.assertEqual(data["countries"][0]["listening_seconds"], 150)

    def test_cookie_is_signed_and_persists_across_restart(self):
        cookie = self.analytics.signed(self.visitor)
        self.assertEqual(self.analytics.identify(cookie), self.visitor)
        self.assertNotEqual(
            self.analytics.identify(cookie[:-1] + ("a" if cookie[-1] != "a" else "b")), self.visitor
        )
        restored = Analytics(self.settings, self.db)
        self.assertEqual(restored.identify(cookie), self.visitor)
        restored.close()

    def test_untrusted_forwarded_ip_is_ignored(self):
        self.assertEqual(self.analytics.location("192.0.2.3", "8.8.8.8"), ("192.0.2.3", None))
        configured = Analytics(
            self.settings.model_copy(update={"trusted_proxy_cidrs": ["127.0.0.0/8"]}), self.db
        )
        self.assertEqual(configured.location("127.0.0.1", "1.1.1.1, 8.8.8.8"), ("8.8.8.8", None))
        configured.close()

    def test_sessions_are_bound_to_visitor(self):
        self.audio(0, 10)
        session = self.event("start")
        other = self.analytics.identify(None)
        self.assertIsNone(self.event("heartbeat", session, 10, 10, visitor=other))
        self.assertEqual(self.summary(10)["totals"]["listening_seconds"], 0)

    def test_retention_removes_old_records(self):
        self.now -= 100 * 86400
        self.audio(0, 10)
        self.event("stop", self.event("start"), 10, 10)
        self.analytics.purge()
        with self.db.transaction() as db:
            for table in ("visitors", "listening_sessions", "playback_intervals"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
