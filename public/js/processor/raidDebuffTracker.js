// public/js/processor/raidDebuffTracker.js
// Processor for raid-wide boss debuffs and spec-relevant party/raid buffs across players.

const ALL_SPECS = [
    "Warrior-Arms", "Warrior-Fury", "Warrior-Protection",
    "Paladin-Holy", "Paladin-Protection", "Paladin-Retribution",
    "Hunter-BeastMastery", "Hunter-Marksmanship", "Hunter-Survival",
    "Rogue-Assassination", "Rogue-Combat", "Rogue-Subtlety",
    "Priest-Discipline", "Priest-Holy", "Priest-Shadow",
    "Shaman-Elemental", "Shaman-Enhancement", "Shaman-Restoration",
    "Mage-Arcane", "Mage-Fire", "Mage-Frost",
    "Warlock-Affliction", "Warlock-Demonology", "Warlock-Destruction",
    "Druid-Balance", "Druid-Feral", "Druid-Restoration"
];

const TANK_SPECS = new Set(["Warrior-Protection", "Paladin-Protection", "Druid-Feral"]);
const HEALER_SPECS = new Set(["Paladin-Holy", "Priest-Discipline", "Priest-Holy", "Shaman-Restoration", "Druid-Restoration"]);
const CASTER_SPECS = new Set(["Priest-Shadow", "Shaman-Elemental", "Mage-Arcane", "Mage-Fire", "Mage-Frost", "Warlock-Affliction", "Warlock-Demonology", "Warlock-Destruction", "Druid-Balance"]);
const MELEE_SPECS = new Set(["Warrior-Arms", "Warrior-Fury", "Warrior-Protection", "Paladin-Retribution", "Paladin-Protection", "Rogue-Assassination", "Rogue-Combat", "Rogue-Subtlety", "Druid-Feral", "Shaman-Enhancement"]);
const WEAPON_MELEE_SPECS = new Set(["Warrior-Arms", "Warrior-Fury", "Warrior-Protection", "Paladin-Retribution", "Paladin-Protection", "Rogue-Assassination", "Rogue-Combat", "Rogue-Subtlety", "Shaman-Enhancement"]);
const PHYSICAL_SPECS = new Set([...MELEE_SPECS, "Hunter-BeastMastery", "Hunter-Marksmanship", "Hunter-Survival"]);
const AGI_PHYSICAL_SPECS = new Set(["Rogue-Assassination", "Rogue-Combat", "Rogue-Subtlety", "Hunter-BeastMastery", "Hunter-Marksmanship", "Hunter-Survival", "Warrior-Arms", "Warrior-Fury", "Warrior-Protection", "Druid-Feral", "Shaman-Enhancement"]);
const MANA_SPECS = new Set(ALL_SPECS.filter(s => !s.startsWith("Warrior-") && !s.startsWith("Rogue-") && s !== "Druid-Feral"));
const CASTER_HEALER_SPECS = new Set([...CASTER_SPECS, ...HEALER_SPECS]);

const DEFAULT_CLASS_SPECS = {
    Warrior: "Warrior-Fury",
    Paladin: "Paladin-Holy",
    Hunter: "Hunter-Marksmanship",
    Rogue: "Rogue-Combat",
    Priest: "Priest-Holy",
    Shaman: "Shaman-Restoration",
    Mage: "Mage-Arcane",
    Warlock: "Warlock-Affliction",
    Druid: "Druid-Restoration",
};

function resolveSpecKey(spec, className) {
    if (spec && spec.includes("-")) {
        const normalized = spec.replace(/\s+/g, "");
        if (ALL_SPECS.includes(normalized)) return normalized;
    }
    if (className && DEFAULT_CLASS_SPECS[className]) return DEFAULT_CLASS_SPECS[className];
    return null;
}

