# bot/bot.py
# Discord Bot for Forever Slacker Tracker (Phase 1 MVP).

import asyncio
import datetime
import json
import logging
import os
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from wcl_watcher import (
    WCLClient,
    count_seen_reports,
    extract_log_id,
    extract_log_ids_from_message,
    init_bot_db,
    mark_report_seen,
    poll_new_reports,
    prewarm_report,
    upload_combat_log,
)

# Load .env from current directory or parent repo root (never overrides existing env vars)
load_dotenv()
_parent_env = Path(__file__).resolve().parent.parent / ".env"
if _parent_env.exists():
    load_dotenv(_parent_env, override=False)

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("forever-bot")


def _parse_int_env(name: str) -> Optional[int]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        logger.warning("Ignoring invalid integer env var %s=%r", name, raw)
        return None


def _parse_watch_channels(name: str) -> Tuple[Set[int], bool]:
    """Parse DISCORD_WATCH_LINK_CHANNELS as comma-separated IDs or 'all'/'*'."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return set(), False
    if raw.lower() in ("all", "*"):
        return set(), True
    ids: Set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            logger.warning("Ignoring invalid channel ID %r in %s", part, name)
    return ids, False


def _parse_bool_env(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _check_message_content_intent_enabled(token: str) -> bool:
    """Query Discord application flags so we only request Message Content Intent when enabled."""
    if not token:
        return False
    req = urllib.request.Request(
        "https://discord.com/api/v10/applications/@me",
        headers={
            "Authorization": f"Bot {token}",
            "User-Agent": "ForeverSlackerTracker/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            app = json.loads(resp.read().decode("utf-8"))
            flags = int(app.get("flags", 0))
            return bool(flags & ((1 << 18) | (1 << 19)))
    except Exception as exc:
        logger.warning("Could not inspect Discord application flags: %s", exc)
        return False


def _format_duration(duration_ms: int) -> str:
    total_sec = max(0, int(duration_ms // 1000))
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {seconds:02d}s"


def _get_log_attachments(message: discord.Message) -> List[discord.Attachment]:
    return [
        att for att in (message.attachments or [])
        if att.filename.lower().endswith((".txt", ".zip"))
    ]


# Configuration
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
DISCORD_GUILD_ID = _parse_int_env("DISCORD_GUILD_ID")
DISCORD_LOG_CHANNEL_ID = _parse_int_env("DISCORD_LOG_CHANNEL_ID")
WATCH_LINK_CHANNELS, WATCH_ALL_CHANNELS = _parse_watch_channels("DISCORD_WATCH_LINK_CHANNELS")

PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:3000").strip().rstrip("/")
INTERNAL_WEB_URL = os.environ.get("INTERNAL_WEB_URL", "http://forever-web:3000").strip().rstrip("/")
BOT_DB_PATH = os.environ.get("BOT_DB_PATH", "/app/data/bot_state.sqlite").strip()

WATCH_INTERVAL_SECONDS = max(60, _parse_int_env("WATCH_INTERVAL_SECONDS") or 300)
WATCH_SEED_EXISTING = _parse_bool_env("WATCH_SEED_EXISTING", default=True)

wcl_client = WCLClient(
    client_id=os.environ.get("WCL_CLIENT_ID"),
    client_secret=os.environ.get("WCL_CLIENT_SECRET"),
    api_base=os.environ.get("WCL_API_BASE", "https://www.warcraftlogs.com"),
    guild_id=_parse_int_env("WCL_GUILD_ID"),
    guild_name=os.environ.get("WCL_GUILD_NAME"),
    server_slug=os.environ.get("WCL_GUILD_SERVER_SLUG"),
    server_region=os.environ.get("WCL_GUILD_SERVER_REGION"),
)

GOLD_COLOR = 0xD4AF37

# Mostly Functional custom Peepo emojis (no standard Unicode emojis in bot output)
PEEPO_LUPA = "<:lupapepo:1445035115523870781>"
PEEPO_OK = "<:okpepo:1445035284835074200>"
PEEPO_SAD = "<:sadpepo:1445035229331853404>"
PEEPO_DUMB = "<:dumbpepo:1445035266237530296>"
PEEPO_HMM = "<:hmmpepo:1445035147857498142>"

EMOJI_LUPA = discord.PartialEmoji(name="lupapepo", id=1445035115523870781)
EMOJI_OK = discord.PartialEmoji(name="okpepo", id=1445035284835074200)
EMOJI_SAD = discord.PartialEmoji(name="sadpepo", id=1445035229331853404)
EMOJI_HMM = discord.PartialEmoji(name="hmmpepo", id=1445035147857498142)


def _format_fight_time(duration_ms: int) -> str:
    total_sec = max(0, int(duration_ms // 1000))
    minutes, seconds = divmod(total_sec, 60)
    return f"{minutes}:{seconds:02d}"


def build_report_embed(
    log_id: str,
    summary: Dict[str, Any],
    source_label: str = "Manual Audit",
) -> Tuple[discord.Embed, discord.ui.View]:
    """Create a rich raid-audit Discord embed and link buttons using Peepo emojis only."""
    report_url = f"{PUBLIC_BASE_URL}/report/{log_id}"
    wcl_url = f"https://forever.warcraftlogs.com/reports/{log_id}"
    crest_url = f"{PUBLIC_BASE_URL}/images/forever_crest.jpg?v=3.4.5"
    is_demo = log_id.lower() == "demo"
    is_local = log_id.startswith("local_")
    hide_wcl = is_demo or is_local

    kills = int(summary.get("boss_kills") or 0)
    wipes = int(summary.get("boss_wipes") or 0)
    if kills > 0 and wipes == 0:
        embed_color = 0xF1C40F
    elif kills == 0 and wipes > 0:
        embed_color = 0xE74C3C
    else:
        embed_color = GOLD_COLOR

    zone = summary.get("zone") or "Unknown Zone"
    player_count = int(summary.get("player_count") or 0)
    span_ms = int(summary.get("raid_span_ms") or summary.get("duration_ms") or 0)
    dur_label = _format_duration(span_ms) if span_ms > 0 else "N/A"

    link_line = f"[**Open Full Slacker Audit**]({report_url})"
    if not hide_wcl:
        link_line += f" · [**Warcraft Logs**]({wcl_url})"

    embed = discord.Embed(
        title=summary.get("title") or f"Report {log_id}",
        url=report_url,
        description=(
            f"**{zone}** · **{player_count} raiders** · **{dur_label}**\n"
            f"{link_line}"
        ),
        color=embed_color,
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    embed.set_author(
        name="Forever Slacker Tracker · Raid Audit",
        url=PUBLIC_BASE_URL,
        icon_url=crest_url,
    )
    embed.set_thumbnail(url=crest_url)

    # 3-column summary row
    if kills > 0 and wipes == 0:
        boss_val = f"{PEEPO_OK} **{kills}** kill{'s' if kills != 1 else ''}\nClean clear"
    elif kills > 0 and wipes > 0:
        boss_val = f"**{kills}** kill{'s' if kills != 1 else ''}\n**{wipes}** wipe{'s' if wipes != 1 else ''}"
    elif kills == 0 and wipes > 0:
        boss_val = f"{PEEPO_SAD} **0** kills\n**{wipes}** wipe{'s' if wipes != 1 else ''}"
    else:
        boss_val = "Trash / No bosses"
    embed.add_field(name="Boss Progress", value=boss_val, inline=True)

    deaths = int(summary.get("total_deaths") or 0)
    kicks = int(summary.get("interrupt_count") or 0)
    bres = int(summary.get("battle_res_count") or 0)
    combat_val = f"**{deaths}** deaths · **{kicks}** kicks"
    if bres > 0:
        combat_val += f"\n**{bres}** battle res"
    embed.add_field(name="Deaths & Cuts", value=combat_val, inline=True)

    # Per-boss breakdown
    boss_encounters = summary.get("boss_encounters") or []
    if boss_encounters:
        lines: List[str] = []
        for enc in boss_encounters[:10]:
            bname = enc.get("name", "Boss")
            bwipes = int(enc.get("wipes") or 0)
            kill_ms = enc.get("kill_ms")
            if enc.get("killed"):
                meta_parts = []
                if kill_ms:
                    meta_parts.append(_format_fight_time(int(kill_ms)))
                if bwipes > 0:
                    meta_parts.append(f"{bwipes}w")
                meta = f" *({' · '.join(meta_parts)})*" if meta_parts else ""
                lines.append(f"{PEEPO_OK} **{bname}**{meta}")
            else:
                lines.append(f"{PEEPO_SAD} **{bname}** *({bwipes}w)*")
        if len(boss_encounters) > 10:
            lines.append(f"*…and {len(boss_encounters) - 10} more encounters*")
        enc_text = "\n".join(lines)[:1000]
        embed.add_field(name="Encounters", value=enc_text, inline=False)

    # Alfombras (top deaths)
    top_deaths = summary.get("top_deaths") or []
    if top_deaths:
        deaths_str = ", ".join(f"**{name}** (×{cnt})" for name, cnt in top_deaths)
        embed.add_field(name="Alfombras", value=f"{PEEPO_SAD} {deaths_str}"[:1000], inline=False)

    embed.set_footer(text=f"Forever Slacker Tracker · {source_label} · Report {log_id}")

    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label="Open Slacker Tracker",
            url=report_url,
            style=discord.ButtonStyle.link,
            emoji=EMOJI_LUPA,
        )
    )
    if not hide_wcl:
        view.add_item(
            discord.ui.Button(
                label="Warcraft Logs",
                url=wcl_url,
                style=discord.ButtonStyle.link,
            )
        )
    return embed, view


class ForeverBot(commands.Bot):
    def __init__(self, enable_message_content: bool = False) -> None:
        intents = discord.Intents.default()
        self.chat_listener_active = bool((WATCH_LINK_CHANNELS or WATCH_ALL_CHANNELS) and enable_message_content)
        if self.chat_listener_active:
            intents.message_content = True
            scope = "ALL visible channels" if WATCH_ALL_CHANNELS else str(sorted(WATCH_LINK_CHANNELS))
            logger.info("Message Content Intent enabled — auto-detecting log links/files in: %s", scope)
        elif WATCH_LINK_CHANNELS or WATCH_ALL_CHANNELS:
            logger.warning(
                "DISCORD_WATCH_LINK_CHANNELS is configured, but Message Content Intent is NOT enabled "
                "in the Discord Developer Portal yet. Enable it and restart forever-bot for automatic "
                "chat message detection. Right-click -> Apps -> 'Analyze in Slacker Tracker' works immediately."
            )

        super().__init__(command_prefix="!", intents=intents)
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.in_flight_logs: Set[str] = set()
        self.watch_lock = asyncio.Lock()
        self.last_watch_check: Optional[datetime.datetime] = None
        self.last_watch_error: Optional[str] = None
        self.last_watch_status: str = "Not run yet"

    def watcher_enabled(self) -> bool:
        return bool(DISCORD_LOG_CHANNEL_ID and wcl_client.is_configured())

    def _is_watched_channel(self, channel_id: int) -> bool:
        if WATCH_ALL_CHANNELS:
            return True
        return channel_id in WATCH_LINK_CHANNELS

    async def setup_hook(self) -> None:
        init_bot_db(BOT_DB_PATH)
        self.http_session = aiohttp.ClientSession()

        # Sync slash & context menu commands quickly to a single guild when provided, else globally
        if DISCORD_GUILD_ID:
            guild_obj = discord.Object(id=DISCORD_GUILD_ID)
            self.tree.copy_global_to(guild=guild_obj)
            synced = await self.tree.sync(guild=guild_obj)
            logger.info("Synced %d app command(s) to guild %s", len(synced), DISCORD_GUILD_ID)
        else:
            synced = await self.tree.sync()
            logger.info("Synced %d global app command(s)", len(synced))

        if self.watcher_enabled():
            logger.info(
                "Starting WCL guild watcher for %s every %ss -> channel %s",
                wcl_client.describe_target(),
                WATCH_INTERVAL_SECONDS,
                DISCORD_LOG_CHANNEL_ID,
            )
            self.watcher_loop.change_interval(seconds=WATCH_INTERVAL_SECONDS)
            self.watcher_loop.start()
        else:
            logger.info("WCL guild watcher disabled (missing DISCORD_LOG_CHANNEL_ID, WCL credentials, or guild target).")

    async def close(self) -> None:
        if self.watcher_loop.is_running():
            self.watcher_loop.cancel()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id if self.user else "?")

    async def _resolve_log_channel(self) -> Optional[discord.abc.Messageable]:
        if not DISCORD_LOG_CHANNEL_ID:
            return None
        channel = self.get_channel(DISCORD_LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(DISCORD_LOG_CHANNEL_ID)
            except Exception as exc:
                logger.error("Failed to fetch log channel %s: %s", DISCORD_LOG_CHANNEL_ID, exc)
                return None
        return channel  # type: ignore[return-value]

    async def run_watch_cycle(self) -> str:
        """Poll Warcraft Logs for new guild reports, pre-warm cache, and post to Discord."""
        if not self.watcher_enabled():
            return "Watcher is disabled. Configure WCL credentials, guild target, and DISCORD_LOG_CHANNEL_ID."
        if self.http_session is None:
            return "HTTP session is not ready."

        async with self.watch_lock:
            self.last_watch_check = datetime.datetime.now(datetime.timezone.utc)
            try:
                new_reports, seeded = await poll_new_reports(
                    self.http_session,
                    wcl_client,
                    BOT_DB_PATH,
                    seed_existing=WATCH_SEED_EXISTING,
                )
            except Exception as exc:
                self.last_watch_error = str(exc)
                self.last_watch_status = f"Error: {exc}"
                logger.exception("WCL watcher poll failed")
                return f"Poll failed: {exc}"

            self.last_watch_error = None
            if seeded:
                cnt = count_seen_reports(BOT_DB_PATH)
                msg = f"Initial seed complete ({cnt} existing report(s) marked as seen without posting)."
                self.last_watch_status = msg
                logger.info(msg)
                return msg

            if not new_reports:
                msg = "No new guild reports found."
                self.last_watch_status = msg
                return msg

            channel = await self._resolve_log_channel()
            if channel is None:
                msg = f"Could not access DISCORD_LOG_CHANNEL_ID={DISCORD_LOG_CHANNEL_ID}."
                self.last_watch_error = msg
                self.last_watch_status = msg
                return msg

            posted_count = 0
            errors = 0
            for rep in new_reports:
                code = rep["code"]
                zone_obj = rep.get("zone") or {}
                zone_name = zone_obj.get("name", "") if isinstance(zone_obj, dict) else ""
                try:
                    summary = await prewarm_report(self.http_session, INTERNAL_WEB_URL, code)
                    embed, view = build_report_embed(code, summary, source_label="Guild Auto-Watcher")
                    await channel.send(embed=embed, view=view)
                    mark_report_seen(
                        BOT_DB_PATH,
                        code=code,
                        title=summary.get("title") or rep.get("title") or "",
                        zone_name=summary.get("zone") or zone_name,
                        start_time=int(rep.get("startTime") or 0),
                        posted=1,
                    )
                    posted_count += 1
                    logger.info("Auto-posted new guild report %s", code)
                except Exception as exc:
                    errors += 1
                    logger.exception("Failed to process new guild report %s: %s", code, exc)

            msg = f"Processed {len(new_reports)} new report(s): {posted_count} posted, {errors} failed."
            self.last_watch_status = msg
            return msg

    @tasks.loop(seconds=300)
    async def watcher_loop(self) -> None:
        await self.run_watch_cycle()

    @watcher_loop.before_loop
    async def _before_watcher_loop(self) -> None:
        await self.wait_until_ready()

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not self.chat_listener_active:
            return
        if not self._is_watched_channel(message.channel.id):
            return
        if self.http_session is None:
            return

        codes = extract_log_ids_from_message(message.content)
        if codes:
            for log_id in codes:
                if log_id in self.in_flight_logs:
                    continue
                self.in_flight_logs.add(log_id)
                try:
                    try:
                        await message.add_reaction(EMOJI_HMM)
                    except discord.HTTPException:
                        pass

                    summary = await prewarm_report(self.http_session, INTERNAL_WEB_URL, log_id)
                    embed, view = build_report_embed(
                        log_id,
                        summary,
                        source_label=f"Shared by {message.author.display_name}",
                    )
                    await message.reply(embed=embed, view=view, mention_author=False)

                    try:
                        if self.user:
                            await message.remove_reaction(EMOJI_HMM, self.user)
                        await message.add_reaction(EMOJI_OK)
                    except discord.HTTPException:
                        pass
                except Exception as exc:
                    logger.warning("Auto-analyze failed for %s: %s", log_id, exc)
                    try:
                        if self.user:
                            await message.remove_reaction(EMOJI_HMM, self.user)
                        await message.add_reaction(EMOJI_SAD)
                    except discord.HTTPException:
                        pass
                    await message.reply(
                        f"Could not analyze report `{log_id}`: {exc}",
                        mention_author=False,
                    )
                finally:
                    self.in_flight_logs.discard(log_id)
            return

        log_files = _get_log_attachments(message)
        if log_files:
            att = log_files[0]
            try:
                try:
                    await message.add_reaction(EMOJI_HMM)
                except discord.HTTPException:
                    pass
                file_bytes = await att.read()
                log_id, summary = await upload_combat_log(
                    self.http_session,
                    INTERNAL_WEB_URL,
                    file_bytes,
                    att.filename,
                )
                embed, view = build_report_embed(
                    log_id,
                    summary,
                    source_label=f"Local Upload by {message.author.display_name}",
                )
                await message.reply(embed=embed, view=view, mention_author=False)
                try:
                    if self.user:
                        await message.remove_reaction(EMOJI_HMM, self.user)
                    await message.add_reaction(EMOJI_OK)
                except discord.HTTPException:
                    pass
            except Exception as exc:
                logger.warning("Local log upload failed for %s: %s", att.filename, exc)
                try:
                    if self.user:
                        await message.remove_reaction(EMOJI_HMM, self.user)
                    await message.add_reaction(EMOJI_SAD)
                except discord.HTTPException:
                    pass
                await message.reply(
                    f"Could not parse `{att.filename}`: {exc}",
                    mention_author=False,
                )


def register_commands(bot: ForeverBot) -> None:
    @bot.tree.command(
        name="audit",
        description="Analyze and cache a Warcraft Logs report on Forever Slacker Tracker",
    )
    @app_commands.describe(
        log="Warcraft Logs report URL, report code, or 'demo'",
        refresh="Bypass the server cache and re-fetch from Warcraft Logs",
    )
    async def audit_command(
        interaction: discord.Interaction,
        log: str,
        refresh: bool = False,
    ) -> None:
        log_id = extract_log_id(log, allow_bare=True)
        if not log_id:
            await interaction.response.send_message(
                "Invalid Warcraft Logs URL or report code. Example: `/audit log:https://forever.warcraftlogs.com/reports/AbCdEf123456`",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        if bot.http_session is None:
            await interaction.followup.send("Bot HTTP session is not ready yet. Please try again shortly.")
            return

        try:
            summary = await prewarm_report(
                bot.http_session,
                INTERNAL_WEB_URL,
                log_id,
                bypass_cache=refresh,
            )
            embed, view = build_report_embed(
                log_id,
                summary,
                source_label="Refreshed Audit" if refresh else "Slash Command /audit",
            )
            await interaction.followup.send(embed=embed, view=view)
        except Exception as exc:
            logger.warning("/audit failed for %s: %s", log_id, exc)
            await interaction.followup.send(f"Failed to analyze `{log_id}`: {exc}")

    @bot.tree.command(name="ping", description="Check Discord latency and forever-web backend health")
    async def ping_command(interaction: discord.Interaction) -> None:
        ws_ms = round(bot.latency * 1000)
        web_status = "Unavailable"
        if bot.http_session is not None:
            try:
                async with bot.http_session.get(
                    f"{INTERNAL_WEB_URL}/health",
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        web_status = f"OK (DB: {data.get('db', 'ok')})"
                    else:
                        web_status = f"HTTP {resp.status}"
            except Exception as exc:
                web_status = f"Error: {exc}"

        embed = discord.Embed(title="Forever Slacker Tracker Bot", color=GOLD_COLOR)
        embed.add_field(name="Discord Gateway", value=f"{ws_ms} ms", inline=True)
        embed.add_field(name="Web Backend", value=web_status, inline=True)
        embed.add_field(
            name="Chat Auto-Detect",
            value="Active" if bot.chat_listener_active else "Waiting for Message Content Intent",
            inline=True,
        )
        embed.add_field(name="Public URL", value=PUBLIC_BASE_URL, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(
        name="upload",
        description="Upload and analyze a WoWCombatLog .txt or .zip directly without Warcraft Logs",
    )
    @app_commands.describe(file="WoWCombatLog .txt or .zip archive")
    async def upload_command(
        interaction: discord.Interaction,
        file: discord.Attachment,
    ) -> None:
        if not file.filename.lower().endswith((".txt", ".zip")):
            await interaction.response.send_message(
                "Please attach a `.txt` or `.zip` WoW combat log file.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        if bot.http_session is None:
            await interaction.followup.send("Bot HTTP session is not ready yet. Please try again shortly.")
            return

        try:
            file_bytes = await file.read()
            log_id, summary = await upload_combat_log(
                bot.http_session,
                INTERNAL_WEB_URL,
                file_bytes,
                file.filename,
            )
            embed, view = build_report_embed(
                log_id,
                summary,
                source_label=f"Local Upload by {interaction.user.display_name}",
            )
            await interaction.followup.send(embed=embed, view=view)
        except Exception as exc:
            logger.warning("/upload failed for %s: %s", file.filename, exc)
            await interaction.followup.send(f"Failed to parse `{file.filename}`: {exc}")

    @bot.tree.context_menu(name="Analyze in Slacker Tracker")
    async def analyze_message_context(
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        codes = extract_log_ids_from_message(message.content)
        if not codes:
            log_files = _get_log_attachments(message)
            if log_files:
                att = log_files[0]
                await interaction.response.defer(thinking=True)
                if bot.http_session is None:
                    await interaction.followup.send("Bot HTTP session is not ready yet. Please try again shortly.")
                    return
                try:
                    file_bytes = await att.read()
                    log_id, summary = await upload_combat_log(
                        bot.http_session,
                        INTERNAL_WEB_URL,
                        file_bytes,
                        att.filename,
                    )
                    embed, view = build_report_embed(
                        log_id,
                        summary,
                        source_label=f"Local Upload by {interaction.user.display_name}",
                    )
                    await interaction.followup.send(embed=embed, view=view)
                except Exception as exc:
                    logger.warning("Context menu upload failed for %s: %s", att.filename, exc)
                    await interaction.followup.send(f"Failed to parse `{att.filename}`: {exc}")
                return
            await interaction.response.send_message(
                "No Warcraft Logs URL or combat log file found in that message.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        if bot.http_session is None:
            await interaction.followup.send("Bot HTTP session is not ready yet. Please try again shortly.")
            return

        log_id = codes[0]
        try:
            summary = await prewarm_report(bot.http_session, INTERNAL_WEB_URL, log_id)
            embed, view = build_report_embed(
                log_id,
                summary,
                source_label=f"Requested by {interaction.user.display_name}",
            )
            await interaction.followup.send(embed=embed, view=view)
        except Exception as exc:
            logger.warning("Context menu audit failed for %s: %s", log_id, exc)
            await interaction.followup.send(f"Failed to analyze `{log_id}`: {exc}")

    watch_group = app_commands.Group(name="watch", description="Guild Warcraft Logs auto-watcher controls")

    @watch_group.command(name="status", description="Show current WCL guild watcher configuration and state")
    async def watch_status_command(interaction: discord.Interaction) -> None:
        enabled = bot.watcher_enabled()
        seen_count = count_seen_reports(BOT_DB_PATH)
        last_check = (
            f"<t:{int(bot.last_watch_check.timestamp())}:R>"
            if bot.last_watch_check
            else "Never"
        )

        embed = discord.Embed(
            title="Guild Auto-Watcher Status",
            color=0x2ECC71 if enabled else 0x95A5A6,
        )
        embed.add_field(name="Enabled", value="Yes" if enabled else "No", inline=True)
        embed.add_field(name="Target", value=wcl_client.describe_target(), inline=True)
        embed.add_field(name="Interval", value=f"{WATCH_INTERVAL_SECONDS}s", inline=True)
        embed.add_field(
            name="Log Channel",
            value=f"<#{DISCORD_LOG_CHANNEL_ID}>" if DISCORD_LOG_CHANNEL_ID else "Not set",
            inline=True,
        )
        embed.add_field(name="Tracked Reports", value=str(seen_count), inline=True)
        embed.add_field(name="Last Check", value=last_check, inline=True)
        embed.add_field(name="Last Result", value=bot.last_watch_status[:1000], inline=False)
        if bot.last_watch_error:
            embed.add_field(name="Last Error", value=bot.last_watch_error[:1000], inline=False)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @watch_group.command(name="check", description="Trigger an immediate check for new guild Warcraft Logs reports")
    async def watch_check_command(interaction: discord.Interaction) -> None:
        perms = interaction.permissions
        in_log_channel = bool(DISCORD_LOG_CHANNEL_ID and interaction.channel_id == DISCORD_LOG_CHANNEL_ID)
        if not (in_log_channel or perms.manage_guild or perms.manage_messages):
            await interaction.response.send_message(
                "You need `Manage Server` or `Manage Messages` permission (or run this inside the configured log channel).",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await bot.run_watch_cycle()
        await interaction.followup.send(result, ephemeral=True)

    bot.tree.add_command(watch_group)


def main() -> None:
    if not DISCORD_BOT_TOKEN:
        raise SystemExit("DISCORD_BOT_TOKEN is not set. Add it to your .env file before starting forever-bot.")

    has_msg_intent = False
    if WATCH_LINK_CHANNELS or WATCH_ALL_CHANNELS:
        has_msg_intent = _check_message_content_intent_enabled(DISCORD_BOT_TOKEN)

    bot = ForeverBot(enable_message_content=has_msg_intent)
    register_commands(bot)
    bot.run(DISCORD_BOT_TOKEN)


if __name__ == "__main__":
    main()
