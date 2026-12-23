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
    r"https?://(?:[a-z0-9-]+\.)*warcraftlogs\.com/reports/([A-Za-z0-9]{10,24})(?:[/?#\s>]|$)",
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


CORE_ENCHANT_SLOTS = (0, 2, 4, 6, 7, 8, 9, 14, 15)  # Head, Shoulder, Chest, Legs, Feet, Wrist, Hands, Back, MainHand


def summarize_report(audit_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Build a rich audit summary dictionary from a /api/audit JSON response."""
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
            "boss_encounters": [],
            "player_count": 0,
            "event_count": 0,
            "duration_ms": 0,
            "boss_duration_ms": 0,
            "raid_span_ms": 0,
            "total_deaths": 0,
            "top_deaths": [],
            "interrupt_count": 0,
            "battle_res_count": 0,
            "missing_enchant_total": 0,
            "players_missing_enchants": 0,
            "top_missing_enchants": [],
            "checked_gear_players": 0,
        }

    fights = report.get("fights") or []
    actors = (report.get("masterData") or {}).get("actors") or []
    events = (report.get("events") or {}).get("data") or []

    actor_names: Dict[int, str] = {}
    player_actor_ids = set()
    for actor in actors:
        if not isinstance(actor, dict):
            continue
        aid = actor.get("id")
        if aid is None:
            continue
        actor_names[aid] = actor.get("name") or f"Player #{aid}"
        if actor.get("type") == "Player":
            player_actor_ids.add(aid)

    boss_kills = 0
    boss_wipes = 0
    killed_bosses: List[str] = []
    killed_seen = set()
    boss_map: Dict[str, Dict[str, Any]] = {}
    boss_windows: List[Tuple[int, int]] = []
    duration_ms = 0
    boss_duration_ms = 0
    min_start: Optional[int] = None
    max_end: Optional[int] = None

    for fight in fights:
        if not isinstance(fight, dict):
            continue
        start = fight.get("startTime") or 0
        end = fight.get("endTime") or 0
        fight_dur = max(0, end - start) if end > start else 0
        duration_ms += fight_dur

        if end > start:
            min_start = start if min_start is None else min(min_start, start)
            max_end = end if max_end is None else max(max_end, end)

        encounter_id = fight.get("encounterID") or 0
        if encounter_id:
            boss_duration_ms += fight_dur
            if end > start:
                boss_windows.append((start, end))
            boss_name = fight.get("name") or f"Encounter {encounter_id}"
            entry = boss_map.setdefault(
                boss_name,
                {"name": boss_name, "killed": False, "kills": 0, "wipes": 0, "kill_ms": None},
            )
            if fight.get("kill"):
                boss_kills += 1
                entry["killed"] = True
                entry["kills"] += 1
                if fight_dur > 0:
                    entry["kill_ms"] = (
                        fight_dur
                        if entry["kill_ms"] is None
                        else min(entry["kill_ms"], fight_dur)
                    )
                if boss_name not in killed_seen:
                    killed_seen.add(boss_name)
                    killed_bosses.append(boss_name)
            else:
                boss_wipes += 1
                entry["wipes"] += 1

    raid_span_ms = (max_end - min_start) if (min_start is not None and max_end is not None and max_end > min_start) else 0
    boss_encounters = list(boss_map.values())

    combatant_ids = {
        ev.get("sourceID")
        for ev in events
        if isinstance(ev, dict) and ev.get("type") == "combatantinfo" and ev.get("sourceID") is not None
    }
    raid_player_ids = combatant_ids if combatant_ids else player_actor_ids
    player_count = len(raid_player_ids)

    def _in_boss_window(ts: int) -> bool:
        if not boss_windows:
            return True
        return any(s <= ts <= e for s, e in boss_windows)

    death_counts: Dict[str, int] = {}
    total_deaths = 0
    interrupt_count = 0
    battle_res_count = 0
    missing_enchants_by_player: Dict[str, int] = {}
    inspected_players = set()

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        ts = ev.get("timestamp") or 0

        if ev_type == "death":
            tid = ev.get("targetID")
            if tid in raid_player_ids and _in_boss_window(ts):
                total_deaths += 1
                pname = actor_names.get(tid, f"Player #{tid}")
                death_counts[pname] = death_counts.get(pname, 0) + 1
        elif ev_type == "interrupt":
            sid = ev.get("sourceID")
            if sid in raid_player_ids:
                interrupt_count += 1
        elif ev_type == "resurrect":
            sid = ev.get("sourceID")
            if sid in raid_player_ids:
                battle_res_count += 1
        elif ev_type == "combatantinfo":
            sid = ev.get("sourceID")
            gear = ev.get("gear")
            if sid in raid_player_ids and sid not in inspected_players and isinstance(gear, list) and gear:
                inspected_players.add(sid)
                missing = 0
                for slot_idx in CORE_ENCHANT_SLOTS:
                    if slot_idx >= len(gear):
                        continue
                    item = gear[slot_idx]
                    if not isinstance(item, dict) or not item.get("id"):
                        continue
                    perm_ench = item.get("permanentEnchant") or item.get("enchant") or 0
                    if not perm_ench:
                        missing += 1
                if missing > 0:
                    pname = actor_names.get(sid, f"Player #{sid}")
                    missing_enchants_by_player[pname] = missing

    top_deaths = sorted(death_counts.items(), key=lambda x: (-x[1], x[0].lower()))[:3]
    top_missing_enchants = sorted(
        missing_enchants_by_player.items(),
        key=lambda x: (-x[1], x[0].lower()),
    )[:3]
    missing_enchant_total = sum(missing_enchants_by_player.values())

    zone_obj = report.get("zone") or {}
    zone_name = zone_obj.get("name") if isinstance(zone_obj, dict) else str(zone_obj)

    return {
        "title": report.get("title") or "Untitled Report",
        "zone": zone_name or "Unknown Zone",
        "boss_kills": boss_kills,
        "boss_wipes": boss_wipes,
        "killed_bosses": killed_bosses,
        "boss_encounters": boss_encounters,
        "player_count": player_count,
        "event_count": len(events),
        "duration_ms": duration_ms,
        "boss_duration_ms": boss_duration_ms,
        "raid_span_ms": raid_span_ms,
        "total_deaths": total_deaths,
        "top_deaths": top_deaths,
        "interrupt_count": interrupt_count,
        "battle_res_count": battle_res_count,
        "missing_enchant_total": missing_enchant_total,
        "players_missing_enchants": len(missing_enchants_by_player),
        "top_missing_enchants": top_missing_enchants,
        "checked_gear_players": len(inspected_players),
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


async def upload_combat_log(
    session: "aiohttp.ClientSession",
    internal_web_url: str,
    file_bytes: bytes,
    filename: str,
    timeout_sec: int = 180,
) -> Tuple[str, Dict[str, Any]]:
    """Upload a raw WoWCombatLog .txt or .zip file to forever-web POST /api/upload-log."""
    if aiohttp is None:
        raise RuntimeError("aiohttp is required to upload combat logs.")

    from urllib.parse import quote

    url = f"{internal_web_url.rstrip('/')}/api/upload-log"
    headers = {
        "Content-Type": "application/octet-stream",
        "X-Filename": quote(filename or "WoWCombatLog.txt"),
    }
    timeout = aiohttp.ClientTimeout(total=timeout_sec)

    async with session.post(url, data=file_bytes, headers=headers, timeout=timeout) as resp:
        try:
            payload = await resp.json(content_type=None)
        except Exception as exc:
            raise RuntimeError(f"Invalid response from analyzer backend (HTTP {resp.status})") from exc

        if resp.status >= 400 or payload.get("error"):
            err_msg = payload.get("error") or f"HTTP {resp.status}"
            raise RuntimeError(str(err_msg))

        log_id = payload.get("logId")
        if not log_id:
            raise RuntimeError("Upload succeeded but server did not return a logId.")

        return str(log_id), summarize_report(payload)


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
