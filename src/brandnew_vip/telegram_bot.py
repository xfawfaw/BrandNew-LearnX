"""Private Telegram control bot with Auto/Confirm/Pause modes, group toggles, and scorecards."""

from __future__ import annotations

import html
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from .schemas import ExecutionMode, GroupCode, ParsedVipSignal, PyramidPlanResult

if TYPE_CHECKING:
    from .main import VipOrchestrator

logger = logging.getLogger(__name__)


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
    currency: str = "USC",
) -> str:
    icon = "🟢" if signal.direction == "BUY" else "🔴"
    lines = [
        f"<b>{html.escape(heading)}</b>",
        f"{icon} <b>{signal.group_code}</b> ({html.escape(signal.group_name)}) | <b>XAUUSD {signal.direction}</b>",
        f"Zone: <code>{signal.zone_start:.2f} → {signal.zone_end:.2f}</code> | SL: <code>{signal.sl:.2f}</code>",
        f"TP1: <code>{signal.tp1:.2f}</code> | TP2: <code>{signal.tp2:.2f}</code> | TP3: <code>{signal.tp3:.2f}</code>",
        f"Invalidate on: <code>{signal.invalidate_on}</code> | Total: <code>{plan.total_lots:.2f} lots</code> ({plan.estimated_risk_pct:.2f}% / {plan.estimated_risk_money:.1f} {currency})",
    ]
    if plan.layers:
        layer_str = " · ".join(f"{l.label}:{l.lot:.2f}@{l.price:.2f}" for l in plan.layers)
        lines.append(f"Ladder: <code>{html.escape(layer_str)}</code>")
    if signal.filtered_typos:
        lines.append(f"Filtered typos: <code>{html.escape(', '.join(signal.filtered_typos))}</code>")
    if plan.warning:
        lines.append(f"⚠️ <i>{html.escape(plan.warning)}</i>")
    return "\n".join(lines)


