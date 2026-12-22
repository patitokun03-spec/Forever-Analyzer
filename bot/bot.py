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


def build_report_embed(
    log_id: str,
    summary: Dict[str, Any],
    source_label: str = "Manual Audit",
) -> Tuple[discord.Embed, discord.ui.View]:
    """Create a rich dark-gold Discord embed and link buttons for a cached report."""
    report_url = f"{PUBLIC_BASE_URL}/report/{log_id}"
    is_demo = log_id.lower() == "demo"

    embed = discord.Embed(
        title=summary.get("title") or f"Report {log_id}",
        url=report_url,
        description="Cached and ready to inspect on **Forever Slacker Tracker**.",
        color=GOLD_COLOR,
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )

    embed.add_field(name="Zone", value=summary.get("zone") or "Unknown", inline=True)
    embed.add_field(
        name="Bosses",
        value=f"{summary.get('boss_kills', 0)} kills / {summary.get('boss_wipes', 0)} wipes",
        inline=True,
    )
    embed.add_field(name="Players", value=str(summary.get("player_count", 0)), inline=True)

    duration_ms = int(summary.get("duration_ms") or 0)
    if duration_ms > 0:
        embed.add_field(name="Combat Time", value=_format_duration(duration_ms), inline=True)

    embed.add_field(name="Report ID", value=f"`{log_id}`", inline=True)
    embed.add_field(name="Events Cached", value=f"{summary.get('event_count', 0):,}", inline=True)

    killed_bosses = summary.get("killed_bosses") or []
    if killed_bosses:
        boss_preview = ", ".join(killed_bosses[:8])
        if len(killed_bosses) > 8:
            boss_preview += f" (+{len(killed_bosses) - 8} more)"
        embed.add_field(name="Defeated Bosses", value=boss_preview, inline=False)

    embed.set_footer(text=f"Forever Slacker Tracker · {source_label}")

    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label="Open Slacker Tracker",
            url=report_url,
            style=discord.ButtonStyle.link,
        )
    )
    if not is_demo:
        view.add_item(
            discord.ui.Button(
                label="Warcraft Logs",
                url=f"https://www.warcraftlogs.com/reports/{log_id}",
                style=discord.ButtonStyle.link,
            )
        )
    return embed, view


