# bot/wcl_watcher.py
# Warcraft Logs guild polling, report parsing, SQLite state tracking, and web cache pre-warming.

import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import aiohttp
except ImportError:  # Allows stdlib-only local tests for helpers and SQLite state
    aiohttp = None


WCL_URL_RE = re.compile(
    r"https?://(?:www\.|classic\.|fresh\.|sod\.|vanilla\.)?warcraftlogs\.com/reports/([A-Za-z0-9]{10,24})(?:[/?#\s]|$)",
    re.IGNORECASE,
)
BARE_CODE_RE = re.compile(r"^[A-Za-z0-9]{10,24}$")


def extract_log_id(text: str, allow_bare: bool = True) -> Optional[str]:
    """Extract a Warcraft Logs report code (or 'demo') from a URL or raw report ID."""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.lower() == "demo":
        return "demo"

    match = WCL_URL_RE.search(cleaned)
    if match:
        return match.group(1)

    if allow_bare and BARE_CODE_RE.match(cleaned):
        return cleaned

    return None


def extract_log_ids_from_message(text: str) -> List[str]:
    """Extract unique Warcraft Logs report codes strictly from full WCL URLs in a message."""
    if not text:
        return []
    seen = set()
    codes: List[str] = []
    for match in WCL_URL_RE.finditer(text):
        code = match.group(1)
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def summarize_report(audit_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Build a compact summary dictionary from a /api/audit JSON response."""
    report = (
        audit_payload.get("data", {})
        .get("reportData", {})
        .get("report")
    )
    if not isinstance(report, dict):
        return {
            "title": "Unknown Report",
            "zone": "Unknown Zone",
            "boss_kills": 0,
            "boss_wipes": 0,
            "killed_bosses": [],
            "player_count": 0,
            "event_count": 0,
            "duration_ms": 0,
        }

    fights = report.get("fights") or []
    actors = (report.get("masterData") or {}).get("actors") or []
    events = (report.get("events") or {}).get("data") or []

    boss_kills = 0
    boss_wipes = 0
    killed_bosses: List[str] = []
    killed_seen = set()
    duration_ms = 0

    for fight in fights:
        if not isinstance(fight, dict):
            continue
        start = fight.get("startTime") or 0
        end = fight.get("endTime") or 0
        if end > start:
            duration_ms += end - start

        encounter_id = fight.get("encounterID") or 0
        if encounter_id:
            if fight.get("kill"):
                boss_kills += 1
                boss_name = fight.get("name") or f"Encounter {encounter_id}"
                if boss_name not in killed_seen:
                    killed_seen.add(boss_name)
                    killed_bosses.append(boss_name)
            else:
                boss_wipes += 1

    combatant_ids = {
        ev.get("sourceID")
        for ev in events
        if isinstance(ev, dict) and ev.get("type") == "combatantinfo" and ev.get("sourceID") is not None
    }
    if combatant_ids:
        player_count = len(combatant_ids)
    else:
        player_count = sum(
            1 for a in actors if isinstance(a, dict) and a.get("type") == "Player"
        )

    zone_obj = report.get("zone") or {}
    zone_name = zone_obj.get("name") if isinstance(zone_obj, dict) else str(zone_obj)

    return {
        "title": report.get("title") or "Untitled Report",
        "zone": zone_name or "Unknown Zone",
        "boss_kills": boss_kills,
        "boss_wipes": boss_wipes,
        "killed_bosses": killed_bosses,
        "player_count": player_count,
        "event_count": len(events),
        "duration_ms": duration_ms,
    }


def _connect_bot_db(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.row_factory = sqlite3.Row
    return conn


def init_bot_db(db_path: str) -> None:
    """Create bot state tables and enable WAL mode."""
    conn = _connect_bot_db(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_seen_reports (
                report_code TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                zone_name TEXT DEFAULT '',
                start_time INTEGER DEFAULT 0,
                seen_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                posted INTEGER DEFAULT 0
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def is_report_seen(db_path: str, code: str) -> bool:
    conn = _connect_bot_db(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM bot_seen_reports WHERE report_code = ?",
            (code,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def mark_report_seen(
    db_path: str,
    code: str,
    title: str = "",
    zone_name: str = "",
    start_time: int = 0,
    posted: int = 1,
) -> None:
    conn = _connect_bot_db(db_path)
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO bot_seen_reports
            (report_code, title, zone_name, start_time, posted)
            VALUES (?, ?, ?, ?, ?)
            """,
            (code, title, zone_name, int(start_time or 0), int(bool(posted))),
        )
        conn.commit()
    finally:
        conn.close()


