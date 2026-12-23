"""Private Telegram control desk with multi-tab inline UI, 2-step safety confirmations, and scorecards."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from telegram import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)
from telegram.request import HTTPXRequest

from .schemas import ExecutionMode, GroupCode, ParsedVipSignal, PyramidPlanResult
from .sessions import evaluate_session

if TYPE_CHECKING:
    from .main import VipOrchestrator

logger = logging.getLogger(__name__)

_HEADER_WIDTH = 28


def _box_header(title: str, subtitle: str = "") -> str:
    label = f"{title} · {subtitle}" if subtitle else title
    clipped = label[: _HEADER_WIDTH - 2]
    pad = max(0, _HEADER_WIDTH - 2 - len(clipped))
    left = pad // 2
    right = pad - left
    bar = "─" * _HEADER_WIDTH
    return (
        f"<code>┌{bar}┐</code>\n"
        f"<code>│</code> {' ' * left}<b>{html.escape(clipped)}</b>{' ' * right} <code>│</code>\n"
        f"<code>└{bar}┘</code>"
    )


def format_money(amount: float, currency: str = "IDR", signed: bool = False) -> str:
    """Format account currency dynamically (IDR -> Rp 500,000, USD -> $30.00, USC -> 3,000.00 USC)."""
    ccy = (currency or "IDR").strip().upper()
    sign = ""
    if signed:
        sign = "+" if amount >= 0 else "-"
    elif amount < 0:
        sign = "-"
    mag = abs(amount)
    if ccy == "IDR":
        return f"{sign}Rp {mag:,.0f}"
    if ccy == "USD":
        return f"{sign}${mag:,.2f}"
    return f"{sign}{mag:,.2f} {ccy}"


def meter_bar(ratio: float, width: int = 8) -> str:
    """Render compact unicode bar gauge (e.g. ▓▓▓▓░░░░)."""
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    return ("▓" * filled) + ("░" * (width - filled))


def _parse_group_layer(comment: str) -> tuple[str, str]:
    """Parse 'BN_<GROUP>_<SIG8>_L<N|C>' into (group_code, layer_label)."""
    parts = (comment or "").strip().split("_")
    if len(parts) >= 4 and parts[0] == "BN":
        return parts[1], parts[3]
    if len(parts) >= 3 and parts[0] == "BN":
        return parts[1], "-"
    return "EXT", "-"


def _mode_badge(mode: ExecutionMode) -> str:
    return {
        "auto": "■ AUTO",
        "confirm": "◇ CONFIRM",
        "pause": "▫ PAUSE",
    }.get(mode, mode.upper())


@dataclass
class RuntimeState:
    """Persisted operator toggles across restarts."""

    mode: ExecutionMode = "auto"
    cicil_enabled: bool = False
    equal_layer_count: int = 3
    group_enabled: dict[str, bool] = field(
        default_factory=lambda: {"G1": True, "G2": True, "G3": True}
    )

    @classmethod
    def load(
        cls,
        path: Path,
        default_mode: ExecutionMode,
        default_cicil: bool,
        default_groups: dict[str, bool],
        default_equal_layer_count: int = 3,
    ) -> RuntimeState:
        clamped_default = max(2, min(4, int(default_equal_layer_count)))
        state = cls(
            mode=default_mode,
            cicil_enabled=default_cicil,
            equal_layer_count=clamped_default,
            group_enabled=dict(default_groups),
        )
        if not path.exists():
            return state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            mode = raw.get("mode", default_mode)
            if mode in ("auto", "confirm", "pause"):
                state.mode = mode
            state.cicil_enabled = bool(raw.get("cicil_enabled", default_cicil))
            if "equal_layer_count" in raw:
                state.equal_layer_count = max(2, min(4, int(raw["equal_layer_count"])))
            if isinstance(raw.get("group_enabled"), dict):
                for k in ("G1", "G2", "G3"):
                    if k in raw["group_enabled"]:
                        state.group_enabled[k] = bool(raw["group_enabled"][k])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring corrupt runtime state %s: %s", path, exc)
        return state

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        payload = json.dumps(
            {
                "mode": self.mode,
                "cicil_enabled": self.cicil_enabled,
                "equal_layer_count": self.equal_layer_count,
                "group_enabled": self.group_enabled,
            },
            indent=2,
        )
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)


@dataclass
class PendingConfirmItem:
    signal: ParsedVipSignal
    plan: PyramidPlanResult
    expires_at_unix: int


def format_plan_html(
    signal: ParsedVipSignal,
    plan: PyramidPlanResult,
    heading: str,
    currency: str = "IDR",
    hard_cap_pct: float = 45.0,
) -> str:
    """Render clean mobile-ready VIP signal & ladder execution card."""
    dir_badge = "▲ BUY" if signal.direction == "BUY" else "▼ SELL"
    risk_ratio = (plan.estimated_risk_pct / hard_cap_pct) if hard_cap_pct > 0 else 0.0
    lines = [
        _box_header(heading[:26]),
        f"<b>{dir_badge} · XAUUSD</b>  │  <b>{signal.group_code}</b> <i>({html.escape(signal.group_name)})</i>",
        "",
        f"<b>ZONE</b>    <code>{signal.zone_start:.2f} → {signal.zone_end:.2f}</code>",
        f"<b>SL</b>      <code>{signal.sl:.2f}</code>  <i>(inv: {signal.invalidate_on})</i>",
        f"<b>TARGET</b>  <code>TP1 {signal.tp1:.2f}</code> · <code>TP2 {signal.tp2:.2f}</code> · <code>TP3 {signal.tp3:.2f}</code>",
        "",
        (
            f"<b>RISK</b>    <code>{meter_bar(risk_ratio)}</code> "
            f"<b>{plan.estimated_risk_pct:.1f}%</b> "
            f"<i>({format_money(plan.estimated_risk_money, currency)} · {plan.total_lots:.2f} lot)</i>"
        ),
    ]
    if plan.layers:
        lines.append("")
        lines.append("<b>◈ ORDER LADDER</b>")
        for lyr in plan.layers:
            label = f"{lyr.label:<2}"
            lines.append(
                f"   <code>{label}  {lyr.lot:.2f} @ {lyr.price:.2f}</code>  <i>(SL ${lyr.sl_distance_usd:.2f})</i>"
            )
    if signal.filtered_typos:
        lines.append(
            f"\n<i>Filtered typos:</i> <code>{html.escape(', '.join(signal.filtered_typos))}</code>"
        )
    if plan.warning:
        lines.append(f"\n<blockquote>⚠ {html.escape(plan.warning)}</blockquote>")
    return "\n".join(lines)


class VipControlBot:
    """Interactive multi-tab Telegram control desk for BrandNew-LearningX."""

    def __init__(self, orchestrator: VipOrchestrator) -> None:
        self.orch = orchestrator
        self.settings = orchestrator.settings
        self.allowed_ids = set(self.settings.telegram_allowed_user_ids)
        self.app: Application | None = None

    def _is_authorized(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.allowed_ids

    async def _safe_answer(
        self,
        query: CallbackQuery,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        try:
            await query.answer(text, show_alert=show_alert)
        except (TimedOut, NetworkError, BadRequest):
            pass

    async def _safe_edit(
        self,
        query: CallbackQuery,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        try:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.warning("Telegram edit error: %s", exc)
        except (TimedOut, NetworkError) as exc:
            logger.warning("Transient Telegram edit error: %s", exc)

    async def _respond_callback(
        self,
        query: CallbackQuery,
        toast: str | None,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        await asyncio.gather(
            self._safe_answer(query, toast),
            self._safe_edit(query, text, reply_markup),
        )

    def _currency(self) -> str:
        ea = self.orch.last_ea_state
        return ea.currency if (ea is not None and ea.currency) else "IDR"

    def _layer_label(self) -> str:
        rs = self.orch.runtime_state
        if self.settings.fixed_layer_lot > 0.0:
            return f"{rs.equal_layer_count}×{self.settings.fixed_layer_lot:.2f}"
        return "-".join(str(w) for w in self.settings.pyramid_weights)

    def _session_badge(self) -> str:
        now_utc = datetime.now(timezone.utc)
        blackout_until, _reason = self.orch.get_hmr_status(now_utc)
        if blackout_until > 0:
            return "× HMR NEWS"
        sess = evaluate_session(
            now_utc=now_utc,
            block_rollover_and_weekend=self.settings.block_rollover_and_weekend,
            block_friday_late=self.settings.block_friday_late,
        )
        short = {
            "LONDON_SESSION": "◉ LONDON",
            "NY_OVERLAP": "◉ NY OVERLAP",
            "OPEN_NORMAL": "◉ MARKET OPEN",
            "DAILY_ROLLOVER": "× ROLLOVER",
            "FRIDAY_LATE_GUARD": "× FRI GUARD",
            "WEEKEND_CLOSED": "× WEEKEND",
        }.get(sess.session_name, sess.session_name)
        return short

    # ------------------------------------------------------------------
    # Keyboards
    # ------------------------------------------------------------------
    def _home_keyboard(self) -> InlineKeyboardMarkup:
        rs = self.orch.runtime_state
        m = rs.mode
        ea = self.orch.last_ea_state
        n_open = len(ea.open_positions) if ea is not None else 0
        n_pend = len(ea.pending_orders) if ea is not None else 0
        pos_label = f"◈ Pos ({n_open}/{n_pend})" if (n_open or n_pend) else "◈ Positions"
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"{'■ ' if m == 'auto' else ''}Auto", callback_data="mode:auto"),
                    InlineKeyboardButton(f"{'■ ' if m == 'confirm' else ''}Confirm", callback_data="mode:confirm"),
                    InlineKeyboardButton(f"{'■ ' if m == 'pause' else ''}Pause", callback_data="mode:pause"),
                ],
                [
                    InlineKeyboardButton(pos_label, callback_data="tab:positions"),
                    InlineKeyboardButton("⚙ Settings", callback_data="tab:settings"),
                    InlineKeyboardButton("📊 Scorecard", callback_data="tab:scorecard:30"),
                ],
                [
                    InlineKeyboardButton("↻ Refresh", callback_data="tab:home"),
                    InlineKeyboardButton("🛡 Move BE", callback_data="cmd:MOVE_BE_NOW"),
                    InlineKeyboardButton("⚠ Controls", callback_data="tab:controls"),
                ],
            ]
        )

    def _positions_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("↻ Refresh", callback_data="tab:positions"),
                    InlineKeyboardButton("🛡 Move BE", callback_data="cmd:MOVE_BE_NOW"),
                ],
                [
                    InlineKeyboardButton("✕ Cancel Pend", callback_data="confirm_cmd:CANCEL_PENDING"),
                    InlineKeyboardButton("🛑 Close All", callback_data="confirm_cmd:CLOSE_ALL"),
                ],
                [InlineKeyboardButton("← Back to Desk", callback_data="tab:home")],
            ]
        )

    def _settings_keyboard(self) -> InlineKeyboardMarkup:
        rs = self.orch.runtime_state
        row2: list[InlineKeyboardButton] = []
        if self.settings.fixed_layer_lot > 0.0:
            row2.append(
                InlineKeyboardButton(
                    f"Layers: {rs.equal_layer_count}×{self.settings.fixed_layer_lot:.2f}",
                    callback_data="cycle:layers",
                )
            )
        row2.append(
            InlineKeyboardButton(
                f"Cicil: {'◉ ON' if rs.cicil_enabled else '○ OFF'}",
                callback_data="toggle:cicil",
            )
        )
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"G1: {'◉ ON' if rs.group_enabled.get('G1') else '○ OFF'}",
                        callback_data="grp:G1",
                    ),
                    InlineKeyboardButton(
                        f"G2: {'◉ ON' if rs.group_enabled.get('G2') else '○ OFF'}",
                        callback_data="grp:G2",
                    ),
                    InlineKeyboardButton(
                        f"G3: {'◉ ON' if rs.group_enabled.get('G3') else '○ OFF'}",
                        callback_data="grp:G3",
                    ),
                ],
                row2,
                [InlineKeyboardButton("← Back to Desk", callback_data="tab:home")],
            ]
        )

    def _scorecard_keyboard(self, days: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"{'■ ' if days == 7 else ''}7D", callback_data="tab:scorecard:7"),
                    InlineKeyboardButton(f"{'■ ' if days == 30 else ''}30D", callback_data="tab:scorecard:30"),
                ],
                [
                    InlineKeyboardButton("↻ Refresh", callback_data=f"tab:scorecard:{days}"),
                    InlineKeyboardButton("← Back to Desk", callback_data="tab:home"),
                ],
            ]
        )

    def _controls_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🛡 Move All BE", callback_data="cmd:MOVE_BE_NOW"),
                    InlineKeyboardButton("🔓 Unlock Halt", callback_data="cmd:UNLOCK_HALT"),
                ],
                [
                    InlineKeyboardButton("✕ Cancel Pending", callback_data="confirm_cmd:CANCEL_PENDING"),
                    InlineKeyboardButton("🛑 Close All", callback_data="confirm_cmd:CLOSE_ALL"),
                ],
                [InlineKeyboardButton("← Back to Desk", callback_data="tab:home")],
            ]
        )

    def _confirm_cmd_keyboard(self, action: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✓ Yes, Execute", callback_data=f"cmd:{action}"),
                    InlineKeyboardButton("← Cancel", callback_data="tab:controls"),
                ]
            ]
        )

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def _status_text(self) -> str:
        ea = self.orch.last_ea_state
        rs = self.orch.runtime_state
        sym = ea.symbol if ea is not None else self.settings.mt5_symbol
        sess_badge = self._session_badge()
        ch_dots = " · ".join(
            f"{code} {'◉' if rs.group_enabled.get(code) else '○'}" for code in ("G1", "G2", "G3")
        )

        lines = [
            _box_header("BRANDNEW-VIP", sym),
            f"<b>MODE</b>     <code>{_mode_badge(rs.mode)}</code>  │  <code>{sess_badge}</code>",
        ]

        if ea is None:
            lines.extend(
                [
                    "<b>EA</b>       <code>○ OFFLINE</code>",
                    "",
                    "<blockquote><i>No ea_state.json snapshot yet. Open MT5 Window 2 and attach EA_BrandNew_VIP.</i></blockquote>",
                ]
            )
        else:
            age = max(0, int(time.time()) - ea.updated_at_unix)
            stale = " (stale)" if age > 60 else ""
            ea_flags = []
            if ea.paused:
                ea_flags.append("▫ PAUSED")
            if ea.daily_halt:
                ea_flags.append("× DAILY HALT")
            ea_badge = " · ".join(ea_flags) if ea_flags else "◉ ACTIVE"
            ccy = self._currency()
            day_base = ea.daily_start_equity if ea.daily_start_equity > 0 else ea.balance
            day_pnl = ea.equity - day_base
            day_pct = (day_pnl / day_base * 100.0) if day_base > 0 else 0.0
            pnl_arrow = "▲" if day_pnl >= 0 else "▼"
            lines.extend(
                [
                    f"<b>EA</b>       <code>{ea_badge}</code>  │  <code>{age}s ago{stale}</code>",
                    "",
                    f"<b>QUOTE</b>    <code>{ea.bid:.2f} / {ea.ask:.2f}</code>  <i>(sp ${ea.spread_usd:.2f})</i>",
                    f"<b>BALANCE</b>  <code>{format_money(ea.balance, ccy)}</code>",
                    f"<b>EQUITY</b>   <code>{format_money(ea.equity, ccy)}</code>",
                    f"<b>DAY PNL</b>  {pnl_arrow} <b><code>{format_money(day_pnl, ccy, signed=True)}</code></b> <i>({day_pct:+.2f}%)</i>",
                ]
            )

        n_open = len(ea.open_positions) if ea is not None else 0
        n_pend = len(ea.pending_orders) if ea is not None else 0
        n_conf = len(self.orch.pending_confirms)
        lines.extend(
            [
                "",
                f"<b>LAYERS</b>   <code>{self._layer_label()}</code>  │  <b>CICIL</b> <code>{'◉ ON' if rs.cicil_enabled else '○ OFF'}</code>",
                f"<b>VIP</b>      <code>{ch_dots}</code>",
                f"<b>BOOK</b>     <code>Open {n_open}</code> · <code>Pend {n_pend}</code> · <code>Await {n_conf}</code>",
            ]
        )
        return "\n".join(lines)

    def _positions_text(self) -> str:
        ea = self.orch.last_ea_state
        ccy = self._currency()
        lines = [_box_header("LIVE POSITIONS & ORDERS")]
        if ea is None:
            lines.append("<blockquote><i>MT5 snapshot unavailable.</i></blockquote>")
            return "\n".join(lines)

        lines.append(f"<b>◈ OPEN POSITIONS ({len(ea.open_positions)})</b>")
        if not ea.open_positions:
            lines.append("   <code>─ Flat (no active trades)</code>")
        else:
            for p in ea.open_positions:
                grp, lyr = _parse_group_layer(p.comment)
                arrow = "▲" if p.type == "BUY" else "▼"
                lines.append(
                    f"   {arrow} <code>#{p.ticket} {p.type} {p.volume:.2f} @ {p.open_price:.2f}</code>  <b>[{grp}·{lyr}]</b>\n"
                    f"      <code>SL {p.sl:.2f} · TP {p.tp:.2f}</code>  │  <b>{format_money(p.profit, ccy, signed=True)}</b>"
                )

        lines.append(f"\n<b>◈ PENDING LIMITS ({len(ea.pending_orders)})</b>")
        if not ea.pending_orders:
            lines.append("   <code>─ None</code>")
        else:
            for o in ea.pending_orders:
                grp, lyr = _parse_group_layer(o.comment)
                lines.append(
                    f"   ▪ <code>#{o.ticket} {html.escape(o.type)} {o.volume:.2f} @ {o.price:.2f}</code>  <b>[{grp}·{lyr}]</b>\n"
                    f"      <code>SL {o.sl:.2f} · TP {o.tp:.2f}</code>"
                )

        if self.orch.pending_confirms:
            lines.append(
                f"\n<blockquote>⏳ {len(self.orch.pending_confirms)} signal(s) waiting for manual confirmation.</blockquote>"
            )
        return "\n".join(lines)

    def _settings_text(self) -> str:
        rs = self.orch.runtime_state
        lines = [
            _box_header("SETTINGS & CHANNELS"),
            "<b>◈ VIP CHANNELS</b>",
        ]
        for code, (_cid, name, _default_en) in self.settings.group_configs().items():
            enabled = rs.group_enabled.get(code, True)
            dot = "◉ ON " if enabled else "○ OFF"
            lines.append(f"   <code>{dot}</code>  <b>{code}</b> · {html.escape(name)}")

        mode_str = (
            f"{rs.equal_layer_count} × {self.settings.fixed_layer_lot:.2f} equal"
            if self.settings.fixed_layer_lot > 0.0
            else f"Dynamic {'-'.join(str(w) for w in self.settings.pyramid_weights)}"
        )
        lines.extend(
            [
                "",
                "<b>◈ RISK & EXECUTION</b>",
                f"   <code>LAYERS  </code>  {mode_str}",
                f"   <code>CICIL   </code>  {'◉ ON' if rs.cicil_enabled else '○ OFF'} <i>(lot {self.settings.cicil_lot:.2f})</i>",
                f"   <code>MAX SIG </code>  {self.settings.max_concurrent_signals} concurrent",
                f"   <code>RISK    </code>  Soft {self.settings.max_risk_per_signal_pct:.1f}% · Hard {self.settings.hard_max_risk_per_signal_pct:.1f}%",
                f"   <code>OVERLAP </code>  ±${self.settings.overlap_zone_usd:.2f} zone lock",
                f"   <code>HMR     </code>  -{self.settings.hmr_pre_news_minutes}m / +{self.settings.hmr_post_news_minutes}m USD news",
            ]
        )
        return "\n".join(lines)

    def _scorecard_text(self, days: int = 30) -> str:
        cards = self.orch.journal.get_group_scorecards(days=days)
        ccy = self._currency()
        lines = [_box_header(f"{days}D VIP SCORECARD")]
        for c in cards:
            title = "TOTAL" if c.group_code == "ALL" else c.group_code
            wr_bar = meter_bar(c.win_rate_pct / 100.0, width=6)
            if c.group_code == "ALL":
                lines.append("<code>────────────────────────────</code>")
            lines.append(
                f"<b>{title:<6}</b> <code>{wr_bar}</code> <b>{c.win_rate_pct:.1f}%</b>  <i>({c.wins}W/{c.losses}L · PF {c.profit_factor:.2f})</i>\n"
                f"   <code>Sig {c.signals_queued}/{c.signals_received} (rej {c.signals_rejected})</code>  │  <b>{format_money(c.net_pnl, ccy, signed=True)}</b>"
            )
        return "\n".join(lines)

    def _controls_text(self) -> str:
        ea = self.orch.last_ea_state
        halt = ea.daily_halt if ea is not None else False
        lines = [
            _box_header("EMERGENCY CONTROLS"),
            f"<b>DAILY HALT</b>  <code>{'× TRIPPED' if halt else '◉ CLEAR'}</code>",
            "",
            "• <b>Move All BE</b> — shift open SLs to entry + $0.30",
            "• <b>Unlock Halt</b> — clear daily loss lock",
            "• <b>Cancel Pending</b> — delete all unfilled limits <i>(2-step)</i>",
            "• <b>Close All</b> — flatten all positions & limits <i>(2-step)</i>",
        ]
        return "\n".join(lines)

    def _help_text(self) -> str:
        return "\n".join(
            [
                _box_header("COMMAND REFERENCE"),
                "/start · /status — open live control desk",
                "/positions — open positions & pending limits",
                "/settings · /groups — channels, layers & cicil",
                "/scorecard — 7D / 30D per-group performance",
                "/mode <code>auto|confirm|pause</code> — switch mode",
                "/layers <code>2|3|4</code> — equal 0.01 layer count",
                "/cicil <code>on|off</code> — toggle cicil entry",
                "/test_signal <code>&lt;paste&gt;</code> — dry-run parse preview",
                "/be · /cancel_pending · /close_all · /unlock_halt",
            ]
        )

    # ------------------------------------------------------------------
    # Messaging & Auth
    # ------------------------------------------------------------------
    async def keepalive_ping(self) -> None:
        if self.app is None:
            return
        try:
            await self.app.bot.get_me()
        except Exception:  # noqa: BLE001
            pass

    async def register_commands(self) -> None:
        if self.app is None:
            return
        commands = [
            BotCommand("start", "Open live control desk"),
            BotCommand("status", "Show account & mode status"),
            BotCommand("positions", "Open positions & pending limits"),
            BotCommand("settings", "Toggle channels, layers & cicil"),
            BotCommand("scorecard", "Per-group win rate & net PnL"),
            BotCommand("mode", "Switch auto / confirm / pause"),
            BotCommand("layers", "Set equal layer count (2-4)"),
            BotCommand("cicil", "Toggle optional cicil entry"),
            BotCommand("test_signal", "Dry-run parse a VIP signal"),
            BotCommand("be", "Move all open positions to BE+"),
            BotCommand("help", "Show all commands"),
        ]
        try:
            await self.app.bot.set_my_commands(commands)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed registering Telegram command menu: %s", exc)

    async def broadcast(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        if self.app is None or not self.allowed_ids:
            return
        for uid in self.allowed_ids:
            for attempt in range(3):
                try:
                    await self.app.bot.send_message(
                        chat_id=uid,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=reply_markup,
                        disable_web_page_preview=True,
                    )
                    break
                except (TimedOut, NetworkError) as exc:
                    if attempt < 2:
                        await asyncio.sleep(1.2 * (attempt + 1))
                        continue
                    logger.warning("Failed sending Telegram message to %s: %s", uid, exc)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed sending Telegram message to %s: %s", uid, exc)
                    break

    async def _guard(self, update: Update) -> bool:
        uid = update.effective_user.id if update.effective_user else None
        if not self._is_authorized(uid):
            if update.message:
                await update.message.reply_text("Unauthorized.")
            return False
        return True

    # ------------------------------------------------------------------
    # Command Handlers
    # ------------------------------------------------------------------
    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        self.orch.refresh_ea_state()
        await update.message.reply_text(
            self._status_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._home_keyboard(),
        )

    async def _cmd_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        self.orch.refresh_ea_state()
        await update.message.reply_text(
            self._positions_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._positions_keyboard(),
        )

    async def _cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        await update.message.reply_text(
            self._settings_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._settings_keyboard(),
        )

    async def _cmd_scorecard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        await update.message.reply_text(
            self._scorecard_text(days=30),
            parse_mode=ParseMode.HTML,
            reply_markup=self._scorecard_keyboard(days=30),
        )

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        await update.message.reply_text(
            self._help_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._home_keyboard(),
        )

    async def _cmd_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        arg = (context.args[0].lower() if context.args else "").strip()
        if arg not in ("auto", "confirm", "pause"):
            await update.message.reply_text("Usage: <code>/mode auto|confirm|pause</code>", parse_mode=ParseMode.HTML)
            return
        self.orch.set_mode(arg)  # type: ignore[arg-type]
        await update.message.reply_text(
            self._status_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._home_keyboard(),
        )

    async def _cmd_cicil(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        arg = (context.args[0].lower() if context.args else "").strip()
        if arg not in ("on", "off"):
            await update.message.reply_text("Usage: <code>/cicil on|off</code>", parse_mode=ParseMode.HTML)
            return
        self.orch.set_cicil(arg == "on")
        await update.message.reply_text(
            self._settings_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._settings_keyboard(),
        )

    async def _cmd_layers(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        arg = (context.args[0] if context.args else "").strip()
        if arg not in ("2", "3", "4"):
            await update.message.reply_text("Usage: <code>/layers 2|3|4</code>", parse_mode=ParseMode.HTML)
            return
        self.orch.set_equal_layer_count(int(arg))
        await update.message.reply_text(
            self._settings_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._settings_keyboard(),
        )

    async def _cmd_test_signal(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        raw = update.message.text or ""
        parts = raw.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            await update.message.reply_text(
                "Usage: <code>/test_signal &lt;paste VIP signal&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        summary = await self.orch.handle_manual_test_signal(parts[1].strip())
        await update.message.reply_text(summary, parse_mode=ParseMode.HTML)

    async def _cmd_remote(self, action: str, update: Update) -> None:
        if not await self._guard(update) or not update.message:
            return
        self.orch.send_remote_command(action)  # type: ignore[arg-type]
        await update.message.reply_text(
            f"✓ Sent EA command: <code>{action}</code>",
            parse_mode=ParseMode.HTML,
        )

    # ------------------------------------------------------------------
    # Inline Callback Router
    # ------------------------------------------------------------------
    async def _on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        uid = query.from_user.id if query.from_user else None
        if not self._is_authorized(uid):
            await self._safe_answer(query, "Unauthorized", show_alert=True)
            return

        data = query.data or ""

        if data == "tab:home" or data == "act:status":
            self.orch.refresh_ea_state()
            await self._respond_callback(query, "Refreshed", self._status_text(), self._home_keyboard())
            return

        if data == "tab:positions":
            self.orch.refresh_ea_state()
            await self._respond_callback(query, None, self._positions_text(), self._positions_keyboard())
            return

        if data == "tab:settings":
            await self._respond_callback(query, None, self._settings_text(), self._settings_keyboard())
            return

        if data == "tab:controls":
            self.orch.refresh_ea_state()
            await self._respond_callback(query, None, self._controls_text(), self._controls_keyboard())
            return

        if data.startswith("tab:scorecard:") or data == "act:scorecard":
            days = 30
            if data.startswith("tab:scorecard:"):
                try:
                    days = 7 if int(data.split(":")[2]) == 7 else 30
                except ValueError:
                    days = 30
            await self._respond_callback(query, None, self._scorecard_text(days=days), self._scorecard_keyboard(days))
            return

        if data.startswith("mode:"):
            mode = data.split(":", 1)[1]
            toast: str | None = None
            if mode in ("auto", "confirm", "pause"):
                if self.orch.runtime_state.mode == mode:
                    await self._safe_answer(query, f"Already in {mode.upper()}")
                    return
                self.orch.set_mode(mode)  # type: ignore[arg-type]
                toast = f"Mode → {mode.upper()}"
            self.orch.refresh_ea_state()
            await self._respond_callback(query, toast, self._status_text(), self._home_keyboard())
            return

        if data.startswith("grp:"):
            code = data.split(":", 1)[1]
            toast = None
            if code in ("G1", "G2", "G3"):
                enabled = self.orch.toggle_group(code)  # type: ignore[arg-type]
                toast = f"{code} → {'ON' if enabled else 'OFF'}"
            await self._respond_callback(query, toast, self._settings_text(), self._settings_keyboard())
            return

        if data == "toggle:cicil":
            new_state = not self.orch.runtime_state.cicil_enabled
            self.orch.set_cicil(new_state)
            await self._respond_callback(
                query,
                f"Cicil → {'ON' if new_state else 'OFF'}",
                self._settings_text(),
                self._settings_keyboard(),
            )
            return

        if data == "cycle:layers":
            cur = self.orch.runtime_state.equal_layer_count
            nxt = 2 if cur >= 4 else cur + 1
            self.orch.set_equal_layer_count(nxt)
            await self._respond_callback(
                query,
                f"Layers → {nxt}×{self.settings.fixed_layer_lot:.2f}",
                self._settings_text(),
                self._settings_keyboard(),
            )
            return

        if data.startswith("confirm_cmd:"):
            action = data.split(":", 1)[1]
            label = "CLOSE ALL positions & pending orders" if action == "CLOSE_ALL" else "CANCEL ALL pending orders"
            text = (
                f"{_box_header('CONFIRM ACTION')}\n"
                f"Are you sure you want to\n<b>{label}</b>?"
            )
            await self._respond_callback(query, None, text, self._confirm_cmd_keyboard(action))
            return

        if data.startswith("cmd:"):
            action = data.split(":", 1)[1]
            self.orch.send_remote_command(action)  # type: ignore[arg-type]
            if action in ("CLOSE_ALL", "CANCEL_PENDING", "UNLOCK_HALT"):
                await self._respond_callback(
                    query,
                    f"Sent {action}",
                    f"{self._controls_text()}\n\n<blockquote>✓ Sent <code>{action}</code> to MT5 EA.</blockquote>",
                    self._controls_keyboard(),
                )
            else:
                await self._respond_callback(
                    query,
                    f"Sent {action}",
                    f"{self._status_text()}\n\n<blockquote>✓ Sent <code>{action}</code> to MT5 EA.</blockquote>",
                    self._home_keyboard(),
                )
            return

        if data.startswith("exec:"):
            sig_id = data.split(":", 1)[1]
            msg = await self.orch.confirm_execute(sig_id)
            await self._respond_callback(query, "Executed", msg)
            return

        if data.startswith("skip:"):
            sig_id = data.split(":", 1)[1]
            msg = self.orch.confirm_skip(sig_id)
            await self._respond_callback(query, "Skipped", msg)
            return

        if data.startswith("cancel_sig:"):
            tag = data.split(":", 1)[1]
            self.orch.send_remote_command("CANCEL_SIGNAL", target_tag=tag)
            await self._respond_callback(
                query,
                f"Cancelling {tag}",
                f"✕ Sent <code>CANCEL_SIGNAL</code> for <code>{html.escape(tag)}</code>.",
            )

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        if isinstance(err, (TimedOut, NetworkError)):
            logger.warning("Transient Telegram network error: %s", err)
            return
        logger.error("Unhandled Telegram bot error: %s", err)

    def build_app(self) -> Application | None:
        if not self.settings.telegram_bot_token:
            logger.warning("Control bot disabled (TELEGRAM_BOT_TOKEN missing).")
            return None

        api_limits = httpx.Limits(
            max_connections=32,
            max_keepalive_connections=16,
            keepalive_expiry=120.0,
        )
        poll_limits = httpx.Limits(
            max_connections=4,
            max_keepalive_connections=4,
            keepalive_expiry=120.0,
        )
        api_request = HTTPXRequest(
            connection_pool_size=32,
            connect_timeout=10.0,
            read_timeout=15.0,
            write_timeout=15.0,
            pool_timeout=10.0,
            http_version="1.1",
            httpx_kwargs={
                "limits": api_limits,
                "transport": httpx.AsyncHTTPTransport(
                    local_address="0.0.0.0",
                    http2=False,
                    limits=api_limits,
                ),
            },
        )
        poll_request = HTTPXRequest(
            connection_pool_size=4,
            connect_timeout=10.0,
            read_timeout=30.0,
            write_timeout=15.0,
            pool_timeout=10.0,
            http_version="1.1",
            httpx_kwargs={
                "limits": poll_limits,
                "transport": httpx.AsyncHTTPTransport(
                    local_address="0.0.0.0",
                    http2=False,
                    limits=poll_limits,
                ),
            },
        )

        app = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            .request(api_request)
            .get_updates_request(poll_request)
            .concurrent_updates(True)
            .build()
        )
        app.add_error_handler(self._on_error)
        app.add_handler(CommandHandler("start", self._cmd_start))
        app.add_handler(CommandHandler("status", self._cmd_start))
        app.add_handler(CommandHandler("positions", self._cmd_positions))
        app.add_handler(CommandHandler("settings", self._cmd_settings))
        app.add_handler(CommandHandler("groups", self._cmd_settings))
        app.add_handler(CommandHandler("mode", self._cmd_mode))
        app.add_handler(CommandHandler("cicil", self._cmd_cicil))
        app.add_handler(CommandHandler("layers", self._cmd_layers))
        app.add_handler(CommandHandler("scorecard", self._cmd_scorecard))
        app.add_handler(CommandHandler("help", self._cmd_help))
        app.add_handler(CommandHandler("test_signal", self._cmd_test_signal))
        app.add_handler(CommandHandler("be", lambda u, c: self._cmd_remote("MOVE_BE_NOW", u)))
        app.add_handler(CommandHandler("cancel_pending", lambda u, c: self._cmd_remote("CANCEL_PENDING", u)))
        app.add_handler(CommandHandler("close_all", lambda u, c: self._cmd_remote("CLOSE_ALL", u)))
        app.add_handler(CommandHandler("unlock_halt", lambda u, c: self._cmd_remote("UNLOCK_HALT", u)))
        app.add_handler(CallbackQueryHandler(self._on_callback))
        self.app = app
        return app