class ScanConfirmView(discord.ui.View):
    """Author-only confirmation prompt before scanning and publishing a shared report."""

    def __init__(
        self,
        bot_ref: "ForeverBot",
        author_id: int,
        log_id: str,
        target_channel: discord.abc.Messageable,
        source_message: Optional[discord.Message] = None,
        is_dm: bool = False,
        is_ephemeral: bool = False,
        timeout: float = 120.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot_ref = bot_ref
        self.author_id = author_id
        self.log_id = log_id
        self.target_channel = target_channel
        self.source_message = source_message
        self.is_dm = is_dm
        self.is_ephemeral = is_ephemeral
        self.handled = False
        self.prompt_message: Optional[discord.Message] = None

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who shared this log can confirm the scan.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Yes, scan & publish", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if self.handled:
            await interaction.response.send_message("This request has already been handled.", ephemeral=True)
            return
        if self.log_id in self.bot_ref.in_flight_logs:
            await interaction.response.send_message(
                f"Report `{self.log_id}` is already being scanned.",
                ephemeral=True,
            )
            return

        self.handled = True
        self._disable_all()
        await interaction.response.edit_message(
            content=f"⏳ Scanning and caching `{self.log_id}`...",
            view=self,
        )

        if self.bot_ref.http_session is None:
            await interaction.edit_original_response(
                content="Bot HTTP session is not ready yet. Please try again shortly.",
                view=None,
            )
            return

        self.bot_ref.in_flight_logs.add(self.log_id)
        try:
            summary = await prewarm_report(
                self.bot_ref.http_session,
                INTERNAL_WEB_URL,
                self.log_id,
            )
            embed, report_view = build_report_embed(
                self.log_id,
                summary,
                source_label=f"Requested by {interaction.user.display_name}",
            )

            # Post the public embed in the original channel
            if self.source_message is not None:
                try:
                    await self.source_message.reply(embed=embed, view=report_view, mention_author=False)
                except discord.HTTPException:
                    await self.target_channel.send(embed=embed, view=report_view)
            else:
                await self.target_channel.send(embed=embed, view=report_view)

            channel_id = getattr(self.target_channel, "id", None)
            if self.is_dm:
                target_label = f"<#{channel_id}>" if channel_id else "the channel"
                await interaction.edit_original_response(
                    content=f"✅ Scanned `{self.log_id}` and published it to {target_label}.",
                    view=None,
                )
            elif self.is_ephemeral:
                await interaction.edit_original_response(
                    content=f"✅ Scanned `{self.log_id}` and published it to the channel.",
                    view=None,
                )
            else:
                try:
                    await interaction.delete_original_response()
                except discord.HTTPException:
                    await interaction.edit_original_response(
                        content=f"✅ Published `{self.log_id}`.",
                        view=None,
                    )
        except Exception as exc:
            logger.warning("Confirmed scan failed for %s: %s", self.log_id, exc)
            await interaction.edit_original_response(
                content=f"❌ Could not scan `{self.log_id}`: {exc}",
                view=None,
            )
        finally:
            self.bot_ref.in_flight_logs.discard(self.log_id)

    @discord.ui.button(label="No, ignore", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.handled = True
        self._disable_all()
        if self.is_dm or self.is_ephemeral:
            await interaction.response.edit_message(
                content=f"❌ Scan cancelled for `{self.log_id}`.",
                view=None,
            )
        else:
            await interaction.response.defer()
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass

    async def on_timeout(self) -> None:
        if self.handled or self.prompt_message is None:
            return
        self._disable_all()
        try:
            if self.is_dm:
                await self.prompt_message.edit(
                    content=f"⌛ Confirmation expired for `{self.log_id}`.",
                    view=None,
                )
            elif not self.is_ephemeral:
                await self.prompt_message.delete()
        except discord.HTTPException:
            pass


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

    async def _send_private_notice(self, message: discord.Message, content: str) -> None:
        try:
            await message.author.send(content)
        except (discord.Forbidden, discord.HTTPException):
            try:
                await message.reply(content, mention_author=True, delete_after=30)
            except discord.HTTPException:
                pass

    async def _prompt_scan_for_log(self, message: discord.Message, log_id: str) -> None:
        prompt_text = (
            f"I spotted Warcraft Logs report `{log_id}` in <#{message.channel.id}>.\n"
            f"Would you like me to scan it and publish the **Forever Slacker Tracker** link publicly in the channel?"
        )

        dm_view = ScanConfirmView(
            bot_ref=self,
            author_id=message.author.id,
            log_id=log_id,
            target_channel=message.channel,
            source_message=message,
            is_dm=True,
        )
        try:
            dm_msg = await message.author.send(prompt_text, view=dm_view)
            dm_view.prompt_message = dm_msg
            return
        except (discord.Forbidden, discord.HTTPException):
            pass

        # Fallback if the user has DMs closed: temporary author-only prompt that deletes itself after action/timeout
        fallback_view = ScanConfirmView(
            bot_ref=self,
            author_id=message.author.id,
            log_id=log_id,
            target_channel=message.channel,
            source_message=message,
            is_dm=False,
        )
        fallback_text = (
            f"{message.author.mention} I spotted report `{log_id}` "
            f"(enable DMs for private prompts). Scan & publish publicly?"
        )
        try:
            prompt_msg = await message.reply(fallback_text, view=fallback_view, mention_author=False)
            fallback_view.prompt_message = prompt_msg
        except discord.HTTPException as exc:
            logger.warning("Could not send scan prompt for %s: %s", log_id, exc)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not self.chat_listener_active:
            return
        if not self._is_watched_channel(message.channel.id):
            return

        codes = extract_log_ids_from_message(message.content)
        if codes:
            for log_id in codes:
                await self._prompt_scan_for_log(message, log_id)
            return

        log_files = _get_log_attachments(message)
        if log_files:
            names = ", ".join(f"`{a.filename}`" for a in log_files[:3])
            await self._send_private_notice(
                message,
                f"I spotted combat log file(s) {names} in <#{message.channel.id}>.\n"
                "Direct `.txt`/`.zip` parsing is coming in **Phase 2** — for now, paste a **Warcraft Logs URL** "
                "and I'll scan and publish the **Forever Slacker Tracker** link.",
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
                "Invalid Warcraft Logs URL or report code. Example: `/audit log:https://www.warcraftlogs.com/reports/AbCdEf123456`",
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

    @bot.tree.context_menu(name="Analyze in Slacker Tracker")
    async def analyze_message_context(
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        codes = extract_log_ids_from_message(message.content)
        if codes:
            log_id = codes[0]
            view = ScanConfirmView(
                bot_ref=bot,
                author_id=interaction.user.id,
                log_id=log_id,
                target_channel=interaction.channel,  # type: ignore[arg-type]
                source_message=message,
                is_dm=False,
                is_ephemeral=True,
            )
            await interaction.response.send_message(
                f"Scan Warcraft Logs report `{log_id}` and publish the **Forever Slacker Tracker** link publicly in this channel?",
                view=view,
                ephemeral=True,
            )
            return

        log_files = _get_log_attachments(message)
        if log_files:
            names = ", ".join(f"`{a.filename}`" for a in log_files[:3])
            await interaction.response.send_message(
                f"Detected combat log file(s) {names}.\n"
                "Direct `.txt`/`.zip` parsing is coming in **Phase 2** — for now, share a **Warcraft Logs URL**.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "No Warcraft Logs URL or combat log file found in that message.",
            ephemeral=True,
        )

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
