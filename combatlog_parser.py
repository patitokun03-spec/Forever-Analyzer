# combatlog_parser.py
# Zero-dependency streaming parser for WoW: Forever 1.60 / Classic WoWCombatLog (.txt / .zip)
# Converts raw combat logs into the exact JSON schema expected by the Forever Slacker Tracker frontend.

import csv
import hashlib
import io
import os
import re
import zipfile
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

# Verified WoW: Forever Beta 1.60 COMBATANT_INFO currentSpecID -> Class mapping
FOREVER_SPEC_ID_TO_CLASS: Dict[int, str] = {
    1482: "Mage",
    1484: "Druid",
    1485: "Hunter",
    1486: "Paladin",
    1487: "Priest",
    1488: "Rogue",
    1489: "Shaman",
    1490: "Warlock",
    1491: "Warrior",
}

# Event prefixes worth decoding & parsing (fast byte-level pre-filter)
_WANTED_PREFIXES = (
    b"ZONE_CHANGE,",
    b"ENCOUNTER_START,",
    b"ENCOUNTER_END,",
    b"COMBATANT_INFO,",
    b"SPELL_SUMMON,",
    b"SPELL_CAST_SUCCESS,",
    b"SPELL_INTERRUPT,",
    b"SPELL_RESURRECT,",
    b"SPELL_AURA_APPLIED,",
    b"SPELL_AURA_APPLIED_DOSE,",
    b"SPELL_AURA_REFRESH,",
    b"SPELL_AURA_REMOVED,",
    b"UNIT_DIED,",
    b"SWING_DAMAGE_LANDED,",
    b"SPELL_DAMAGE,",
    b"SPELL_PERIODIC_DAMAGE,",
    b"RANGE_DAMAGE,",
    b"DAMAGE_SHIELD,",
    b"SPELL_HEAL,",
    b"SPELL_PERIODIC_HEAL,",
)

_TS_RE = re.compile(r"^(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\s+(\d{2}):(\d{2}):(\d{2})\.(\d+)$")
_TUPLE_RE = re.compile(r"\(([^()]*)\)")
_GEAR_ITEM_RE = re.compile(
    r"\((\d+),(\d+),\(([^)]*)\),\([^)]*\),\([^)]*\)\)"
)


def _parse_timestamp_ms(ts_str: str, default_year: int = 2026) -> Optional[Tuple[int, str]]:
    """Parse WoW combat log timestamp 'MM/DD/YYYY HH:MM:SS.ffff' -> (epoch_ms, 'YYYY-MM-DD')."""
    m = _TS_RE.match(ts_str.strip())
    if not m:
        return None
    month = int(m.group(1))
    day = int(m.group(2))
    year = int(m.group(3)) if m.group(3) else default_year
    hour = int(m.group(4))
    minute = int(m.group(5))
    second = int(m.group(6))
    frac = m.group(7)
    # Normalize fractional seconds to milliseconds
    ms = int((frac[:3]).ljust(3, "0"))
    dt = datetime(year, month, day, hour, minute, second)
    epoch_ms = int(dt.timestamp() * 1000) + ms
    return epoch_ms, f"{year:04d}-{month:02d}-{day:02d}"


def _short_player_name(raw_name: str, guid: str) -> str:
    name = raw_name.strip().strip('"')
    if guid.startswith("Player-") and "-" in name:
        return name.split("-", 1)[0]
    return name


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _extract_bracket_blocks(rest: str) -> List[str]:
    """Extract top-level [...] blocks from a COMBATANT_INFO payload in order."""
    blocks: List[str] = []
    depth = 0
    start = -1
    for i, ch in enumerate(rest):
        if ch == "[":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == "]":
            if depth > 0:
                depth -= 1
                if depth == 0 and start != -1:
                    blocks.append(rest[start:i])
                    start = -1
    return blocks