export const TRACKED_BOSS_DEBUFFS = [
    {
        name: "Sunder Armor",
        ids: [7386, 7405, 8380, 11596, 11597],
        icon: "ability_warrior_sunder",
        category: "Armor Reduction",
        color: "#e67e22"
    },
    {
        name: "Faerie Fire",
        ids: [770, 778, 9749, 9907],
        icon: "spell_nature_faeriefire",
        category: "Armor Reduction",
        color: "#9b59b6"
    },
    {
        name: "Curse of Recklessness",
        ids: [704, 7658, 7659, 11717],
        icon: "spell_shadow_unholystrength",
        category: "Armor Reduction",
        color: "#e74c3c"
    },
    {
        name: "Expose Armor",
        ids: [8647, 8649, 8650, 11197, 11198],
        icon: "ability_warrior_riposte",
        category: "Armor Reduction",
        color: "#e67e22"
    },
    {
        name: "Curse of the Elements",
        ids: [1311680, 1490, 11721, 11722],
        icon: "warlock_curse_shadow",
        category: "Spell Vulnerability",
        color: "#9b59b6"
    },
    {
        name: "Judgement of Wisdom",
        ids: [20186, 20353, 20354, 20355],
        icon: "spell_holy_righteousnessaura",
        category: "Paladin Judgements",
        color: "#3da5d9"
    },
    {
        name: "Judgement of Light",
        ids: [20185, 20344, 20345, 20346],
        icon: "spell_holy_healingaura",
        category: "Paladin Judgements",
        color: "#f1c40f"
    },
    {
        name: "Judgement of the Crusader",
        ids: [21183, 20300, 20301, 20302, 20303],
        icon: "spell_holy_holysmite",
        category: "Paladin Judgements",
        color: "#f39c12"
    },
    {
        name: "Judgement of Fury",
        ids: [20232, 20414],
        icon: "spell_holy_retributionaura",
        category: "Paladin Judgements",
        color: "#e67e22"
    },
    {
        name: "Demoralizing Shout",
        ids: [1160, 6190, 11554, 11555, 11556],
        icon: "ability_warrior_warcry",
        category: "Mitigation",
        color: "#e74c3c"
    },
    {
        name: "Demoralizing Roar",
        ids: [99, 1735, 9490, 9747, 9898],
        icon: "ability_druid_demoralizingroar",
        category: "Mitigation",
        color: "#e74c3c"
    },
    {
        name: "Thunder Clap",
        ids: [6343, 8198, 8204, 8205, 11580, 11581],
        icon: "spell_nature_thunderclap",
        category: "Mitigation",
        color: "#3498db"
    },
    {
        name: "Improved Scorch",
        ids: [22959],
        icon: "spell_fire_soulburn",
        category: "Spell Vulnerability",
        color: "#e67e22"
    },
    {
        name: "Winter's Chill",
        ids: [12579, 28592, 28593, 28594, 28595],
        icon: "spell_frost_chillingblast",
        category: "Spell Vulnerability",
        color: "#3498db"
    },
    {
        name: "Shadow Weaving",
        ids: [15257, 15258],
        icon: "spell_shadow_blackplague",
        category: "Spell Vulnerability",
        color: "#8e44ad"
    },
    {
        name: "Stormstrike",
        ids: [17364],
        icon: "ability_shaman_stormstrike",
        category: "Spell Vulnerability",
        color: "#3498db"
    },
    {
        name: "Gift of Arthas",
        ids: [11374],
        icon: "spell_nature_nullifydisease",
        category: "Mitigation",
        color: "#9b59b6"
    },
    {
        name: "Vindication",
        ids: [440667],
        icon: "spell_holy_vindication",
        category: "Mitigation",
        color: "#f39c12"
    },
    {
        name: "Shadow Vulnerability",
        ids: [17794],
        icon: "spell_shadow_shadowbolt",
        category: "Spell Vulnerability",
        color: "#8e44ad"
    },
    {
        name: "Hemorrhage",
        ids: [16511],
        icon: "spell_shadow_lifedrain",
        category: "Physical Amplification",
        color: "#c0392b"
    },
    {
        name: "Hunter's Mark",
        ids: [1130, 14323, 14324, 14325],
        icon: "ability_hunter_snipershot",
        category: "Physical Amplification",
        color: "#e67e22"
    },
    {
        name: "Insect Swarm",
        ids: [5570, 24974, 24975, 24976, 24977],
        icon: "spell_nature_insectswarm",
        category: "Mitigation",
        color: "#27ae60"
    },
    {
        name: "Curse of Weakness",
        ids: [702, 1108, 6205, 7646, 11707, 11708],
        icon: "spell_shadow_curseofmannoroth",
        category: "Mitigation",
        color: "#9b59b6"
    },
    {
        name: "Curse of Tongues",
        ids: [1714, 11719],
        icon: "spell_shadow_curseoftounges",
        category: "Mitigation",
        color: "#8e44ad"
    }
];

