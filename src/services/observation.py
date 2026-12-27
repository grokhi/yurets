"""Optional Turnstile observation. Results never change audience eligibility."""

import asyncio
import time

import httpx


class Observation:
    action = "audience_observe"

    def __init__(self, settings, database, client=None):
        self.settings, self.database = settings, database
        self.enabled = bool(
            settings.turnstile_site_key and settings.turnstile_secret_key.get_secret_value()
        )
        self.client = client or httpx.AsyncClient(timeout=6, follow_redirects=False)
        self._slots = asyncio.Semaphore(4)

    async def close(self):
        await self.client.aclose()

    async def record(self, session_id, response_token):
        if not self.enabled:
            return "disabled"
        with self.database.transaction() as db:
            if not db.execute(
                "SELECT 1 FROM listening_sessions WHERE id=?", (session_id,)
            ).fetchone():
                return None
            # One provider request per playback session; duplicate callbacks cannot replay tokens.
            inserted = db.execute(
                "INSERT OR IGNORE INTO listening_observations(session_id,status,at) VALUES (?, 'pending', ?)",
                (session_id, time.time()),
            ).rowcount
            if not inserted:
                return db.execute(
                    "SELECT status FROM listening_observations WHERE session_id=?", (session_id,)
                ).fetchone()[0]
        status, reason = "unavailable", "browser_unavailable"
        if response_token:
            acquired = False
            try:
                await asyncio.wait_for(self._slots.acquire(), timeout=0.2)
                acquired = True
                result = await self.client.post(
                    "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                    json={
                        "secret": self.settings.turnstile_secret_key.get_secret_value(),
                        "response": response_token,
                    },
                )
                result.raise_for_status()
                data = result.json()
                if data.get("success") is True:
                    if (
                        data.get("hostname") in self.settings.turnstile_hostnames
                        and data.get("action") == self.action
                        and data.get("cdata") == session_id
                    ):
                        status, reason = "passed", "verified"
                    else:
                        status, reason = "not_passed", "context_mismatch"
                elif "invalid-input-response" in data.get("error-codes", []):
                    status, reason = "not_passed", "invalid_response"
                else:
                    status, reason = "unavailable", "verification_unavailable"
            except (httpx.HTTPError, ValueError, TypeError, AttributeError, asyncio.TimeoutError):
                status, reason = "unavailable", "service_unavailable"
            finally:
                if acquired:
                    self._slots.release()
        with self.database.transaction() as db:
            db.execute(
                "UPDATE listening_observations SET status=?,reason=? WHERE session_id=?",
                (status, reason, session_id),
            )
        return status