def _parse_gear_block(gear_str: str) -> List[Dict[str, Any]]:
    """Parse the COMBATANT_INFO gear block into WCL-compatible slot dicts."""
    gear: List[Dict[str, Any]] = []
    for m in _GEAR_ITEM_RE.finditer(gear_str):
        item_id = int(m.group(1))
        item_level = int(m.group(2))
        ench_parts = [p.strip() for p in m.group(3).split(",") if p.strip()]
        perm_ench = _safe_int(ench_parts[0]) if len(ench_parts) >= 1 else 0
        temp_ench = _safe_int(ench_parts[1]) if len(ench_parts) >= 2 else 0
        gear.append({
            "id": item_id,
            "itemLevel": item_level,
            "permanentEnchant": perm_ench,
            "temporaryEnchant": temp_ench,
        })
    return gear


def _parse_auras_block(
    auras_str: str,
    get_actor_id: Callable[[str, str, str], int],
) -> List[Dict[str, Any]]:
    """Parse flat triples (sourceGUID, spellID, stacks) from COMBATANT_INFO auras block."""
    if not auras_str:
        return []
    tokens = auras_str.split(",")
    auras: List[Dict[str, Any]] = []
    for i in range(0, len(tokens) - 2, 3):
        src_guid = tokens[i].strip()
        spell_id = _safe_int(tokens[i + 1])
        stacks = _safe_int(tokens[i + 2], 1)
        if not spell_id:
            continue
        src_id = get_actor_id(src_guid, "", "Player" if src_guid.startswith("Player-") else "NPC") if src_guid and src_guid != "0000000000000000" else 0
        auras.append({
            "source": src_id,
            "ability": spell_id,
            "stacks": max(1, stacks),
        })
    return auras


def _compute_file_sha256_prefix(file_path: str, member_name: Optional[str] = None, length: int = 14) -> str:
    h = hashlib.sha256()
    if member_name is not None:
        with zipfile.ZipFile(file_path, "r") as zf:
            with zf.open(member_name, "r") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
    else:
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
    return h.hexdigest()[:length]


def select_combat_log_source(file_path: str, original_filename: str = "") -> Tuple[Optional[str], str, List[str]]:
    """Determine whether file_path is a .zip archive or plain .txt and pick the largest .txt log."""
    is_zip = original_filename.lower().endswith(".zip") or zipfile.is_zipfile(file_path)
    if not is_zip:
        chosen = os.path.basename(original_filename) if original_filename else os.path.basename(file_path)
        return None, chosen, []

    with zipfile.ZipFile(file_path, "r") as zf:
        txt_members = [
            info for info in zf.infolist()
            if not info.is_dir()
            and info.filename.lower().endswith(".txt")
            and "__macosx/" not in info.filename.lower()
        ]
        if not txt_members:
            raise ValueError("ZIP archive does not contain any .txt combat log files.")
        txt_members.sort(key=lambda i: i.file_size, reverse=True)
        chosen = txt_members[0].filename
        extras = [i.filename for i in txt_members[1:]]
        return chosen, chosen, extras


def _open_lines(file_path: str, zip_member: Optional[str]) -> Iterable[bytes]:
    if zip_member is not None:
        with zipfile.ZipFile(file_path, "r") as zf:
            with zf.open(zip_member, "r") as f:
                for line in f:
                    yield line
    else:
        with open(file_path, "rb") as f:
            for line in f:
                yield line


def _parse_csv_line(text: str) -> List[str]:
    if '"' not in text:
        return text.split(",")
    return next(csv.reader([text]))