export const TRACKED_RAID_BUFFS = [
    // Core for ALL
    {
        name: "Power Word: Fortitude",
        ids: [1243, 1244, 1245, 2791, 10937, 10938, 21562, 21564],
        icon: "spell_holy_wordfortitude",
        category: "Raid Buffs",
        onlyIfApplied: false,
        isRelevantFor: () => true
    },
    {
        name: "Mark of the Wild",
        ids: [1126, 5232, 6756, 5234, 8907, 9884, 9885, 21849, 21850],
        icon: "spell_nature_regeneration",
        category: "Raid Buffs",
        onlyIfApplied: false,
        isRelevantFor: () => true
    },
    {
        name: "Blessing of Kings",
        ids: [20217, 25898],
        icon: "spell_magic_greaterblessingofkings",
        category: "Paladin Blessings",
        onlyIfApplied: false,
        isRelevantFor: () => true
    },
    // Core for Mana Users (excludes Warrior, Rogue, Druid-Feral)
    {
        name: "Arcane Intellect",
        ids: [1459, 1460, 1461, 10156, 10157, 23028],
        icon: "spell_holy_arcaneintellect",
        category: "Raid Buffs",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || MANA_SPECS.has(spec)
    },
    {
        name: "Blessing of Wisdom",
        ids: [19742, 19850, 19852, 19853, 19854, 25894, 25918],
        icon: "spell_holy_greaterblessingofwisdom",
        category: "Paladin Blessings",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || MANA_SPECS.has(spec)
    },
    {
        name: "Mana Spring Totem",
        ids: [5677, 10491, 10493, 10494, 10497],
        icon: "spell_nature_manaregentotem",
        category: "Shaman Totems",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || MANA_SPECS.has(spec)
    },
    // Core for Healers & Casters
    {
        name: "Divine Spirit",
        ids: [14752, 14818, 14819, 27841, 27681],
        icon: "spell_holy_divinespirit",
        category: "Raid Buffs",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || CASTER_HEALER_SPECS.has(spec)
    },
    // Core for Physical / Melee / Tanks / Hunters
    {
        name: "Blessing of Might",
        ids: [19740, 19834, 19835, 19836, 19837, 19838, 25291, 25782, 25916],
        icon: "spell_holy_greaterblessingofkings",
        category: "Paladin Blessings",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || PHYSICAL_SPECS.has(spec)
    },
    {
        name: "Battle Shout",
        ids: [6673, 5242, 6192, 11549, 11550, 11551, 25289],
        icon: "ability_warrior_battleshout",
        category: "Auras",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || MELEE_SPECS.has(spec)
    },
    {
        name: "Strength of Earth Totem",
        ids: [8076, 8162, 8163, 10441, 10442, 25362],
        icon: "spell_nature_earthbindtotem",
        category: "Shaman Totems",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || MELEE_SPECS.has(spec)
    },
    {
        name: "Windfury Totem",
        ids: [8512, 10610, 10613, 10614],
        icon: "spell_nature_windfury",
        category: "Shaman Totems",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || WEAPON_MELEE_SPECS.has(spec)
    },
    {
        name: "Grace of Air Totem",
        ids: [8835, 10627, 25359],
        icon: "spell_nature_invisibilitytotem",
        category: "Shaman Totems",
        onlyIfApplied: false,
        isRelevantFor: (spec) => !spec || AGI_PHYSICAL_SPECS.has(spec)
    },
    // Situational (shown ONLY if actually applied AND relevant to the player's spec)
    {
        name: "Shadow Protection",
        ids: [976, 10957, 10958, 27683],
        icon: "spell_shadow_antishadow",
        category: "Raid Buffs",
        onlyIfApplied: true,
        isRelevantFor: () => true
    },
    {
        name: "Blessing of Sanctuary",
        ids: [20911, 20912, 20913, 20914, 25899],
        icon: "spell_holy_greaterblessingofsanctuary",
        category: "Paladin Blessings",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || TANK_SPECS.has(spec)
    },
    {
        name: "Devotion Aura",
        ids: [465, 643, 1032, 10290, 10291, 10292, 10293],
        icon: "spell_holy_devotionaura",
        category: "Auras",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || TANK_SPECS.has(spec)
    },
    {
        name: "Retribution Aura",
        ids: [7294, 10298, 10299, 10300, 10301],
        icon: "spell_holy_auraoflight",
        category: "Auras",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || TANK_SPECS.has(spec) || MELEE_SPECS.has(spec)
    },
    {
        name: "Concentration Aura",
        ids: [19746],
        icon: "spell_holy_mindsooth",
        category: "Auras",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || CASTER_HEALER_SPECS.has(spec)
    },
    {
        name: "Trueshot Aura",
        ids: [19506, 20905, 20906],
        icon: "ability_trueshot",
        category: "Auras",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || PHYSICAL_SPECS.has(spec)
    },
    {
        name: "Leader of the Pack",
        ids: [17007, 24932],
        icon: "spell_nature_unyeildingstamina",
        category: "Auras",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || PHYSICAL_SPECS.has(spec)
    },
    {
        name: "Moonkin Aura",
        ids: [24907],
        icon: "spell_nature_moonglow",
        category: "Auras",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || CASTER_HEALER_SPECS.has(spec)
    },
    {
        name: "Headmaster's Charge",
        ids: [18264],
        icon: "spell_totem_wardofdraining",
        category: "Party Buffs",
        onlyIfApplied: true,
        isRelevantFor: (spec) => !spec || CASTER_HEALER_SPECS.has(spec)
    }
];

