// public/js/ui/raidSupportPanel.js
// Renders the Raid Support view (Active Boss Debuffs & Spec-Relevant Party/Raid Buffs).

import { escapeHtml } from '../utils.js';

export function renderRaidSupportHtml(raidSupportData) {
    const { bossDebuffs, raidBuffs, targetPlayerName } = raidSupportData;

    const activeBossDebuffs = Object.entries(bossDebuffs)
        .filter(([, d]) => d.applied && d.uptimePct > 0)
        .sort((a, b) => {
            const aOwn = a[1].isOwnedByTarget ? 1 : 0;
            const bOwn = b[1].isOwnedByTarget ? 1 : 0;
            if (bOwn !== aOwn) return bOwn - aOwn;
            return b[1].uptimePct - a[1].uptimePct;
        });

    const sortedRaidBuffs = Object.entries(raidBuffs)
        .sort((a, b) => {
            const aApplied = (a[1].applied && a[1].uptimePct > 0) ? 1 : 0;
            const bApplied = (b[1].applied && b[1].uptimePct > 0) ? 1 : 0;
            if (bApplied !== aApplied) return bApplied - aApplied;
            if (b[1].uptimePct !== a[1].uptimePct) return b[1].uptimePct - a[1].uptimePct;
            return a[0].localeCompare(b[0]);
        });

    let html = `
        <div class="rs-wrapper">
            <div class="rs-header">
                <div class="rs-title">🛡️ RAID SUPPORT</div>
                <div class="rs-badge">Not Graded</div>
            </div>

            <!-- SECTION 1: BOSS DEBUFFS (Only applied > 0% uptime) -->
            <div class="rs-section">
                <div class="rs-section-title">BOSS DEBUFFS</div>`;

    if (activeBossDebuffs.length === 0) {
        html += `<div class="cd-empty" style="padding: 12px 14px;">No tracked boss debuffs detected on this encounter.</div>`;
    } else {
        activeBossDebuffs.forEach(([name, d]) => {
            const isOwn = !!d.isOwnedByTarget;
            const barWidth = Math.max(2, d.uptimePct);
            const sourceEntries = Object.entries(d.sources);
            const sourceListTitle = sourceEntries
                .map(([src, cnt]) => `${src} (${cnt}x)`)
                .join(', ');
            const sourceListHtml = sourceEntries
                .map(([src, cnt]) => {
                    const label = `${escapeHtml(src)} (${cnt}x)`;
                    return (targetPlayerName && src === targetPlayerName)
                        ? `<span class="rs-source-self">${label}</span>`
                        : label;
                })
                .join(', ');
            const ownBadgeHtml = isOwn ? `<span class="rs-own-badge">YOU</span>` : '';

            html += `
                <div class="rs-row applied${isOwn ? ' rs-own' : ''}">
                    <div class="rs-left">
                        <div class="rs-status-icon rs-status-check">✓</div>
                        <img class="rs-spell-icon" src="/api/icon/${d.config.icon}.jpg" onerror="this.src='/api/icon/inv_misc_questionmark.jpg'">
                        <span class="rs-spell-name">${escapeHtml(name)}</span>
                        ${ownBadgeHtml}
                    </div>
                    <div class="rs-right">
                        <div class="rs-bar-wrap">
                            <div class="rs-bar-track">
                                <div class="rs-bar-fill" style="width: ${barWidth}%; background: ${d.config.color || '#10b981'};"></div>
                            </div>
                            <div class="rs-uptime-text" style="color: ${d.config.color || '#10b981'};">${d.uptimePct}% uptime</div>
                        </div>
                        <div class="rs-sources" title="${escapeHtml(sourceListTitle)}">${sourceListHtml}</div>
                    </div>
                </div>
            `;
        });
    }

    html += `
            </div>

            <!-- SECTION 2: PARTY & RAID BUFFS (Filtered by class/spec relevance) -->
            <div class="rs-section">
                <div class="rs-section-title">PARTY & RAID BUFFS</div>`;

    if (sortedRaidBuffs.length === 0) {
        html += `<div class="cd-empty" style="padding: 12px 14px;">No relevant party or raid buffs tracked for this spec.</div>`;
    } else {
        sortedRaidBuffs.forEach(([name, b]) => {
            const isApplied = b.applied && b.uptimePct > 0;
            const statusIcon = isApplied
                ? `<div class="rs-status-icon rs-status-check">✓</div>`
                : `<div class="rs-status-icon rs-status-cross">✕</div>`;

            let rightHtml = '';
            if (isApplied) {
                const barWidth = Math.max(2, b.uptimePct);
                const sourceList = Object.entries(b.sources)
                    .map(([src, cnt]) => `${src} (${cnt}x)`)
                    .join(', ');

                rightHtml = `
                    <div class="rs-bar-wrap">
                        <div class="rs-bar-track">
                            <div class="rs-bar-fill" style="width: ${barWidth}%; background: #10b981;"></div>
                        </div>
                        <div class="rs-uptime-text" style="color: #10b981;">${b.uptimePct}% uptime</div>
                    </div>
                    <div class="rs-sources" title="${escapeHtml(sourceList)}">${escapeHtml(sourceList)}</div>
                `;
            } else {
                rightHtml = `<div class="rs-uptime-text" style="color:#555;">0% uptime</div>`;
            }

            html += `
                <div class="rs-row ${isApplied ? 'applied' : 'missing'}">
                    <div class="rs-left">
                        ${statusIcon}
                        <img class="rs-spell-icon" src="/api/icon/${b.config.icon}.jpg" onerror="this.src='/api/icon/inv_misc_questionmark.jpg'">
                        <span class="rs-spell-name">${escapeHtml(name)}</span>
                    </div>
                    <div class="rs-right">
                        ${rightHtml}
                    </div>
                </div>
            `;
        });
    }

    html += `
            </div>
        </div>
    `;

    return html;
}
