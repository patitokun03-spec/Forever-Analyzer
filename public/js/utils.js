import { CLASSES, SPEC_ICONS } from './gameData.js';

const SPEC_ALIASES = {
    "Druid-Guardian": "Druid-Feral",
    "Druid-Feral Combat": "Druid-Feral",
    "Warlock-Curses": "Warlock-Affliction",
    "Paladin-Justicar": "Paladin-Protection",
};

const CLASS_SPEC_DEFAULTS = {
    "Warrior": "Warrior-Fury",
    "Paladin": "Paladin-Holy",
    "Hunter": "Hunter-BeastMastery",
    "Rogue": "Rogue-Combat",
    "Priest": "Priest-Holy",
    "Shaman": "Shaman-Restoration",
    "Mage": "Mage-Fire",
    "Warlock": "Warlock-Destruction",
    "Druid": "Druid-Balance",
};

export function detectPlayerSpec(player, combatantInfo, castIds = null) {
    if (!player) return "Unknown";
    if (player.icon) {
        const iconStr = player.icon.toLowerCase();
        const classNames = (CLASSES || []).map(c => c.toLowerCase());
        if (iconStr.includes('-') || classNames.includes(iconStr)) {
            const parts = iconStr.split('-');
            if (parts.length >= 2) {
                const normalized = parts.map(p => p.charAt(0).toUpperCase() + p.slice(1)).join('-');
                if (SPEC_ALIASES[normalized]) return SPEC_ALIASES[normalized];
                if (SPEC_ICONS && SPEC_ICONS[normalized]) return normalized;
                // Handle WCL generic icons like "Warrior-Warrior" or "Mage-DPS"
                const baseClass = parts[0].charAt(0).toUpperCase() + parts[0].slice(1);
                if (CLASSES && CLASSES.includes(baseClass)) {
                    return inferSpecFromStats(baseClass, combatantInfo, castIds);
                }
            } else if (parts.length === 1) {
                const normalized = iconStr.charAt(0).toUpperCase() + iconStr.slice(1);
                if (CLASSES && CLASSES.includes(normalized)) {
                    return inferSpecFromStats(normalized, combatantInfo, castIds);
                }
            }
        }
        return player.icon;
    }
    if (player.subType && CLASSES && CLASSES.includes(player.subType)) {
        return inferSpecFromStats(player.subType, combatantInfo, castIds);
    }
    return player.subType || "Unknown";
}

function inferSpecFromForeverSignals(className, auraIds, castIds) {
    const hasAura = (...ids) => ids.some(id => auraIds.has(id));
    const hasCast = (...ids) => castIds && ids.some(id => castIds.has(id));

    switch (className) {
        case "Druid":
            if (hasAura(408248, 408258, 24907) || hasCast(9876, 2912, 24977)) return "Druid-Balance";
            if (hasAura(1223242, 1328613, 1223246, 9634, 768) || hasCast(9881, 1235827, 9830, 1238070, 9904)) return "Druid-Feral";
            if (hasAura(1328621) || hasCast(9841, 18562, 1238215, 408120, 9856, 9858)) return "Druid-Restoration";
            break;
        case "Hunter":
            if (hasAura(1310496, 440529) || hasCast(14266, 1317257, 14271)) return "Hunter-Survival";
            if (hasAura(415370, 415405, 1223987) || hasCast(20904, 1310786)) return "Hunter-Marksmanship";
            if (hasAura(1223755) || hasCast(1293527, 19574)) return "Hunter-BeastMastery";
            break;
        case "Mage":
            if (hasCast(1239700, 1326082, 12042)) return "Mage-Arcane";
            if (hasCast(10207, 10151, 18809, 11129)) return "Mage-Fire";
            if (hasCast(10181, 1240047, 1213895, 10161)) return "Mage-Frost";
            if (hasAura(400588)) return "Mage-Arcane";
            break;
        case "Paladin":
            if (hasAura(1328544, 1224697, 25780) || hasCast(1239570, 20423, 1311649, 1311656)) return "Paladin-Protection";
            if (hasAura(1328550, 426065) || hasCast(19943, 19941, 10329, 1328548, 1311595)) return "Paladin-Holy";
            if (hasCast(20920, 20424, 1279886)) return "Paladin-Retribution";
            break;
        case "Priest":
            if (hasAura(1326159, 15473) || hasCast(18807, 1309636, 19280)) return "Priest-Shadow";
            if (hasAura(402000) || hasCast(10929, 1240827, 10917, 10965)) return "Priest-Holy";
            break;
        case "Rogue":
            if (hasAura(1224782, 1310728) || hasCast(16511, 1325758, 1325757)) return "Rogue-Subtlety";
            if (hasCast(11294, 13877, 13750)) return "Rogue-Combat";
            if (hasCast(53, 11281)) return "Rogue-Assassination";
            break;
        case "Shaman":
            if (hasAura(1223031, 408498, 415140) || hasCast(17364)) return "Shaman-Enhancement";
            if (hasAura(408510) || hasCast(10623, 10622, 1239243, 1239242, 8005, 10468)) return "Shaman-Restoration";
            if (hasCast(10605, 16166)) return "Shaman-Elemental";
            break;
        case "Warlock":
            if (hasAura(425464, 412732, 1243120) || hasCast(17924)) return "Warlock-Demonology";
            if (hasCast(1316697, 18881, 18265, 1213158)) return "Warlock-Affliction";
            if (hasCast(1213167, 17962, 18932)) return "Warlock-Destruction";
            break;
        case "Warrior":
            if (hasAura(29787, 71) || hasCast(23925, 2565, 11601)) return "Warrior-Protection";
            if (hasCast(21553, 1310222, 11585, 11574)) return "Warrior-Arms";
            if (hasCast(23894, 12328, 1329555)) return "Warrior-Fury";
            break;
    }
    return null;
}

