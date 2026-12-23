# server.py
# Local Python HTTP server for WoW Forever Log Analyzer
# Compatible with Windows and executable with standard library (sqlite3 + urllib + http.server)

import os
import re
import sys
import json
import time
import sqlite3
import tempfile
import threading
import urllib.request
import urllib.parse
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

import combatlog_parser

PORT = int(os.environ.get("PORT", 3000))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "250")) * 1024 * 1024
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, 'public')
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, 'forever.sqlite'))
ICONS_DIR = os.environ.get("ICONS_DIR", os.path.join(PUBLIC_DIR, 'assets', 'icons'))

os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
os.makedirs(ICONS_DIR, exist_ok=True)

# Load environment variables from .env file if present
ENV_PATH = os.path.join(BASE_DIR, '.env')
if os.path.exists(ENV_PATH):
    try:
        with open(ENV_PATH, 'r', encoding='utf-8') as ef:
            for line in ef:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    k = k.strip()
                    v = v.strip().strip('"\'')
                    if k and k not in os.environ:
                        os.environ[k] = v
    except Exception as e:
        print(f"[Server] Note: could not load .env: {e}")

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.row_factory = sqlite3.Row
    return conn

def ensure_db_initialized():
    """Ensure SQLite database directory, schema, seed data, and WAL mode are ready."""
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    needs_seed = not os.path.exists(DB_PATH)
    if not needs_seed:
        try:
            conn = get_db()
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='classes'"
            ).fetchone()
            conn.close()
            if not row:
                needs_seed = True
        except Exception:
            needs_seed = True

    if needs_seed:
        seed_script = os.path.join(BASE_DIR, 'database', 'seed.py')
        if os.path.exists(seed_script):
            import runpy
            runpy.run_path(seed_script, run_name='__main__')

    try:
        conn = get_db()
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.close()
    except Exception as e:
        print(f"[Server] Note: could not enable WAL mode: {e}")

# ── WCL GRAPHQL ENGINE & CACHE ──────────────────────────────────────────────

_token_cache = {
    "access_token": None,
    "expires_at": 0
}

def get_wcl_filter_spell_ids():
    """Queries abilities and in-combat consumables from SQLite to build compact WCL filter chunks."""
    conn = get_db()
    ability_rows = conn.execute('SELECT spell_id FROM abilities WHERE tracking_enabled = 1').fetchall()
    consumable_rows = conn.execute('SELECT item_id as spell_id FROM items_consumables WHERE is_in_combat = 1').fetchall()
    conn.close()

    ids = set()
    for r in ability_rows:
        if r['spell_id']: ids.add(int(r['spell_id']))
    for r in consumable_rows:
        if r['spell_id']: ids.add(int(r['spell_id']))

    # Special IDs for resurrections, explosives, and fixed combat mechanics (Classic 60 & Forever)
    special_ids = [
        # Resurrections & Externals
        20608, 20707, 20739, 20742, 20747, 20748, 20749, 20750, 20758, 20762, 20765,
        20484, 21849, 21850,
        # Classic 60 & Forever Engineering Explosives
        13241,  # Goblin Sapper Charge
        23063,  # Dense Dynamite
        23000,  # Ez-Thro Dynamite II
        19769,  # Thorium Grenade
        19784,  # Dark Iron Bomb
        19821,  # Arcane Bomb
        4054,   # Rough Dynamite
        4064,   # Rough Copper Bomb
        4068,   # Iron Grenade
        1269282,  # SAF-T Clever Dynamite
        1317268,  # Holy Hand Grenade
        1269270,  # EZ-Thro Grenade
        # Classic 60 & Forever Combat Potions & Runes
        3169,   # Limited Invulnerability Potion
        6615,   # Free Action Potion
        11359,  # Restorative Potion
        24364,  # Living Action Potion
        27869,  # Dark Rune
        16666,  # Demonic Rune
        17528,  # Mighty Rage Potion
        17531,  # Major Mana Potion
        17534,  # Major Healing Potion
        17540,  # Greater Stoneshield Potion
        1252554,  # Dragonfire Potion
        1251932,  # Major Spellblasting Potion
        1251940,  # Major Frenzy Potion
        1231578,  # Major Discolored Healing Potion
        1251946,  # Greater Mender's Potion
        1252558,  # Potion of Elemental Purging
    ]
    for s_id in special_ids:
        ids.add(s_id)

    return sorted(ids)

