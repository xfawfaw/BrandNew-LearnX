"""Main orchestrator combining Telethon VIP listener, parser, pyramid sizer, MT5 bridge, and control bot."""

from __future__ import annotations

import asyncio
import html
import logging
import signal
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .bridge import VipMt5Bridge
from .config import PROJECT_ROOT, Settings
from .data_feeds import CalendarFeeds
from .journal import VipJournal
from .listener import VipTelegramListener
from .parser import parse_admin_command, parse_vip_message
from .pyramid import build_pyramid_plan
from .schemas import EaState, ExecutionMode, GroupCode, RemoteAction
from .sessions import evaluate_session
from .telegram_bot import (
    PendingConfirmItem,
    RuntimeState,
    VipControlBot,
    format_money,
    format_plan_html,
)

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "vip_bot.log"

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    if not root.handlers:
        fh = RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)

        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)

    for noisy in ("httpx", "apscheduler", "telethon.network", "telethon.client.updates"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class VipOrchestrator:
    """Coordinates signal ingestion, safety validation, execution routing, and alerts."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.bridge = VipMt5Bridge(self.settings.resolved_bridge_dir())
        self.bridge.ensure_dirs()
        self.journal = VipJournal(self.settings.journal_db_path)
        self.feeds = CalendarFeeds(cache_path=self.settings.calendar_cache_path)

        default_groups = {
            code: enabled
            for code, (_cid, _name, enabled) in self.settings.group_configs().items()
        }
        default_equal_count = (
            max(2, min(4, len(self.settings.pyramid_weights)))
            if self.settings.fixed_layer_lot > 0.0
            else 3
        )
        self.runtime_state = RuntimeState.load(
            path=self.settings.runtime_state_path,
            default_mode=self.settings.default_execution_mode,
            default_cicil=self.settings.cicil_enabled,
            default_groups=default_groups,
            default_equal_layer_count=default_equal_count,
        )
        self.pending_confirms: dict[str, PendingConfirmItem] = {}
        self.last_ea_state: EaState | None = self.bridge.read_ea_state()
        self._seen_msg_keys: set[tuple[str, int]] = set()
        self._warned_dd_tiers: set[tuple[str, float]] = set()
        self._halt_alerted_day: str = ""
        self._last_reconcile_sig: tuple[int, int, int, tuple[int, ...]] | None = None

        self.bot = VipControlBot(self)
        self.listener = VipTelegramListener(self.settings, self.handle_channel_message)

    def _save_runtime(self) -> None:
        self.runtime_state.save(self.settings.runtime_state_path)

    def set_mode(self, mode: ExecutionMode) -> None:
        self.runtime_state.mode = mode
        self._save_runtime()
        if mode == "pause":
            self.send_remote_command("PAUSE")
        elif mode == "auto":
            self.send_remote_command("RESUME")

    def toggle_group(self, group_code: GroupCode) -> bool:
        cur = self.runtime_state.group_enabled.get(group_code, True)
        self.runtime_state.group_enabled[group_code] = not cur
        self._save_runtime()
        return self.runtime_state.group_enabled[group_code]

    def set_cicil(self, enabled: bool) -> None:
        self.runtime_state.cicil_enabled = enabled
        self._save_runtime()

    def set_equal_layer_count(self, count: int) -> int:
        clamped = max(2, min(4, int(count)))
        self.runtime_state.equal_layer_count = clamped
        self._save_runtime()
        return clamped

    def _active_layer_weights_override(self) -> list[int] | None:
        if self.settings.fixed_layer_lot > 0.0:
            return [1] * self.runtime_state.equal_layer_count
        return None

    def send_remote_command(self, action: RemoteAction, target_tag: str = "", ticket: int = 0) -> None:
        cmd = self.bridge.send_command(action=action, target_tag=target_tag, ticket=ticket)
        logger.info("Sent EA command %s (id=%s target=%s)", action, cmd.command_id, target_tag)

    def refresh_ea_state(self) -> EaState | None:
        ea_state = self.bridge.read_ea_state()
        if ea_state is not None:
            self.last_ea_state = ea_state
        return self.last_ea_state

    def get_hmr_status(self, now_utc: datetime | None = None) -> tuple[int, str]:
        return self.feeds.get_hmr_blackout(
            now_utc=now_utc,
            pre_minutes=self.settings.hmr_pre_news_minutes,
            post_minutes=self.settings.hmr_post_news_minutes,
        )

    async def handle_channel_message(
        self,
        group_code: GroupCode,
        group_name: str,
        text: str,
        msg_id: int,
        reply_to_msg_id: int | None,
        is_edit: bool,
    ) -> str:
        """Process one incoming or edited VIP message. Returns short outcome string."""
        outcome = await self._process_channel_message(
            group_code, group_name, text, msg_id, reply_to_msg_id, is_edit
        )
        logger.info("[VIP RX] %s msg=%d edit=%s -> %s", group_code, msg_id, is_edit, outcome)
        return outcome

    async def _process_channel_message(
        self,
        group_code: GroupCode,
        group_name: str,
        text: str,
        msg_id: int,
        reply_to_msg_id: int | None,
        is_edit: bool,
    ) -> str:
        if not self.runtime_state.group_enabled.get(group_code, True):
            return f"IGNORED_GROUP_DISABLED:{group_code}"

        # 1. Check for analyst admin follow-up command (INVALID / CANCEL / CLOSE / BE)
        admin_cmd = parse_admin_command(text, group_code=group_code, reply_to_msg_id=reply_to_msg_id)
        if admin_cmd is not None:
            if admin_cmd.action == "MOVE_BE":
                self.send_remote_command("MOVE_BE_NOW")
                await self.bot.broadcast(
                    f"🛡 <b>{group_code} Admin Command:</b> MOVE_BE_NOW\n<i>{html.escape(admin_cmd.raw_text)}</i>"
                )
                return "ADMIN_MOVE_BE"

            target_tag = group_code
            if admin_cmd.reply_to_msg_id:
                found = self.journal.find_signal_by_tg_msg(group_code, admin_cmd.reply_to_msg_id)
                if found is not None:
                    sig_id, comment_prefix = found
                    self.journal.update_signal_status(sig_id, "CANCELLED", f"Admin: {admin_cmd.raw_text}")
                    if comment_prefix:
                        target_tag = comment_prefix

            ea_action: RemoteAction = "CLOSE_GROUP" if admin_cmd.action == "CLOSE_GROUP" else "CANCEL_SIGNAL"
            self.send_remote_command(ea_action, target_tag=target_tag)
            await self.bot.broadcast(
                f"⛔ <b>{group_code} Admin {admin_cmd.action}:</b> target=<code>{html.escape(target_tag)}</code>\n"
                f"<i>{html.escape(admin_cmd.raw_text)}</i>"
            )
            return f"ADMIN_{admin_cmd.action}"

        # 2. Refresh EA snapshot and parse signal
        ea_state = self.bridge.read_ea_state()
        if ea_state is not None:
            self.last_ea_state = ea_state
        live_px = None
        if ea_state is not None and ea_state.bid > 0.0 and ea_state.ask > 0.0:
            live_px = (ea_state.bid + ea_state.ask) / 2.0

        dedup_key = (group_code, msg_id)
        if msg_id > 0 and dedup_key in self._seen_msg_keys:
            return "DUPLICATE_MSG"

        parsed = parse_vip_message(
            text=text,
            group_code=group_code,
            group_name=group_name,
            message_id=msg_id,
            live_price=live_px,
            max_price_deviation_usd=self.settings.max_price_deviation_usd,
        )
        if parsed is None:
            return "IGNORED_NON_SIGNAL"

        if msg_id > 0:
            self._seen_msg_keys.add(dedup_key)

        if self.runtime_state.mode == "pause":
            self.journal.record_signal(parsed, status="SKIPPED", reason="Bot mode is PAUSE")
            return "SKIPPED_PAUSE"

        # 3. Session & Exness HMR blackout checks
        now_utc = datetime.now(timezone.utc)
        sess = evaluate_session(
            now_utc=now_utc,
            block_rollover_and_weekend=self.settings.block_rollover_and_weekend,
            block_friday_late=self.settings.block_friday_late,
        )
        if sess.blocked:
            self.journal.record_signal(parsed, status="REJECTED", reason=sess.reason)
            await self.bot.broadcast(
                f"⏸ <b>{group_code} {parsed.direction} skipped:</b> {html.escape(sess.reason)}"
            )
            return "REJECTED_SESSION"

        blackout_until, blackout_reason = self.feeds.get_hmr_blackout(
            now_utc=now_utc,
            pre_minutes=self.settings.hmr_pre_news_minutes,
            post_minutes=self.settings.hmr_post_news_minutes,
        )
        if blackout_until > 0:
            self.journal.record_signal(parsed, status="REJECTED", reason=blackout_reason)
            await self.bot.broadcast(
                f"📰 <b>{group_code} {parsed.direction} blocked:</b> {html.escape(blackout_reason)}"
            )
            return "REJECTED_HMR"

        # 4. Build equal fixed-lot (2-4x 0.01) or dynamic pyramid plan with overlap & risk caps
        active_sigs = self.journal.get_active_signals()
        plan = build_pyramid_plan(
            signal=parsed,
            ea_state=ea_state,
            settings=self.settings,
            active_signals=active_sigs,
            blackout_until_unix=blackout_until,
            cicil_enabled_override=self.runtime_state.cicil_enabled,
            layer_weights_override=self._active_layer_weights_override(),
        )
        currency = ea_state.currency if ea_state else "USC"

        if not plan.approved or plan.payload is None:
            self.journal.record_signal(
                parsed,
                status="REJECTED",
                estimated_risk_pct=plan.estimated_risk_pct,
                reason=plan.reason,
            )
            await self.bot.broadcast(
                f"🚫 <b>{group_code} {parsed.direction} rejected:</b>\n{html.escape(plan.reason)}"
            )
            return "REJECTED_PLAN"

        # 5. Route by live mode (AUTO vs CONFIRM)
        if self.runtime_state.mode == "auto":
            self.bridge.write_signal(plan.payload)
            self.journal.record_signal(
                parsed,
                status="QUEUED",
                estimated_risk_pct=plan.estimated_risk_pct,
                reason="Auto-queued to MT5",
                comment_prefix=plan.payload.comment_prefix,
                expires_at=plan.payload.expires_at_unix,
            )
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Cancel Signal", callback_data=f"cancel_sig:{plan.payload.comment_prefix}")]]
            )
            await self.bot.broadcast(
                format_plan_html(
                    parsed,
                    plan,
                    "AUTO-QUEUED VIP SIGNAL",
                    currency=currency,
                    hard_cap_pct=self.settings.hard_max_risk_per_signal_pct,
                ),
                reply_markup=markup,
            )
            return "QUEUED_AUTO"

        # CONFIRM mode
        exp_ts = int(time.time()) + self.settings.confirm_expiry_minutes * 60
        self.pending_confirms[parsed.signal_id] = PendingConfirmItem(
            signal=parsed,
            plan=plan,
            expires_at_unix=exp_ts,
        )
        self.journal.record_signal(
            parsed,
            status="PENDING_CONFIRM",
            estimated_risk_pct=plan.estimated_risk_pct,
            reason="Awaiting Telegram confirm",
            comment_prefix=plan.payload.comment_prefix,
            expires_at=plan.payload.expires_at_unix,
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Execute", callback_data=f"exec:{parsed.signal_id}"),
                    InlineKeyboardButton("⏭ Skip", callback_data=f"skip:{parsed.signal_id}"),
                ]
            ]
        )
        await self.bot.broadcast(
            format_plan_html(
                parsed,
                plan,
                f"CONFIRM SIGNAL ({self.settings.confirm_expiry_minutes}m)",
                currency=currency,
                hard_cap_pct=self.settings.hard_max_risk_per_signal_pct,
            ),
            reply_markup=markup,
        )
        return "PENDING_CONFIRM"

    async def confirm_execute(self, sig_id: str) -> str:
        item = self.pending_confirms.pop(sig_id, None)
        if item is None or item.plan.payload is None:
            return "Signal expired or already handled."
        if int(time.time()) > item.expires_at_unix:
            self.journal.update_signal_status(sig_id, "EXPIRED", "Confirm timeout")
            return f"⏰ Signal <code>{html.escape(sig_id)}</code> expired before confirmation."
        self.bridge.write_signal(item.plan.payload)
        self.journal.update_signal_status(sig_id, "QUEUED", "Confirmed via Telegram")
        currency = self.last_ea_state.currency if self.last_ea_state else "USC"
        return format_plan_html(
            item.signal,
            item.plan,
            "CONFIRMED & QUEUED",
            currency=currency,
            hard_cap_pct=self.settings.hard_max_risk_per_signal_pct,
        )

    def confirm_skip(self, sig_id: str) -> str:
        item = self.pending_confirms.pop(sig_id, None)
        self.journal.update_signal_status(sig_id, "SKIPPED", "Skipped by user")
        label = item.signal.signal_id if item else sig_id
        return f"⏭ Skipped <code>{html.escape(label)}</code>."

    async def handle_manual_test_signal(self, raw_text: str) -> str:
        """Dry-run parse + pyramid preview for /test_signal without writing to MT5."""
        ea_state = self.bridge.read_ea_state()
        if ea_state is not None:
            self.last_ea_state = ea_state
        parsed = parse_vip_message(raw_text, group_code="MANUAL", group_name="Manual Test")
        if parsed is None:
            return "❌ Parser returned <code>None</code> (report/rule, non-Gold pair, or invalid geometry)."
        plan = build_pyramid_plan(
            signal=parsed,
            ea_state=ea_state,
            settings=self.settings,
            active_signals=self.journal.get_active_signals(),
            cicil_enabled_override=self.runtime_state.cicil_enabled,
            layer_weights_override=self._active_layer_weights_override(),
        )
        currency = ea_state.currency if ea_state else "USC"
        if not plan.approved:
            return (
                f"Parsed <b>{parsed.direction}</b> zone <code>{parsed.zone_start:.2f}-{parsed.zone_end:.2f}</code> "
                f"SL <code>{parsed.sl:.2f}</code> TP1 <code>{parsed.tp1:.2f}</code>\n"
                f"🚫 Planner rejected: {html.escape(plan.reason)}"
            )
        return format_plan_html(
            parsed,
            plan,
            "DRY-RUN TEST SIGNAL",
            currency=currency,
            hard_cap_pct=self.settings.hard_max_risk_per_signal_pct,
        )

    async def poll_ea_and_alerts(self) -> None:
        ea_state = self.refresh_ea_state()
        if ea_state is None:
            return
        pos_tickets = tuple(sorted(p.ticket for p in ea_state.open_positions))
        latest_deal = max((d.deal_ticket or d.ticket for d in ea_state.closed_deals), default=0)
        reconcile_sig = (
            len(ea_state.open_positions),
            len(ea_state.closed_deals),
            latest_deal,
            pos_tickets,
        )
        if reconcile_sig != self._last_reconcile_sig and (
            ea_state.open_positions or ea_state.closed_deals
        ):
            self.journal.reconcile_ea_state(ea_state)
            self._last_reconcile_sig = reconcile_sig

        today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if ea_state.daily_halt and self._halt_alerted_day != today_key:
            self._halt_alerted_day = today_key
            await self.bot.broadcast(
                f"<b>× EA DAILY HALT TRIPPED</b>\n"
                f"Eq: <code>{format_money(ea_state.equity, ea_state.currency)}</code> │ "
                f"Day Start: <code>{format_money(ea_state.daily_start_equity, ea_state.currency)}</code>\n"
                f"<i>Use /unlock_halt only after reviewing risk.</i>"
            )

        if ea_state.daily_start_equity > 0.0:
            dd_pct = ((ea_state.daily_start_equity - ea_state.equity) / ea_state.daily_start_equity) * 100.0
            for tier in self.settings.daily_drawdown_warn_pcts:
                if dd_pct >= tier and (today_key, tier) not in self._warned_dd_tiers:
                    self._warned_dd_tiers.add((today_key, tier))
                    await self.bot.broadcast(
                        f"<b>⚠ Daily Drawdown (-{tier:.0f}%)</b>\n"
                        f"Current floating DD: <code>-{dd_pct:.2f}%</code> "
                        f"<i>(Eq {format_money(ea_state.equity, ea_state.currency)})</i>"
                    )

    def cleanup_expired_confirms(self) -> None:
        now_ts = int(time.time())
        expired = [sid for sid, item in self.pending_confirms.items() if now_ts > item.expires_at_unix]
        for sid in expired:
            self.pending_confirms.pop(sid, None)
            self.journal.update_signal_status(sid, "EXPIRED", "Confirm timeout")


async def run_service() -> None:
    _configure_logging()
    orch = VipOrchestrator()
    app = orch.bot.build_app()
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    bg_tasks: list[asyncio.Task] = []

    def _spawn_bg(coro: object, label: str) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]

        def _done(t: asyncio.Task) -> None:
            if not t.cancelled() and t.exception() is not None:
                logger.warning("Background task %s failed: %s", label, t.exception())

        task.add_done_callback(_done)
        bg_tasks.append(task)

    if app is not None:
        await app.initialize()
        await app.start()
        if app.updater is not None:
            await app.updater.start_polling(
                drop_pending_updates=True,
                poll_interval=0.0,
                timeout=20,
            )
        _spawn_bg(orch.bot.register_commands(), "register_commands")
        _spawn_bg(orch.bot.keepalive_ping(), "initial_keepalive")

    _spawn_bg(orch.feeds.fetch_economic_calendar(), "fetch_calendar")
    await orch.listener.start()
    logger.info(
        "BrandNew-LearningX started (mode=%s, bridge=%s).",
        orch.runtime_state.mode,
        orch.settings.resolved_bridge_dir(),
    )

    last_cal_refresh = time.monotonic()
    last_keepalive = time.monotonic()
    try:
        while not stop_event.is_set():
            await orch.poll_ea_and_alerts()
            orch.cleanup_expired_confirms()
            now_mono = time.monotonic()
            if app is not None and (now_mono - last_keepalive) >= 50.0:
                _spawn_bg(orch.bot.keepalive_ping(), "keepalive_ping")
                last_keepalive = now_mono
            if (now_mono - last_cal_refresh) >= 900.0:
                _spawn_bg(orch.feeds.fetch_economic_calendar(), "refresh_calendar")
                last_cal_refresh = now_mono
            await asyncio.sleep(1.0)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        for task in bg_tasks:
            task.cancel()
        await orch.listener.stop()
        if app is not None:
            if app.updater is not None:
                await app.updater.stop()
            await app.stop()
            await app.shutdown()
        logger.info("BrandNew-LearningX stopped cleanly.")


def main() -> None:
    asyncio.run(run_service())


if __name__ == "__main__":
    main()