export function inferSpecFromStats(className, info, castIds = null) {
    if (!info && (!castIds || castIds.size === 0)) return CLASS_SPEC_DEFAULTS[className] || className;

    const auraIds = new Set((info && Array.isArray(info.auras) ? info.auras : []).map(a => a.ability));
    const foreverMatch = inferSpecFromForeverSignals(className, auraIds, castIds);
    if (foreverMatch) return foreverMatch;

    if (!info) return CLASS_SPEC_DEFAULTS[className] || className;

    // 1. Classic fallback: WCL CombatantInfo talent tree point distribution [tree0, tree1, tree2]
    if (Array.isArray(info.talents) && info.talents.length >= 3) {
        const t0 = info.talents[0]?.id || 0;
        const t1 = info.talents[1]?.id || 0;
        const t2 = info.talents[2]?.id || 0;
        const totalPts = t0 + t1 + t2;

        if (totalPts > 0) {
            switch (className) {
                case "Warrior":
                    // Fury-Prot (e.g. 0/32/19) or Deep Prot (e.g. 11/5/35) or Defensive Stance aura (71) with Prot pts
                    if (t2 >= 15 || (auraIds.has(71) && t2 >= 11)) return "Warrior-Protection";
                    if (t0 > t1 && t0 >= 20) return "Warrior-Arms";
                    return "Warrior-Fury";
                case "Paladin":
                    if (t1 >= 15 || (auraIds.has(25780) && t1 >= 11)) return "Paladin-Protection";
                    if (t2 > t0 && t2 >= 20) return "Paladin-Retribution";
                    return "Paladin-Holy";
                case "Hunter":
                    if (t0 >= t1 && t0 >= t2) return "Hunter-BeastMastery";
                    if (t2 > t1 && t2 > t0) return "Hunter-Survival";
                    return "Hunter-Marksmanship";
                case "Rogue":
                    if (t0 > t1 && t0 >= t2) return "Rogue-Assassination";
                    if (t2 > t1 && t2 > t0) return "Rogue-Subtlety";
                    return "Rogue-Combat";
                case "Priest":
                    if (t2 >= 20 || (t2 > t0 && t2 > t1)) return "Priest-Shadow";
                    if (t0 > t1 && t0 >= 26) return "Priest-Discipline";
                    return "Priest-Holy";
                case "Shaman":
                    if (t0 >= t1 && t0 >= t2 && t0 >= 20) return "Shaman-Elemental";
                    if (t1 > t0 && t1 >= t2 && t1 >= 20) return "Shaman-Enhancement";
                    return "Shaman-Restoration";
                case "Mage":
                    if (t1 >= 20 && t1 >= t2) return "Mage-Fire";
                    if (t2 >= 18) return "Mage-Frost";
                    if (t0 > t1 && t0 > t2) return "Mage-Arcane";
                    return "Mage-Frost";
                case "Warlock":
                    if (t0 > t2 && t0 >= 21) return "Warlock-Affliction";
                    if (t1 > t0 && t1 > t2 && t1 >= 25) return "Warlock-Demonology";
                    return "Warlock-Destruction";
                case "Druid":
                    if (t1 >= 25 || auraIds.has(9634)) return "Druid-Feral";
                    if (t2 >= 21) return "Druid-Restoration";
                    if (t0 >= 25) return "Druid-Balance";
                    return t1 > t2 ? "Druid-Feral" : "Druid-Restoration";
            }
        }
    }

    // 2. Secondary fallback: combatant stats heuristics
    const agi = info.agility || 0;
    const intel = info.intellect || 0;
    const str = info.strength || 0;
    const armor = info.armor || 0;
    const hitSpell = info.hitSpell || 0;
    const hitMelee = info.hitMelee || 0;
    const critSpell = info.critSpell || 0;
    const block = info.block || 0;

    switch (className) {
        case "Paladin":
            if (armor > 12000 || block > 15) return "Paladin-Protection";
            if (str > intel && str > 250 && hitMelee > 0) return "Paladin-Retribution";
            return "Paladin-Holy";
        case "Warrior":
            if (armor > 12000 || block > 15) return "Warrior-Protection";
            return "Warrior-Fury";
        case "Druid":
            if ((agi > 300 || armor > 15000) && hitMelee > hitSpell) return "Druid-Feral";
            if (hitSpell > 50 && critSpell > 50) return "Druid-Balance";
            if (intel > 300 && hitSpell <= 50 && hitMelee <= 30) return "Druid-Restoration";
            return agi > intel ? "Druid-Feral" : "Druid-Balance";
        case "Priest":
            if (hitSpell > 50 && critSpell > 50) return "Priest-Shadow";
            return "Priest-Holy";
        case "Shaman":
            if (agi > 300 && hitMelee > 30) return "Shaman-Enhancement";
            if (hitSpell > 50 && critSpell > 50) return "Shaman-Elemental";
            return "Shaman-Restoration";
        default:
            return CLASS_SPEC_DEFAULTS[className] || className;
    }
}

export function parseLogId(input) {
    if (!input) return "";
    let val = input.trim();
    if (val.includes("warcraftlogs.com/reports/")) {
        val = val.split("/reports/")[1].split(/[#?\/]/)[0];
    }
    return val;
}

export function escapeHtml(str) {
    return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

export function formatDuration(ms) {
    const totalSeconds = Math.floor(ms / 1000);
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    return `${minutes}:${seconds.toString().padStart(2, '0')}`;
}