def parse_combat_log_file(
    file_path: str,
    filename: str = "WoWCombatLog.txt",
    tracked_spell_ids: Optional[Set[int]] = None,
    explosive_spell_ids: Optional[Set[int]] = None,
) -> Tuple[str, Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Stream-parse a WoWCombatLog .txt or .zip into Forever Slacker Tracker JSON + local DPS tables.

    Returns: (log_id, report_payload, local_dps_payload, meta)
    """
    tracked = set(tracked_spell_ids) if tracked_spell_ids else set()
    explosives = set(explosive_spell_ids) if explosive_spell_ids else set()

    zip_member, chosen_name, extra_members = select_combat_log_source(file_path, filename)
    short_hash = _compute_file_sha256_prefix(file_path, zip_member)
    log_id = f"local_{short_hash}"

    # Actor registry
    guid_to_actor_id: Dict[str, int] = {}
    actors: Dict[int, Dict[str, Any]] = {}
    next_actor_id = 1
    pet_to_owner_guid: Dict[str, str] = {}

    def get_actor_id(guid: str, raw_name: str = "", default_type: str = "NPC") -> int:
        nonlocal next_actor_id
        if not guid or guid == "0000000000000000":
            return 0
        aid = guid_to_actor_id.get(guid)
        if aid is not None:
            actor = actors[aid]
            if raw_name and (not actor["name"] or actor["name"].startswith("Unknown-")):
                actor["name"] = _short_player_name(raw_name, guid)
            return aid

        is_player = guid.startswith("Player-")
        a_type = "Player" if is_player else ("Pet" if guid.startswith("Pet-") else default_type)
        name = _short_player_name(raw_name, guid) if raw_name else f"Unknown-{guid[-6:]}"
        aid = next_actor_id
        next_actor_id += 1
        guid_to_actor_id[guid] = aid
        actors[aid] = {
            "id": aid,
            "name": name,
            "type": a_type,
            "subType": "Unknown" if is_player else a_type,
            "icon": "Unknown" if is_player else a_type,
        }
        return aid

    # Encounter & zone tracking
    report_start_ms: Optional[int] = None
    last_rel_ms = 0
    date_label = ""
    zone_counts: Dict[Tuple[int, str], int] = {}
    current_zone: Optional[Tuple[int, str]] = None
    fights: List[Dict[str, Any]] = []
    open_encounters: Dict[int, Dict[str, Any]] = {}
    current_fight_id: Optional[int] = None

    events_out: List[Dict[str, Any]] = []
    raw_lines = 0
    pending_combatants: List[Tuple[int, Optional[int], str, List[Dict[str, Any]]]] = []

    # DPS / Effective HPS aggregation: fight_key ("overall" or str(fight_id)) -> str(actor_id) -> [dmg, heal]
    dps_totals: Dict[str, Dict[str, List[int]]] = {"overall": {}}

    def add_metric(actor_id: int, dmg: int, heal: int) -> None:
        if actor_id <= 0 or (dmg <= 0 and heal <= 0):
            return
        akey = str(actor_id)
        ov = dps_totals["overall"].setdefault(akey, [0, 0])
        ov[0] += dmg
        ov[1] += heal
        if current_fight_id is not None:
            fkey = str(current_fight_id)
            fmap = dps_totals.setdefault(fkey, {})
            fv = fmap.setdefault(akey, [0, 0])
            fv[0] += dmg
            fv[1] += heal

    def resolve_source_player_id(src_guid: str) -> int:
        if src_guid.startswith("Player-"):
            return guid_to_actor_id.get(src_guid, 0)
        if src_guid.startswith("Pet-"):
            owner = pet_to_owner_guid.get(src_guid)
            if owner:
                return guid_to_actor_id.get(owner, 0)
        return 0

    for raw in _open_lines(file_path, zip_member):
        raw_lines += 1
        sep = raw.find(b"  ")
        if sep == -1:
            continue
        rest_b = raw[sep + 2:]
        if not rest_b.startswith(_WANTED_PREFIXES):
            continue

        ts_info = _parse_timestamp_ms(raw[:sep].decode("ascii", errors="ignore"))
        if ts_info is None:
            continue
        abs_ms, line_date = ts_info
        if report_start_ms is None:
            report_start_ms = abs_ms
            date_label = line_date
        rel_ms = max(0, abs_ms - report_start_ms)
        if rel_ms > last_rel_ms:
            last_rel_ms = rel_ms

        rest = rest_b.decode("utf-8", errors="replace").rstrip("\r\n")

        # ── ZONE_CHANGE ──
        if rest_b.startswith(b"ZONE_CHANGE,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 3:
                zid = _safe_int(parts[1])
                zname = parts[2].strip()
                zdiff = _safe_int(parts[3]) if len(parts) >= 4 else 0
                if zid and zname:
                    current_zone = (zid, zname)
                    weight = 5 if zdiff > 0 else 1
                    zone_counts[(zid, zname)] = zone_counts.get((zid, zname), 0) + weight
            continue

        # ── ENCOUNTER_START / ENCOUNTER_END ──
        if rest_b.startswith(b"ENCOUNTER_START,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 5:
                enc_id = _safe_int(parts[1])
                enc_name = parts[2].strip()
                diff = _safe_int(parts[3])
                instance_id = _safe_int(parts[5]) if len(parts) >= 6 else 0
                fid = len(fights) + 1
                fight_obj = {
                    "id": fid,
                    "encounterID": enc_id,
                    "name": enc_name,
                    "startTime": rel_ms,
                    "endTime": rel_ms,
                    "kill": False,
                    "difficulty": diff,
                }
                fights.append(fight_obj)
                open_encounters[enc_id] = fight_obj
                current_fight_id = fid
                if current_zone and current_zone[0] == instance_id:
                    zone_counts[current_zone] = zone_counts.get(current_zone, 0) + 100
            continue

        if rest_b.startswith(b"ENCOUNTER_END,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 6:
                enc_id = _safe_int(parts[1])
                success = _safe_int(parts[5]) == 1
                fight_obj = open_encounters.pop(enc_id, None)
                if fight_obj is not None:
                    fight_obj["endTime"] = max(fight_obj["startTime"], rel_ms)
                    fight_obj["kill"] = success
                    if current_fight_id == fight_obj["id"]:
                        current_fight_id = next(iter(open_encounters.values()), {}).get("id")
            continue

        # ── COMBATANT_INFO ──
        if rest_b.startswith(b"COMBATANT_INFO,"):
            parts = rest.split(",", 26)
            if len(parts) < 26:
                continue
            guid = parts[1].strip()
            aid = get_actor_id(guid, "", "Player")
            spec_id = _safe_int(parts[25])
            cls_name = FOREVER_SPEC_ID_TO_CLASS.get(spec_id)
            if cls_name:
                actors[aid]["subType"] = cls_name
                actors[aid]["icon"] = cls_name

            blocks = _extract_bracket_blocks(rest)
            gear = _parse_gear_block(blocks[1]) if len(blocks) >= 2 else []
            auras = _parse_auras_block(blocks[2], get_actor_id) if len(blocks) >= 3 else []

            ev_ci: Dict[str, Any] = {
                "timestamp": rel_ms,
                "type": "combatantinfo",
                "sourceID": aid,
                "fight": current_fight_id,
                "strength": _safe_int(parts[3]),
                "agility": _safe_int(parts[4]),
                "stamina": _safe_int(parts[5]),
                "intellect": _safe_int(parts[6]),
                "spirit": _safe_int(parts[7]),
                "armor": _safe_int(parts[24]),
                "gear": gear,
                "auras": auras,
            }
            events_out.append(ev_ci)
            continue

        # ── SPELL_SUMMON (pet ownership mapping) ──
        if rest_b.startswith(b"SPELL_SUMMON,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 6:
                src_guid = parts[1]
                dst_guid = parts[5]
                if src_guid.startswith("Player-") and dst_guid.startswith("Pet-"):
                    pet_to_owner_guid[dst_guid] = src_guid
            continue

        # ── DAMAGE & HEALING (local DPS/HPS + optional explosives) ──
        if rest_b.startswith(b"SWING_DAMAGE_LANDED,"):
            parts = _parse_csv_line(rest)
            if len(parts) > 28:
                src_guid = parts[1]
                if src_guid.startswith("Player-"):
                    sid = get_actor_id(src_guid, parts[2], "Player")
                    add_metric(sid, _safe_int(parts[28]), 0)
                elif src_guid.startswith("Pet-"):
                    pid = resolve_source_player_id(src_guid)
                    if pid:
                        add_metric(pid, _safe_int(parts[28]), 0)
            continue

        if rest_b.startswith((b"SPELL_DAMAGE,", b"SPELL_PERIODIC_DAMAGE,", b"RANGE_DAMAGE,", b"DAMAGE_SHIELD,")):
            parts = _parse_csv_line(rest)
            if len(parts) > 31:
                src_guid = parts[1]
                spell_id = _safe_int(parts[9])
                amt = _safe_int(parts[31])
                if src_guid.startswith("Player-"):
                    sid = get_actor_id(src_guid, parts[2], "Player")
                    add_metric(sid, amt, 0)
                    if rest_b.startswith(b"SPELL_DAMAGE,") and spell_id in explosives:
                        tid = get_actor_id(parts[5], parts[6], "NPC")
                        events_out.append({
                            "timestamp": rel_ms,
                            "type": "damage",
                            "sourceID": sid,
                            "targetID": tid,
                            "abilityGameID": spell_id,
                            "amount": amt,
                        })
                elif src_guid.startswith("Pet-"):
                    pid = resolve_source_player_id(src_guid)
                    if pid:
                        add_metric(pid, amt, 0)
            continue

        if rest_b.startswith((b"SPELL_HEAL,", b"SPELL_PERIODIC_HEAL,")):
            parts = _parse_csv_line(rest)
            if len(parts) > 33:
                src_guid = parts[1]
                amt = _safe_int(parts[31])
                overheal = _safe_int(parts[33])
                eff = max(0, amt - overheal)
                if eff > 0:
                    if src_guid.startswith("Player-"):
                        sid = get_actor_id(src_guid, parts[2], "Player")
                        add_metric(sid, 0, eff)
                    elif src_guid.startswith("Pet-"):
                        pid = resolve_source_player_id(src_guid)
                        if pid:
                            add_metric(pid, 0, eff)
            continue

        # ── SPELL_CAST_SUCCESS ──
        if rest_b.startswith(b"SPELL_CAST_SUCCESS,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 11:
                spell_id = _safe_int(parts[9])
                if not tracked or spell_id in tracked:
                    sid = get_actor_id(parts[1], parts[2], "NPC")
                    tid = get_actor_id(parts[5], parts[6], "NPC")
                    ev_cast: Dict[str, Any] = {
                        "timestamp": rel_ms,
                        "type": "cast",
                        "sourceID": sid,
                        "targetID": tid,
                        "abilityGameID": spell_id,
                    }
                    if current_fight_id is not None:
                        ev_cast["fight"] = current_fight_id
                    events_out.append(ev_cast)
            continue

        # ── SPELL_INTERRUPT ──
        if rest_b.startswith(b"SPELL_INTERRUPT,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 13:
                sid = get_actor_id(parts[1], parts[2], "NPC")
                tid = get_actor_id(parts[5], parts[6], "NPC")
                events_out.append({
                    "timestamp": rel_ms,
                    "type": "interrupt",
                    "sourceID": sid,
                    "targetID": tid,
                    "abilityGameID": _safe_int(parts[9]),
                    "extraAbilityGameID": _safe_int(parts[12]),
                })
            continue

        # ── SPELL_RESURRECT ──
        if rest_b.startswith(b"SPELL_RESURRECT,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 11:
                sid = get_actor_id(parts[1], parts[2], "NPC")
                tid = get_actor_id(parts[5], parts[6], "NPC")
                events_out.append({
                    "timestamp": rel_ms,
                    "type": "resurrect",
                    "sourceID": sid,
                    "targetID": tid,
                    "abilityGameID": _safe_int(parts[9]),
                })
            continue

        # ── SPELL_AURA_* ──
        if rest_b.startswith((b"SPELL_AURA_APPLIED,", b"SPELL_AURA_APPLIED_DOSE,", b"SPELL_AURA_REFRESH,", b"SPELL_AURA_REMOVED,")):
            parts = _parse_csv_line(rest)
            if len(parts) >= 13:
                spell_id = _safe_int(parts[9])
                if not tracked or spell_id in tracked:
                    aura_kind = parts[12].strip().upper()
                    is_buff = aura_kind == "BUFF"
                    ev_name = parts[0]
                    if ev_name == "SPELL_AURA_APPLIED":
                        wcl_type = "applybuff" if is_buff else "applydebuff"
                    elif ev_name == "SPELL_AURA_APPLIED_DOSE":
                        wcl_type = "applybuffstack" if is_buff else "applydebuffstack"
                    elif ev_name == "SPELL_AURA_REFRESH":
                        wcl_type = "refreshbuff" if is_buff else "refreshdebuff"
                    else:
                        wcl_type = "removebuff" if is_buff else "removedebuff"
                    sid = get_actor_id(parts[1], parts[2], "NPC")
                    tid = get_actor_id(parts[5], parts[6], "NPC")
                    aura_ev: Dict[str, Any] = {
                        "timestamp": rel_ms,
                        "type": wcl_type,
                        "sourceID": sid,
                        "targetID": tid,
                        "abilityGameID": spell_id,
                    }
                    if ev_name == "SPELL_AURA_APPLIED_DOSE" and len(parts) >= 14:
                        aura_ev["stack"] = _safe_int(parts[13], 1)
                    events_out.append(aura_ev)
            continue

        # ── UNIT_DIED ──
        if rest_b.startswith(b"UNIT_DIED,"):
            parts = _parse_csv_line(rest)
            if len(parts) >= 7:
                dst_guid = parts[5]
                # Keep deaths for players and any creature already tracked in this log
                if dst_guid.startswith("Player-") or dst_guid in guid_to_actor_id:
                    tid = get_actor_id(dst_guid, parts[6], "NPC")
                    events_out.append({
                        "timestamp": rel_ms,
                        "type": "death",
                        "targetID": tid,
                    })
            continue

    # Close any unclosed encounters gracefully
    for fight_obj in open_encounters.values():
        fight_obj["endTime"] = max(fight_obj["startTime"], last_rel_ms)

    # Determine primary zone
    if zone_counts:
        primary_zid, primary_zname = max(zone_counts.items(), key=lambda x: x[1])[0]
    elif current_zone:
        primary_zid, primary_zname = current_zone
    else:
        primary_zid, primary_zname = 0, "Local Log"

    # Sort actors cleanly for predictable output
    actors_list = [actors[aid] for aid in sorted(actors)]
    title_date = f" ({date_label})" if date_label else ""
    title = f"{primary_zname} — Local Log{title_date}"

    report_payload = {
        "data": {
            "reportData": {
                "report": {
                    "title": title,
                    "zone": {"id": primary_zid, "name": primary_zname},
                    "fights": fights,
                    "masterData": {"actors": actors_list},
                    "events": {"data": events_out},
                }
            }
        }
    }

    local_dps_payload = {
        "totals": dps_totals,
    }

    meta = {
        "source_file": chosen_name,
        "extra_members": extra_members,
        "lines_scanned": raw_lines,
        "events_kept": len(events_out),
        "fights_count": len(fights),
        "players_count": sum(1 for a in actors_list if a["type"] == "Player"),
    }
    return log_id, report_payload, local_dps_payload, meta