class VipControlBot:
    """Private Telegram bot controlling execution mode, groups, and emergency actions."""

    def __init__(self, orchestrator: VipOrchestrator) -> None:
        self.orch = orchestrator
        self.settings = orchestrator.settings
        self.allowed_ids = set(self.settings.telegram_allowed_user_ids)
        self.app: Application | None = None

    def _is_authorized(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.allowed_ids

    def _control_keyboard(self) -> InlineKeyboardMarkup:
        rs = self.orch.runtime_state
        m = rs.mode
        row3 = [
            InlineKeyboardButton(
                f"Cicil: {'ON' if rs.cicil_enabled else 'OFF'}",
                callback_data="toggle:cicil",
            ),
        ]
        if self.settings.fixed_layer_lot > 0.0:
            row3.append(
                InlineKeyboardButton(
                    f"Layers: {rs.equal_layer_count}x{self.settings.fixed_layer_lot:.2f}",
                    callback_data="cycle:layers",
                )
            )
        row3.extend(
            [
                InlineKeyboardButton("Scorecard", callback_data="act:scorecard"),
                InlineKeyboardButton("Status", callback_data="act:status"),
            ]
        )
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"{'■ ' if m == 'auto' else ''}Auto", callback_data="mode:auto"),
                    InlineKeyboardButton(f"{'■ ' if m == 'confirm' else ''}Confirm", callback_data="mode:confirm"),
                    InlineKeyboardButton(f"{'■ ' if m == 'pause' else ''}Pause", callback_data="mode:pause"),
                ],
                [
                    InlineKeyboardButton(f"G1: {'ON' if rs.group_enabled.get('G1') else 'OFF'}", callback_data="grp:G1"),
                    InlineKeyboardButton(f"G2: {'ON' if rs.group_enabled.get('G2') else 'OFF'}", callback_data="grp:G2"),
                    InlineKeyboardButton(f"G3: {'ON' if rs.group_enabled.get('G3') else 'OFF'}", callback_data="grp:G3"),
                ],
                row3,
                [
                    InlineKeyboardButton("Move BE", callback_data="cmd:MOVE_BE_NOW"),
                    InlineKeyboardButton("Cancel Pend", callback_data="cmd:CANCEL_PENDING"),
                    InlineKeyboardButton("Close All", callback_data="cmd:CLOSE_ALL"),
                ],
            ]
        )

    def _status_text(self) -> str:
        ea = self.orch.last_ea_state
        rs = self.orch.runtime_state
        if self.settings.fixed_layer_lot > 0.0:
            layer_desc = f"{rs.equal_layer_count}x {self.settings.fixed_layer_lot:.2f} equal"
        else:
            layer_desc = "-".join(str(w) for w in self.settings.pyramid_weights)
        lines = [
            "<b>BrandNew-LearningX VIP Copier</b>",
            f"Mode: <b>{rs.mode.upper()}</b> | Cicil: <b>{'ON' if rs.cicil_enabled else 'OFF'}</b>",
            (
                f"Groups: G1={'ON' if rs.group_enabled.get('G1') else 'OFF'} · "
                f"G2={'ON' if rs.group_enabled.get('G2') else 'OFF'} · "
                f"G3={'ON' if rs.group_enabled.get('G3') else 'OFF'}"
            ),
            f"Layers: <code>{layer_desc}</code> | "
            f"MaxSig: <code>{self.settings.max_concurrent_signals}</code> | "
            f"Risk/Sig: <code>{self.settings.max_risk_per_signal_pct:.1f}%</code> | "
            f"HardCap: <code>{self.settings.hard_max_risk_per_signal_pct:.1f}%</code>",
        ]
        if ea is None:
            lines.append("MT5 EA: <i>No ea_state.json snapshot yet</i>")
        else:
            age = max(0, int(time.time()) - ea.updated_at_unix)
            lines.append(
                f"Account: <code>{ea.symbol}</code> | Eq: <code>{ea.equity:.2f} {ea.currency}</code> | "
                f"Bal: <code>{ea.balance:.2f}</code> | Spread: <code>${ea.spread_usd:.2f}</code>"
            )
            lines.append(
                f"Open: <code>{len(ea.open_positions)}</code> | Pending: <code>{len(ea.pending_orders)}</code> | "
                f"Halt: <code>{ea.daily_halt}</code> | EA Paused: <code>{ea.paused}</code> | Age: <code>{age}s</code>"
            )
        return "\n".join(lines)

    def _scorecard_text(self) -> str:
        cards = self.orch.journal.get_group_scorecards(days=30)
        lines = ["<b>30-Day VIP Per-Group Scorecard</b>"]
        for c in cards:
            lines.append(
                f"<b>{c.group_code}</b>: sig {c.signals_queued}/{c.signals_received} (rej {c.signals_rejected}) | "
                f"trades {c.trades_closed} ({c.wins}W/{c.losses}L, {c.win_rate_pct:.1f}%) | "
                f"PF {c.profit_factor:.2f} | Net <code>{c.net_pnl:+.2f}</code>"
            )
        return "\n".join(lines)

    async def broadcast(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        if self.app is None or not self.allowed_ids:
            return
        for uid in self.allowed_ids:
            try:
                await self.app.bot.send_message(
                    chat_id=uid,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed sending Telegram message to %s: %s", uid, exc)

    async def _guard(self, update: Update) -> bool:
        uid = update.effective_user.id if update.effective_user else None
        if not self._is_authorized(uid):
            if update.message:
                await update.message.reply_text("Unauthorized.")
            return False
        return True

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        await update.message.reply_text(
            self._status_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._control_keyboard(),
        )

    async def _cmd_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        arg = (context.args[0].lower() if context.args else "").strip()
        if arg not in ("auto", "confirm", "pause"):
            await update.message.reply_text("Usage: /mode auto|confirm|pause")
            return
        self.orch.set_mode(arg)  # type: ignore[arg-type]
        await update.message.reply_text(
            f"Mode set to <b>{arg.upper()}</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=self._control_keyboard(),
        )

    async def _cmd_groups(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        await update.message.reply_text(
            self._status_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._control_keyboard(),
        )

    async def _cmd_cicil(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        arg = (context.args[0].lower() if context.args else "").strip()
        if arg not in ("on", "off"):
            await update.message.reply_text("Usage: /cicil on|off")
            return
        self.orch.set_cicil(arg == "on")
        await update.message.reply_text(
            f"Cicil set to <b>{arg.upper()}</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=self._control_keyboard(),
        )

    async def _cmd_layers(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        arg = (context.args[0] if context.args else "").strip()
        if arg not in ("2", "3", "4"):
            await update.message.reply_text("Usage: /layers 2|3|4")
            return
        count = self.orch.set_equal_layer_count(int(arg))
        await update.message.reply_text(
            f"Equal layers set to <b>{count}x {self.settings.fixed_layer_lot:.2f}</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=self._control_keyboard(),
        )

    async def _cmd_scorecard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        await update.message.reply_text(self._scorecard_text(), parse_mode=ParseMode.HTML)

    async def _cmd_test_signal(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update) or not update.message:
            return
        raw = update.message.text or ""
        parts = raw.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            await update.message.reply_text("Usage: /test_signal <paste VIP signal text>")
            return
        summary = await self.orch.handle_manual_test_signal(parts[1].strip())
        await update.message.reply_text(summary, parse_mode=ParseMode.HTML)

    async def _cmd_remote(self, action: str, update: Update) -> None:
        if not await self._guard(update) or not update.message:
            return
        self.orch.send_remote_command(action)  # type: ignore[arg-type]
        await update.message.reply_text(f"Sent EA command: <code>{action}</code>", parse_mode=ParseMode.HTML)

    async def _on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        uid = query.from_user.id if query.from_user else None
        if not self._is_authorized(uid):
            await query.answer("Unauthorized", show_alert=True)
            return

        data = query.data or ""
        await query.answer()

        if data.startswith("mode:"):
            mode = data.split(":", 1)[1]
            if mode in ("auto", "confirm", "pause"):
                self.orch.set_mode(mode)  # type: ignore[arg-type]
            await query.edit_message_text(
                self._status_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=self._control_keyboard(),
            )
            return

        if data.startswith("grp:"):
            code = data.split(":", 1)[1]
            if code in ("G1", "G2", "G3"):
                self.orch.toggle_group(code)  # type: ignore[arg-type]
            await query.edit_message_text(
                self._status_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=self._control_keyboard(),
            )
            return

        if data == "toggle:cicil":
            self.orch.set_cicil(not self.orch.runtime_state.cicil_enabled)
            await query.edit_message_text(
                self._status_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=self._control_keyboard(),
            )
            return

        if data == "cycle:layers":
            cur = self.orch.runtime_state.equal_layer_count
            nxt = 2 if cur >= 4 else cur + 1
            self.orch.set_equal_layer_count(nxt)
            await query.edit_message_text(
                self._status_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=self._control_keyboard(),
            )
            return

        if data == "act:status":
            await query.edit_message_text(
                self._status_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=self._control_keyboard(),
            )
            return

        if data == "act:scorecard":
            await query.message.reply_text(self._scorecard_text(), parse_mode=ParseMode.HTML)
            return

        if data.startswith("cmd:"):
            action = data.split(":", 1)[1]
            self.orch.send_remote_command(action)  # type: ignore[arg-type]
            await query.message.reply_text(f"Sent EA command: <code>{action}</code>", parse_mode=ParseMode.HTML)
            return

        if data.startswith("exec:"):
            sig_id = data.split(":", 1)[1]
            msg = await self.orch.confirm_execute(sig_id)
            await query.edit_message_text(msg, parse_mode=ParseMode.HTML)
            return

        if data.startswith("skip:"):
            sig_id = data.split(":", 1)[1]
            msg = self.orch.confirm_skip(sig_id)
            await query.edit_message_text(msg, parse_mode=ParseMode.HTML)
            return

        if data.startswith("cancel_sig:"):
            tag = data.split(":", 1)[1]
            self.orch.send_remote_command("CANCEL_SIGNAL", target_tag=tag)
            await query.edit_message_text(
                f"❌ Sent <code>CANCEL_SIGNAL</code> for <code>{html.escape(tag)}</code>.",
                parse_mode=ParseMode.HTML,
            )

    def build_app(self) -> Application | None:
        if not self.settings.telegram_bot_token:
            logger.warning("Control bot disabled (TELEGRAM_BOT_TOKEN missing).")
            return None

        app = Application.builder().token(self.settings.telegram_bot_token).build()
        app.add_handler(CommandHandler("start", self._cmd_start))
        app.add_handler(CommandHandler("status", self._cmd_start))
        app.add_handler(CommandHandler("mode", self._cmd_mode))
        app.add_handler(CommandHandler("groups", self._cmd_groups))
        app.add_handler(CommandHandler("cicil", self._cmd_cicil))
        app.add_handler(CommandHandler("layers", self._cmd_layers))
        app.add_handler(CommandHandler("scorecard", self._cmd_scorecard))
        app.add_handler(CommandHandler("test_signal", self._cmd_test_signal))
        app.add_handler(CommandHandler("be", lambda u, c: self._cmd_remote("MOVE_BE_NOW", u)))
        app.add_handler(CommandHandler("cancel_pending", lambda u, c: self._cmd_remote("CANCEL_PENDING", u)))
        app.add_handler(CommandHandler("close_all", lambda u, c: self._cmd_remote("CLOSE_ALL", u)))
        app.add_handler(CommandHandler("unlock_halt", lambda u, c: self._cmd_remote("UNLOCK_HALT", u)))
        app.add_handler(CallbackQueryHandler(self._on_callback))
        self.app = app
        return app