def count_seen_reports(db_path: str) -> int:
    conn = _connect_bot_db(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM bot_seen_reports").fetchone()
        return int(row["cnt"]) if row else 0
    finally:
        conn.close()


def get_recent_seen_reports(db_path: str, limit: int = 5) -> List[Dict[str, Any]]:
    conn = _connect_bot_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT report_code, title, zone_name, start_time, seen_at, posted
            FROM bot_seen_reports
            ORDER BY start_time DESC, seen_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


class WCLClient:
    """Async Warcraft Logs v2 GraphQL client for guild report polling."""

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        api_base: str = "https://www.warcraftlogs.com",
        guild_id: Optional[int] = None,
        guild_name: Optional[str] = None,
        server_slug: Optional[str] = None,
        server_region: Optional[str] = None,
    ) -> None:
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.api_base = api_base.rstrip("/")
        self.guild_id = guild_id
        self.guild_name = (guild_name or "").strip()
        self.server_slug = (server_slug or "").strip()
        self.server_region = (server_region or "").strip()
        self._access_token: Optional[str] = None
        self._expires_at: float = 0.0

    def has_credentials(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def has_guild_target(self) -> bool:
        if self.guild_id is not None:
            return True
        return bool(self.guild_name and self.server_slug and self.server_region)

    def is_configured(self) -> bool:
        return self.has_credentials() and self.has_guild_target()

    def describe_target(self) -> str:
        if self.guild_id is not None:
            return f"Guild ID {self.guild_id}"
        if self.guild_name and self.server_slug and self.server_region:
            return f"{self.guild_name} ({self.server_slug}-{self.server_region.upper()})"
        return "Not configured"

    async def get_token(self, session: "aiohttp.ClientSession") -> str:
        if aiohttp is None:
            raise RuntimeError("aiohttp is required for WCL API requests.")

        now = time.time()
        if self._access_token and self._expires_at > now + 60:
            return self._access_token

        token_url = f"{self.api_base}/oauth/token"
        data = {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        headers = {"User-Agent": "WoW-Forever-Log-Analyzer-Bot/1.0"}

        async with session.post(token_url, data=data, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"WCL OAuth failed (HTTP {resp.status}): {text[:200]}")
            payload = await resp.json()
            token = payload.get("access_token")
            if not token:
                raise RuntimeError("WCL OAuth response missing access_token")
            self._access_token = token
            self._expires_at = now + int(payload.get("expires_in", 3600))
            return token

    async def fetch_recent_guild_reports(
        self,
        session: "aiohttp.ClientSession",
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        if aiohttp is None:
            raise RuntimeError("aiohttp is required for WCL API requests.")
        if not self.is_configured():
            raise RuntimeError("WCL watcher credentials or guild target are not configured.")

        token = await self.get_token(session)
        api_url = f"{self.api_base}/api/v2/client"

        if self.guild_id is not None:
            query = """
            query($guildID: Int!, $limit: Int!) {
              reportData {
                reports(guildID: $guildID, limit: $limit) {
                  data {
                    code
                    title
                    startTime
                    endTime
                    zone { id name }
                    owner { name }
                  }
                }
              }
            }
            """
            variables = {"guildID": int(self.guild_id), "limit": int(limit)}
        else:
            query = """
            query($guildName: String!, $guildServerSlug: String!, $guildServerRegion: String!, $limit: Int!) {
              reportData {
                reports(
                  guildName: $guildName,
                  guildServerSlug: $guildServerSlug,
                  guildServerRegion: $guildServerRegion,
                  limit: $limit
                ) {
                  data {
                    code
                    title
                    startTime
                    endTime
                    zone { id name }
                    owner { name }
                  }
                }
              }
            }
            """
            variables = {
                "guildName": self.guild_name,
                "guildServerSlug": self.server_slug,
                "guildServerRegion": self.server_region,
                "limit": int(limit),
            }

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "WoW-Forever-Log-Analyzer-Bot/1.0",
        }

        async with session.post(
            api_url,
            json={"query": query, "variables": variables},
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"WCL GraphQL failed (HTTP {resp.status}): {text[:200]}")
            payload = await resp.json()

        if payload.get("errors"):
            raise RuntimeError(payload["errors"][0].get("message", "WCL GraphQL error"))

        reports = (
            payload.get("data", {})
            .get("reportData", {})
            .get("reports", {})
            .get("data", [])
        )
        return reports if isinstance(reports, list) else []


async def prewarm_report(
    session: "aiohttp.ClientSession",
    internal_web_url: str,
    log_id: str,
    bypass_cache: bool = False,
    timeout_sec: int = 120,
) -> Dict[str, Any]:
    """Call forever-web POST /api/audit to populate its SQLite cache and return a report summary."""
    if aiohttp is None:
        raise RuntimeError("aiohttp is required to pre-warm reports.")

    url = f"{internal_web_url.rstrip('/')}/api/audit"
    body = {"logId": log_id, "bypassCache": bool(bypass_cache)}
    timeout = aiohttp.ClientTimeout(total=timeout_sec)

    async with session.post(url, json=body, timeout=timeout) as resp:
        try:
            payload = await resp.json(content_type=None)
        except Exception as exc:
            raise RuntimeError(f"Invalid response from analyzer backend (HTTP {resp.status})") from exc

        if resp.status >= 400 or payload.get("error"):
            err_msg = payload.get("error") or f"HTTP {resp.status}"
            raise RuntimeError(str(err_msg))

        if payload.get("errors"):
            raise RuntimeError(payload["errors"][0].get("message", "Unknown report error"))

        report = payload.get("data", {}).get("reportData", {}).get("report")
        if not report:
            raise RuntimeError("Report not found, is private, or returned empty data.")

        return summarize_report(payload)


async def poll_new_reports(
    session: "aiohttp.ClientSession",
    wcl_client: WCLClient,
    db_path: str,
    seed_existing: bool = True,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Fetch recent guild reports and return unseen reports ordered oldest-first.

    On the very first run (empty DB) when seed_existing=True, records current reports
    as seen with posted=0 and returns ([], True) to avoid spamming historical logs.
    """
    init_bot_db(db_path)
    reports = await wcl_client.fetch_recent_guild_reports(session, limit=10)
    if not reports:
        return [], False

    if seed_existing and count_seen_reports(db_path) == 0:
        for rep in reports:
            code = rep.get("code")
            if not code:
                continue
            zone_obj = rep.get("zone") or {}
            zone_name = zone_obj.get("name", "") if isinstance(zone_obj, dict) else ""
            mark_report_seen(
                db_path,
                code=code,
                title=rep.get("title") or "",
                zone_name=zone_name,
                start_time=int(rep.get("startTime") or 0),
                posted=0,
            )
        return [], True

    unseen = [rep for rep in reports if rep.get("code") and not is_report_seen(db_path, rep["code"])]
    unseen.sort(key=lambda r: int(r.get("startTime") or 0))
    return unseen, False