def get_wcl_token(client_id, client_secret):
    """Obtains or returns cached OAuth2 access token for Warcraft Logs v2 API."""
    now = time.time()
    if _token_cache["access_token"] and _token_cache["expires_at"] > now + 60:
        return _token_cache["access_token"]

    token_url = "https://www.warcraftlogs.com/oauth/token"
    payload = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret
    }).encode("utf-8")

    req = urllib.request.Request(token_url, data=payload, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "WoW-Forever-Log-Analyzer/3.1"
    })

    with urllib.request.urlopen(req, timeout=10) as resp:
        if resp.status != 200:
            raise Exception(f"WCL OAuth token request failed with status {resp.status}")
        data = json.loads(resp.read().decode("utf-8"))
        token = data.get("access_token")
        expires_in = data.get("expires_in", 3600)
        _token_cache["access_token"] = token
        _token_cache["expires_at"] = now + expires_in
        return token

def execute_wcl_graphql(token, query_str):
    """Executes a GraphQL query against Warcraft Logs v2 API."""
    api_url = "https://www.warcraftlogs.com/api/v2/client"
    body = json.dumps({"query": query_str}).encode("utf-8")

    req = urllib.request.Request(api_url, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "WoW-Forever-Log-Analyzer/3.1"
    })

    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if "errors" in data and data["errors"]:
            raise Exception(data["errors"][0].get("message", "WCL GraphQL Error"))
        return data

# ── REQUEST HANDLER ──────────────────────────────────────────────────────────

class ForeverHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PUBLIC_DIR, **kwargs)

    def end_headers(self):
        path = urllib.parse.urlparse(self.path).path.lower()
        if path == '/' or path.startswith('/report/') or path.endswith(('.js', '.css', '.html')):
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Expires', '0')
        super().end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # 0. Health Check
        if path == '/health':
            try:
                conn = get_db()
                conn.execute('SELECT 1').fetchone()
                conn.close()
                self.send_json_response({"status": "ok", "db": "ok"})
            except Exception as e:
                self.send_json_response({"status": "error", "error": str(e)}, status=500)
            return

        # 1. API: Classes & Specs
        if path == '/api/data/classes':
            self.send_json_response(self.handle_get_classes())
            return

        # 2. API: Abilities
        elif path == '/api/data/abilities':
            qs = urllib.parse.parse_qs(parsed.query)
            class_id = qs.get('class', [None])[0]
            self.send_json_response(self.handle_get_abilities(class_id))
            return

        # 3. API: Consumables
        elif path == '/api/data/consumables':
            self.send_json_response(self.handle_get_consumables())
            return

        # 4. API: Enchants
        elif path == '/api/data/enchants':
            self.send_json_response(self.handle_get_enchants())
            return

        # 5. API: Encounters
        elif path == '/api/data/encounters':
            self.send_json_response(self.handle_get_encounters())
            return

        # 6. API: Items Equipment
        elif path == '/api/data/items':
            self.send_json_response(self.handle_get_items())
            return

        # 7. API: Demo Log
        elif path == '/api/demo/log':
            demo_path = os.path.join(PUBLIC_DIR, 'demo_log.json')
            if os.path.exists(demo_path):
                with open(demo_path, 'r', encoding='utf-8') as f:
                    self.send_json_response(json.load(f))
            else:
                self.send_json_response({"error": "Demo log not found"}, status=404)
            return

        # 7. API: Icon Proxy
        elif path.startswith('/api/icon/'):
            icon_name = path[len('/api/icon/'):]
            self.handle_icon_request(icon_name)
            return

        # 8. Report SPA Route: /report/:logId -> serve index.html
        elif path.startswith('/report/'):
            self.path = '/index.html'
            return super().do_GET()

        # Fallback to static files in public/
        return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # 0. API: Direct Combat Log Upload (.txt / .zip) — streamed to temp file to keep RAM low
        if path == '/api/upload-log':
            self.handle_upload_log()
            return

        content_len = int(self.headers.get('Content-Length', 0))
        post_body = self.rfile.read(content_len) if content_len > 0 else b'{}'
        
        try:
            body = json.loads(post_body.decode('utf-8'))
        except Exception:
            body = {}

        # 1. API: Audit Log
        if path == '/api/audit':
            log_id = body.get('logId', '').strip()
            if not log_id:
                self.send_json_response({"error": "Missing logId"}, status=400)
                return

            # Special support for Demo / Beta mode
            if log_id.lower() == 'demo' or 'demo' in log_id.lower():
                demo_path = os.path.join(PUBLIC_DIR, 'demo_log.json')
                if os.path.exists(demo_path):
                    with open(demo_path, 'r', encoding='utf-8') as f:
                        self.send_json_response(json.load(f))
                    return

            # Check SQLite cache
            cache_key = f'v6_{log_id}'
            cached = self.get_cached_log(cache_key)
            if cached and not body.get('bypassCache'):
                print(f"[Server] Cache HIT for {log_id}")
                self.send_json_response(json.loads(cached))
                return

            # Local uploaded logs exist only in SQLite cache (never query WCL for them)
            if log_id.startswith('local_'):
                self.send_json_response(
                    {"error": "Local report not found in cache. Please re-upload the .txt or .zip file."},
                    status=404,
                )
                return

            # Check for WCL API credentials
            wcl_id = os.environ.get('WCL_CLIENT_ID')
            wcl_secret = os.environ.get('WCL_CLIENT_SECRET')

            if not wcl_id or not wcl_secret:
                # If credentials are not configured, serve demo log with informational notice
                print(f"[Server] No WCL credentials configured. Serving demo log as fallback.")
                demo_path = os.path.join(PUBLIC_DIR, 'demo_log.json')
                if os.path.exists(demo_path):
                    with open(demo_path, 'r', encoding='utf-8') as f:
                        self.send_json_response(json.load(f))
                else:
                    self.send_json_response({"error": "WCL credentials not configured and demo log missing"}, status=500)
                return

            # Fetch live log from Warcraft Logs GraphQL v2 API
            try:
                print(f"[Server] Cache MISS for {log_id}. Fetching from Warcraft Logs API...")
                token = get_wcl_token(wcl_id, wcl_secret)
                all_filter_ids = get_wcl_filter_spell_ids()

                # WCL GraphQL enforces a ~4,500 character limit per filterExpression.
                # Split tracked spell IDs into compact chunks of <= 450 IDs each.
                CHUNK_SIZE = 450
                chunks = [all_filter_ids[i:i + CHUNK_SIZE] for i in range(0, len(all_filter_ids), CHUNK_SIZE)]
                explosive_ids_str = "13241,23063,23000,19769,19784,19821,4054,4064,4068,1269282,1317268,1269270,1252554"
                explosive_filter = f"type = 'damage' AND ability.id IN ({explosive_ids_str})"

                chunk_filters = {}
                chunk_queries = []
                for idx, ch in enumerate(chunks):
                    alias = f"ev_{idx}"
                    ch_str = ",".join(str(x) for x in ch)
                    f_exp = f"type IN ('cast', 'interrupt', 'resurrect', 'applybuff', 'applybuffstack', 'refreshbuff', 'removebuff', 'applydebuff', 'refreshdebuff', 'removedebuff') AND ability.id IN ({ch_str})"
                    chunk_filters[alias] = f_exp
                    chunk_queries.append(f'{alias}: events(startTime: 0, endTime: 999999999999, filterExpression: "{f_exp}") {{ data nextPageTimestamp }}')

                chunks_gql = "\n                            ".join(chunk_queries)

                # Initial query
                query = f"""
                {{
                    reportData {{
                        report(code: "{log_id}") {{
                            title
                            zone {{ id name }}
                            fights {{ id encounterID name startTime endTime kill difficulty }}
                            masterData {{ actors {{ id name subType icon type }} }}
                            combatantInfo: events(startTime: 0, endTime: 999999999999, dataType: CombatantInfo) {{ data nextPageTimestamp }}
                            deaths: events(startTime: 0, endTime: 999999999999, dataType: Deaths) {{ data nextPageTimestamp }}
                            explosives: events(startTime: 0, endTime: 999999999999, filterExpression: "{explosive_filter}") {{ data nextPageTimestamp }}
                            {chunks_gql}
                        }}
                    }}
                }}
                """

                res_data = execute_wcl_graphql(token, query)
                report = res_data.get("data", {}).get("reportData", {}).get("report")
                if not report:
                    raise Exception("Report not found or is private.")

                merged_events = []
                next_pages = {}

                # Collect initial pages and track any aliases requiring pagination
                stream_aliases = ["combatantInfo", "deaths", "explosives"] + list(chunk_filters.keys())
                for alias in stream_aliases:
                    block = report.pop(alias, None)
                    if block and isinstance(block, dict):
                        if block.get("data"):
                            merged_events.extend(block["data"])
                        if block.get("nextPageTimestamp") is not None:
                            next_pages[alias] = block["nextPageTimestamp"]

                # Paginate any stream that exceeded 10k events
                while next_pages:
                    page_parts = []
                    for alias, next_ts in list(next_pages.items()):
                        if alias == "combatantInfo":
                            page_parts.append(f'combatantInfo: events(startTime: {next_ts}, endTime: 999999999999, dataType: CombatantInfo) {{ data nextPageTimestamp }}')
                        elif alias == "deaths":
                            page_parts.append(f'deaths: events(startTime: {next_ts}, endTime: 999999999999, dataType: Deaths) {{ data nextPageTimestamp }}')
                        elif alias == "explosives":
                            page_parts.append(f'explosives: events(startTime: {next_ts}, endTime: 999999999999, filterExpression: "{explosive_filter}") {{ data nextPageTimestamp }}')
                        elif alias in chunk_filters:
                            page_parts.append(f'{alias}: events(startTime: {next_ts}, endTime: 999999999999, filterExpression: "{chunk_filters[alias]}") {{ data nextPageTimestamp }}')

                    page_query = f'{{ reportData {{ report(code: "{log_id}") {{ {" ".join(page_parts)} }} }} }}'
                    page_res = execute_wcl_graphql(token, page_query)
                    page_report = page_res.get("data", {}).get("reportData", {}).get("report", {})

                    for alias in list(next_pages.keys()):
                        block = page_report.get(alias)
                        if block and isinstance(block, dict) and block.get("data"):
                            merged_events.extend(block["data"])
                            if block.get("nextPageTimestamp") is not None:
                                next_pages[alias] = block["nextPageTimestamp"]
                            else:
                                del next_pages[alias]
                        else:
                            del next_pages[alias]

                merged_events.sort(key=lambda x: x.get("timestamp", 0))
                report["events"] = {"data": merged_events}

                # Store complete report in SQLite logs_cache
                report_json_str = json.dumps(res_data)
                self.save_cached_log(cache_key, report_json_str)
                print(f"[Server] Successfully fetched and cached report {log_id} ({len(report['events']['data'])} events).")

                self.send_json_response(res_data)
                return
            except Exception as e:
                print(f"[Server] WCL fetch error for {log_id}: {e}")
                self.send_json_response({"error": str(e)}, status=500)
                return

        # 2. API: DPS calculation
        elif path == '/api/dps':
            log_id = body.get('logId')
            player_id = body.get('playerId')
            fight_ids = body.get('fightIDs')
            start_time = body.get('startTime')
            end_time = body.get('endTime')

            if not log_id or not player_id:
                self.send_json_response({"error": "Missing required parameters: logId, playerId"}, status=400)
                return

            # Construct cache key
            if fight_ids and isinstance(fight_ids, list) and len(fight_ids) > 0:
                cache_key = f"v2_dps_{log_id}_fights_{'_'.join(str(f) for f in fight_ids)}_{player_id}"
            elif start_time is not None and end_time is not None:
                cache_key = f"v2_dps_{log_id}_{start_time}_{end_time}_{player_id}"
            else:
                self.send_json_response({"error": "Missing either fightIDs or startTime/endTime"}, status=400)
                return

            cached_dps = self.get_cached_log(cache_key)
            if cached_dps:
                self.send_json_response(json.loads(cached_dps))
                return

            # Local uploaded logs compute DPS/HPS directly from cached local totals
            if str(log_id).startswith('local_'):
                result = self.compute_local_dps(str(log_id), str(player_id), fight_ids, start_time, end_time)
                self.save_cached_log(cache_key, json.dumps(result))
                self.send_json_response(result)
                return

            # If log is demo or WCL credentials are not present, return a sensible default
            wcl_id = os.environ.get('WCL_CLIENT_ID')
            wcl_secret = os.environ.get('WCL_CLIENT_SECRET')

            if not wcl_id or not wcl_secret or log_id.lower() == 'demo':
                default_dps = {"dps": 1150, "total": 138000, "isHealing": False}
                self.send_json_response(default_dps)
                return

            try:
                token = get_wcl_token(wcl_id, wcl_secret)
                if fight_ids and isinstance(fight_ids, list) and len(fight_ids) > 0 and fight_ids[0] == 'all':
                    dps_query = f"""
                    {{ reportData {{ report(code: "{log_id}") {{
                        fights {{ id startTime endTime }}
                        damage: table(dataType: DamageDone, startTime: 0, endTime: 999999999999, sourceID: {player_id})
                        healing: table(dataType: Healing, startTime: 0, endTime: 999999999999, sourceID: {player_id})
                    }} }} }}
                    """
                elif fight_ids and isinstance(fight_ids, list) and len(fight_ids) > 0:
                    dps_query = f"""
                    {{ reportData {{ report(code: "{log_id}") {{
                        fights {{ id startTime endTime }}
                        damage: table(dataType: DamageDone, fightIDs: [{','.join(str(f) for f in fight_ids)}], sourceID: {player_id})
                        healing: table(dataType: Healing, fightIDs: [{','.join(str(f) for f in fight_ids)}], sourceID: {player_id})
                    }} }} }}
                    """
                else:
                    dps_query = f"""
                    {{ reportData {{ report(code: "{log_id}") {{
                        fights {{ id startTime endTime }}
                        damage: table(dataType: DamageDone, startTime: {start_time}, endTime: {end_time}, sourceID: {player_id})
                        healing: table(dataType: Healing, startTime: {start_time}, endTime: {end_time}, sourceID: {player_id})
                    }} }} }}
                    """

                dps_res = execute_wcl_graphql(token, dps_query)
                rep = dps_res.get("data", {}).get("reportData", {}).get("report", {})
                entries_dmg = rep.get("damage", {}).get("data", {}).get("entries", [])
                entries_heal = rep.get("healing", {}).get("data", {}).get("entries", [])

                dmg_total = sum(e.get("total", 0) for e in entries_dmg)
                heal_total = sum(e.get("total", 0) for e in entries_heal)

                fights = rep.get("fights", [])
                duration_sec = 1
                if fight_ids and isinstance(fight_ids, list) and len(fight_ids) > 0 and fight_ids[0] == 'all':
                    total_dur = sum((f.get("endTime", 0) - f.get("startTime", 0)) for f in fights)
                    duration_sec = max(1, total_dur / 1000)
                elif fight_ids and isinstance(fight_ids, list) and len(fight_ids) > 0:
                    matching = [f for f in fights if f.get("id") in fight_ids or str(f.get("id")) in fight_ids]
                    total_dur = sum((f.get("endTime", 0) - f.get("startTime", 0)) for f in matching)
                    duration_sec = max(1, total_dur / 1000)
                elif start_time is not None and end_time is not None:
                    duration_sec = max(1, (end_time - start_time) / 1000)

                is_healer = heal_total > dmg_total * 1.5
                if is_healer:
                    result = {"dps": round(heal_total / duration_sec), "total": heal_total, "isHealing": True}
                else:
                    result = {"dps": round(dmg_total / duration_sec), "total": dmg_total, "isHealing": False}

                self.save_cached_log(cache_key, json.dumps(result))
                self.send_json_response(result)
                return
            except Exception as e:
                print(f"[Server] DPS calculation error: {e}")
                self.send_json_response({"error": str(e)}, status=500)
                return

        self.send_json_response({"error": "Not Found"}, status=404)

    def compute_local_dps(self, log_id, player_id_str, fight_ids, start_time, end_time):
        """Compute DPS or effective HPS from cached local combat log totals."""
        raw_dps = self.get_cached_log(f"v2_local_dps_{log_id}")
        raw_report = self.get_cached_log(f"v6_{log_id}")
        if not raw_dps or not raw_report:
            return {"dps": 0, "total": 0, "isHealing": False}

        totals = json.loads(raw_dps).get("totals", {})
        fights = json.loads(raw_report).get("data", {}).get("reportData", {}).get("report", {}).get("fights", [])

        dmg_total = 0
        heal_total = 0
        duration_sec = 1.0

        if fight_ids and isinstance(fight_ids, list) and len(fight_ids) > 0 and fight_ids[0] != 'all':
            matching = [f for f in fights if f.get("id") in fight_ids or str(f.get("id")) in [str(x) for x in fight_ids]]
            for f in matching:
                pair = totals.get(str(f.get("id")), {}).get(player_id_str)
                if pair:
                    dmg_total += pair[0]
                    heal_total += pair[1]
            total_dur = sum(max(0, (f.get("endTime", 0) - f.get("startTime", 0))) for f in matching)
            duration_sec = max(1.0, total_dur / 1000.0)
        else:
            pair = totals.get("overall", {}).get(player_id_str)
            if pair:
                dmg_total, heal_total = pair[0], pair[1]
            if start_time is not None and end_time is not None and end_time > start_time:
                duration_sec = max(1.0, (end_time - start_time) / 1000.0)
            else:
                total_dur = sum(max(0, (f.get("endTime", 0) - f.get("startTime", 0))) for f in fights)
                duration_sec = max(1.0, total_dur / 1000.0)

        if heal_total > dmg_total * 1.5:
            return {"dps": round(heal_total / duration_sec), "total": heal_total, "isHealing": True}
        return {"dps": round(dmg_total / duration_sec), "total": dmg_total, "isHealing": False}

    def handle_upload_log(self):
        """Stream an uploaded WoWCombatLog .txt or .zip file, parse it, and cache it as local_<hash>."""
        content_len = int(self.headers.get('Content-Length', 0))
        if content_len <= 0:
            self.send_json_response({"error": "Empty upload body"}, status=400)
            return
        if content_len > MAX_UPLOAD_BYTES:
            self.send_json_response(
                {"error": f"Upload exceeds maximum limit ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB)."},
                status=413,
            )
            return

        raw_name = self.headers.get('X-Filename', 'WoWCombatLog.txt')
        filename = os.path.basename(urllib.parse.unquote(raw_name)).strip() or 'WoWCombatLog.txt'
        suffix = '.zip' if filename.lower().endswith('.zip') else '.txt'

        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix='forever_upload_', suffix=suffix)
            remaining = content_len
            with os.fdopen(fd, 'wb') as tmp_file:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    tmp_file.write(chunk)
                    remaining -= len(chunk)

            if remaining > 0:
                self.send_json_response({"error": "Upload stream ended prematurely."}, status=400)
                return

            tracked_ids = set(get_wcl_filter_spell_ids())
            explosive_ids = {13241, 23063, 23000, 19769, 19784, 19821, 4054, 4064, 4068, 1269282, 1317268, 1269270, 1252554}
            log_id, report_payload, local_dps_payload, meta = combatlog_parser.parse_combat_log_file(
                tmp_path,
                filename=filename,
                tracked_spell_ids=tracked_ids,
                explosive_spell_ids=explosive_ids,
            )

            self.save_cached_log(f"v6_{log_id}", json.dumps(report_payload))
            self.save_cached_log(f"v2_local_dps_{log_id}", json.dumps(local_dps_payload))
            print(
                f"[Server] Parsed local log {log_id} from '{meta['source_file']}' "
                f"({meta['fights_count']} fights, {meta['players_count']} players, {meta['events_kept']} events)"
            )
            self.send_json_response({
                "logId": log_id,
                "url": f"/report/{log_id}",
                "meta": meta,
                "data": report_payload["data"],
            })
        except ValueError as e:
            self.send_json_response({"error": str(e)}, status=400)
        except Exception as e:
            print(f"[Server] Upload parse error for '{filename}': {e}")
            self.send_json_response({"error": f"Failed to parse combat log: {e}"}, status=500)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def handle_get_classes(self):
        conn = get_db()
        classes = conn.execute('SELECT * FROM classes ORDER BY name ASC').fetchall()
        specs = conn.execute('SELECT * FROM specs ORDER BY name ASC').fetchall()
        conn.close()

        res = []
        for c in classes:
            c_dict = dict(c)
            c_dict['specs'] = [dict(s) for s in specs if s['class_id'] == c['id']]
            res.append(c_dict)
        return res

    def handle_get_abilities(self, class_id=None):
        conn = get_db()
        if class_id:
            rows = conn.execute('SELECT * FROM abilities WHERE class_id = ? OR class_id IS NULL ORDER BY name ASC', (class_id,)).fetchall()
        else:
            rows = conn.execute('SELECT * FROM abilities ORDER BY name ASC').fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def handle_get_consumables(self):
        conn = get_db()
        rows = conn.execute('SELECT * FROM items_consumables ORDER BY order_priority ASC, name ASC').fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def handle_get_enchants(self):
        conn = get_db()
        rows = conn.execute('SELECT * FROM enchants ORDER BY name ASC').fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def handle_get_encounters(self):
        conn = get_db()
        rows = conn.execute('SELECT * FROM encounters ORDER BY zone ASC, name ASC').fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def handle_get_items(self):
        conn = get_db()
        rows = conn.execute('SELECT item_id, name, icon, quality, slot, raid_zone FROM items_equipment ORDER BY quality DESC, name ASC').fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_cached_log(self, cache_key):
        conn = get_db()
        row = conn.execute('SELECT log_data FROM logs_cache WHERE log_id = ?', (cache_key,)).fetchone()
        conn.close()
        return row['log_data'] if row else None

    def save_cached_log(self, cache_key, data_str):
        conn = get_db()
        conn.execute('INSERT OR REPLACE INTO logs_cache (log_id, log_data) VALUES (?, ?)', (cache_key, data_str))
        conn.commit()
        conn.close()

    def handle_icon_request(self, icon_file):
        # Sanitize icon name: strip query string & extension, lowercase, validate ^[a-z0-9_-]+$
        raw_name = urllib.parse.unquote(icon_file.split('?', 1)[0]).strip().lower()
        for ext in ('.jpg', '.jpeg', '.png'):
            if raw_name.endswith(ext):
                raw_name = raw_name[:-len(ext)]
                break
        if not re.match(r'^[a-z0-9_-]+$', raw_name):
            raw_name = 'inv_misc_questionmark'

        safe_filename = f'{raw_name}.jpg'
        local_path = os.path.join(ICONS_DIR, safe_filename)
        if os.path.exists(local_path):
            self.serve_file(local_path, 'image/jpeg', is_immutable=True)
            return

        # Attempt to download on-demand from Wowhead / Zamimg CDN
        url = f'https://wow.zamimg.com/images/wow/icons/large/{safe_filename}'
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            })
            with urllib.request.urlopen(req, timeout=4) as resp:
                if resp.status == 200:
                    data = resp.read()
                    tmp_path = f"{local_path}.{os.getpid()}.{threading.get_ident()}.tmp"
                    with open(tmp_path, 'wb') as f:
                        f.write(data)
                    os.replace(tmp_path, local_path)
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/jpeg')
                    self.send_header('Content-Length', str(len(data)))
                    self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    self.wfile.write(data)
                    return
        except Exception:
            pass

        # Fallback to default questionmark icon
        fallback_path = os.path.join(ICONS_DIR, 'inv_misc_questionmark.jpg')
        if os.path.exists(fallback_path):
            self.serve_file(fallback_path, 'image/jpeg', is_immutable=False)
        else:
            self.send_response(404)
            self.end_headers()

    def serve_file(self, file_path, content_type, is_immutable=False):
        try:
            with open(file_path, 'rb') as f:
                data = f.read()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            if is_immutable:
                self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            self.send_response(500)
            self.end_headers()

    def send_json_response(self, data, status=200):
        body = json.dumps(data).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

class ThreadedForeverServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

def run():
    ensure_db_initialized()
    server_address = ('', PORT)
    httpd = ThreadedForeverServer(server_address, ForeverHandler)
    print(f"[WoW Forever] Threaded server running on http://localhost:{PORT}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[WoW Forever] Server stopped.")

if __name__ == '__main__':
    run()