export function processRaidDebuffsAndBuffs(fightEvents, fightInfo, allActors, targetPlayer = null, targetSpec = null) {
    const actorMap = {};
    const playerIds = new Set();
    (allActors || []).forEach(a => {
        actorMap[a.id] = a.name;
        if (a.type === 'Player') playerIds.add(a.id);
    });

    const durationMs = fightInfo ? Math.max(1, fightInfo.endTime - fightInfo.startTime) : 1;
    const fightStart = fightInfo ? fightInfo.startTime : 0;
    const fightEnd = fightInfo ? fightInfo.endTime : 0;

    // Build ID lookup maps
    const debuffMap = {};
    TRACKED_BOSS_DEBUFFS.forEach(d => {
        d.ids.forEach(id => {
            debuffMap[id] = d;
        });
    });

    const buffMap = {};
    TRACKED_RAID_BUFFS.forEach(b => {
        b.ids.forEach(id => {
            buffMap[id] = b;
        });
    });

    // ── 1. Process Boss Debuffs across all enemies ──
    const bossDebuffData = {};
    TRACKED_BOSS_DEBUFFS.forEach(d => {
        bossDebuffData[d.name] = {
            name: d.name,
            icon: d.icon,
            config: d,
            applied: false,
            count: 0,
            uptimePct: 0,
            sources: {},
            sourceSegments: {},
            sourceUptimes: {},
            isOwnedByTarget: false,
            segments: []
        };
    });

    const activeDebuffs = {}; // `${dName}_${targetID}` -> open segment
    const activeDebuffBySource = {}; // `${dName}_${targetID}` -> { srcName, seg }

    // ── 2. Process Raid/Party Buffs on Target Player (or whole raid) ──
    const raidBuffData = {};
    TRACKED_RAID_BUFFS.forEach(b => {
        raidBuffData[b.name] = {
            name: b.name,
            icon: b.icon,
            config: b,
            applied: false,
            uptimePct: 0,
            sources: {},
            segments: []
        };
    });

    const activeBuffs = {}; // `${bName}_${targetID}` -> open segment

    // Seed pre-pull buffs from combatantinfo events (fixes Paladin Blessings & Raid Buffs active at pull!)
    fightEvents.forEach(ev => {
        if (ev.type === 'combatantinfo' && Array.isArray(ev.auras)) {
            const tgt = ev.sourceID;
            const isRelevantTarget = targetPlayer ? (tgt === targetPlayer.id) : playerIds.has(tgt);
            if (!isRelevantTarget) return;

            ev.auras.forEach(aura => {
                const sid = aura.ability;
                if (!sid || !buffMap[sid]) return;
                const b = buffMap[sid];
                const key = `${b.name}_${tgt}`;
                const srcName = (aura.source && actorMap[aura.source]) ? actorMap[aura.source] : 'Pre-pull';
                const record = raidBuffData[b.name];
                record.applied = true;
                record.sources[srcName] = (record.sources[srcName] || 0) + 1;

                if (!activeBuffs[key]) {
                    const seg = { start: fightStart, end: null, target: tgt };
                    activeBuffs[key] = seg;
                    record.segments.push(seg);
                }
            });
        }
    });

    // Process regular combat events
    fightEvents.forEach(ev => {
        const t = ev.type;
        if (t === 'combatantinfo') return;
        const sid = ev.abilityGameID;
        const src = ev.sourceID;
        const tgt = ev.targetID;
        const ts = ev.timestamp;

        // Process Boss Debuffs
        if (sid && debuffMap[sid]) {
            const d = debuffMap[sid];
            const isHostileTarget = !playerIds.has(tgt);

            if (isHostileTarget) {
                const key = `${d.name}_${tgt}`;
                const srcName = actorMap[src] || (src ? `#${src}` : 'Unknown');

                if (t === 'applydebuff' || t === 'refreshdebuff') {
                    const record = bossDebuffData[d.name];
                    record.applied = true;
                    record.count++;
                    record.sources[srcName] = (record.sources[srcName] || 0) + 1;

                    if (!activeDebuffs[key]) {
                        const seg = { start: ts, end: null, target: tgt };
                        activeDebuffs[key] = seg;
                        record.segments.push(seg);
                    }

                    const prevOwner = activeDebuffBySource[key];
                    if (prevOwner && prevOwner.srcName !== srcName) {
                        prevOwner.seg.end = ts;
                        delete activeDebuffBySource[key];
                    }
                    if (!activeDebuffBySource[key]) {
                        if (!record.sourceSegments[srcName]) record.sourceSegments[srcName] = [];
                        const sSeg = { start: ts, end: null, target: tgt };
                        record.sourceSegments[srcName].push(sSeg);
                        activeDebuffBySource[key] = { srcName, seg: sSeg };
                    }
                } else if (t === 'removedebuff') {
                    if (activeDebuffs[key]) {
                        activeDebuffs[key].end = ts;
                        delete activeDebuffs[key];
                    }
                    if (activeDebuffBySource[key]) {
                        activeDebuffBySource[key].seg.end = ts;
                        delete activeDebuffBySource[key];
                    }
                }
            }
        }

        // Process Party & Raid Buffs
        if (sid && buffMap[sid]) {
            const b = buffMap[sid];
            const isRelevantTarget = targetPlayer ? (tgt === targetPlayer.id) : playerIds.has(tgt);

            if (isRelevantTarget) {
                const key = `${b.name}_${tgt}`;
                const srcName = actorMap[src] || (src ? `#${src}` : 'Unknown');

                if (t === 'applybuff' || t === 'applybuffstack' || t === 'refreshbuff') {
                    const record = raidBuffData[b.name];
                    record.applied = true;
                    record.sources[srcName] = (record.sources[srcName] || 0) + 1;

                    if (!activeBuffs[key]) {
                        const seg = { start: ts, end: null, target: tgt };
                        activeBuffs[key] = seg;
                        record.segments.push(seg);
                    }
                } else if (t === 'removebuff') {
                    if (activeBuffs[key]) {
                        activeBuffs[key].end = ts;
                        delete activeBuffs[key];
                    }
                }
            }
        }
    });

    // Close any open segments at fight end
    Object.values(activeDebuffs).forEach(seg => {
        if (seg.end === null) seg.end = fightEnd || (fightStart + durationMs);
    });
    Object.values(activeDebuffBySource).forEach(({ seg }) => {
        if (seg.end === null) seg.end = fightEnd || (fightStart + durationMs);
    });
    Object.values(activeBuffs).forEach(seg => {
        if (seg.end === null) seg.end = fightEnd || (fightStart + durationMs);
    });

    // Calculate merged uptimes
    const calcMergedPct = (segments) => {
        if (!segments || segments.length === 0) return 0;
        const sorted = segments.slice().sort((a, b) => a.start - b.start);
        const merged = [];
        for (const seg of sorted) {
            const s = Math.max(fightStart, seg.start);
            const e = Math.min(fightEnd, seg.end || fightEnd);
            if (e <= s) continue;
            if (!merged.length || s > merged[merged.length - 1].end) {
                merged.push({ start: s, end: e });
            } else {
                merged[merged.length - 1].end = Math.max(merged[merged.length - 1].end, e);
            }
        }
        const coveredMs = merged.reduce((sum, seg) => sum + (seg.end - seg.start), 0);
        return Math.min(100, Math.round((coveredMs / durationMs) * 100));
    };

    const computeUptime = (record) => {
        record.uptimePct = calcMergedPct(record.segments);
    };

    const targetName = targetPlayer ? targetPlayer.name : null;

    Object.values(bossDebuffData).forEach(d => {
        computeUptime(d);
        Object.entries(d.sourceSegments).forEach(([srcName, segs]) => {
            d.sourceUptimes[srcName] = calcMergedPct(segs);
        });
        if (targetName && d.sources[targetName] > 0) {
            const targetUptime = d.sourceUptimes[targetName] || 0;
            const targetCount = d.sources[targetName] || 0;
            let beaten = false;
            for (const [srcName, cnt] of Object.entries(d.sources)) {
                if (srcName === targetName) continue;
                const otherUptime = d.sourceUptimes[srcName] || 0;
                if (otherUptime > targetUptime || (otherUptime === targetUptime && cnt > targetCount)) {
                    beaten = true;
                    break;
                }
            }
            d.isOwnedByTarget = !beaten;
        }
    });
    Object.values(raidBuffData).forEach(computeUptime);

    // Filter raid buffs by spec relevance & hide situational buffs that were not applied
    const resolvedSpec = resolveSpecKey(targetSpec, targetPlayer ? targetPlayer.subType : null);
    const filteredRaidBuffs = {};
    Object.entries(raidBuffData).forEach(([name, b]) => {
        if (targetPlayer && resolvedSpec && typeof b.config.isRelevantFor === 'function') {
            if (!b.config.isRelevantFor(resolvedSpec)) return;
        }
        if (b.config.onlyIfApplied && (!b.applied || b.uptimePct === 0)) return;
        filteredRaidBuffs[name] = b;
    });

    return {
        bossDebuffs: bossDebuffData,
        raidBuffs: filteredRaidBuffs,
        targetPlayerName: targetName
    };
}
