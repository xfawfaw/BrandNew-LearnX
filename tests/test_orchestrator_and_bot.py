"""Tests for orchestrator routing (auto/confirm/pause), HMR blackout, and session guards."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.brandnew_vip.config import Settings
from src.brandnew_vip.main import VipOrchestrator
from src.brandnew_vip.schemas import CalendarEvent, EaState
from src.brandnew_vip.sessions import evaluate_session


def _make_orchestrator(tmp_path: Path, mode: str = "auto") -> VipOrchestrator:
    ipc = tmp_path / "ipc"
    ipc.mkdir(parents=True, exist_ok=True)
    state = EaState(
        updated_at_unix=int(datetime.now(timezone.utc).timestamp()),
        symbol="XAUUSDc",
        currency="USC",
        balance=3000.0,
        equity=3000.0,
        bid=3635.0,
        ask=3635.30,
        spread_usd=0.30,
        tick_value=1.0,
        tick_size=0.01,
        vol_min=0.01,
        vol_step=0.01,
        vol_max=100.0,
    )
    (ipc / "ea_state.json").write_text(json.dumps(state.model_dump()), encoding="utf-8")

    settings = Settings(
        mt5_common_files_dir=ipc,
        journal_db_path=tmp_path / "journal.db",
        runtime_state_path=tmp_path / "runtime.json",
        calendar_cache_path=tmp_path / "cal.json",
        default_execution_mode=mode,  # type: ignore[arg-type]
        block_rollover_and_weekend=False,
        block_friday_late=False,
    )
    orch = VipOrchestrator(settings=settings)
    orch.bot.broadcast = AsyncMock()  # type: ignore[method-assign]
    return orch


SAMPLE_G2_BUY = """🟢 XAUUSD | BUY SIGNAL
Entry Zone: 3634.00 - 3632.00
TP1: 3636.00
TP2: 3638.00
TP3: 3644.00
SL: 3630.00
"""


@pytest.mark.asyncio
async def test_auto_mode_queues_signal_and_admin_cancel_targets_it(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path, mode="auto")
    out = await orch.handle_channel_message("G2", "VIP Day Trading", SAMPLE_G2_BUY, 55, None, False)
    assert out == "QUEUED_AUTO"
    queued = list(orch.bridge.signals_dir.glob("*.json"))
    assert len(queued) == 1

    # Analyst replies INVALID
    cmd_out = await orch.handle_channel_message("G2", "VIP Day Trading", "INVALID", 56, 55, False)
    assert cmd_out == "ADMIN_CANCEL_SIGNAL"
    cmd_data = json.loads(orch.bridge.command_path.read_text(encoding="utf-8"))
    assert cmd_data["action"] == "CANCEL_SIGNAL"
    assert cmd_data["target_tag"].startswith("BN_G2_")


@pytest.mark.asyncio
async def test_confirm_mode_waits_for_execute_callback(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path, mode="confirm")
    out = await orch.handle_channel_message("G2", "VIP Day Trading", SAMPLE_G2_BUY, 77, None, False)
    assert out == "PENDING_CONFIRM"
    assert list(orch.bridge.signals_dir.glob("*.json")) == []
    assert len(orch.pending_confirms) == 1

    sig_id = next(iter(orch.pending_confirms))
    msg = await orch.confirm_execute(sig_id)
    assert "CONFIRMED" in msg
    assert len(list(orch.bridge.signals_dir.glob("*.json"))) == 1


@pytest.mark.asyncio
async def test_hmr_blackout_blocks_auto_execution(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path, mode="auto")
    orch.feeds._calendar_cache = [
        CalendarEvent(
            title="US CPI m/m",
            country="USD",
            impact="High",
            event_time_utc=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
    ]
    out = await orch.handle_channel_message("G2", "VIP Day Trading", SAMPLE_G2_BUY, 88, None, False)
    assert out == "REJECTED_HMR"
    assert list(orch.bridge.signals_dir.glob("*.json")) == []


def test_session_guards_rollover_and_weekend() -> None:
    sat = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    assert evaluate_session(sat).blocked is True
    rollover = datetime(2026, 12, 16, 21, 30, tzinfo=timezone.utc)
    assert evaluate_session(rollover).blocked is True
    fri_late = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)
    assert evaluate_session(fri_late).blocked is True
    london = datetime(2026, 12, 16, 8, 30, tzinfo=timezone.utc)
    assert evaluate_session(london).blocked is False


def test_equal_layer_count_persists_and_clamps(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path, mode="auto")
    assert orch.set_equal_layer_count(4) == 4
    assert orch.set_equal_layer_count(9) == 4
    assert orch.set_equal_layer_count(1) == 2
    assert orch._active_layer_weights_override() == [1, 1]


def test_bot_formatters_and_dashboard_views(tmp_path: Path) -> None:
    from src.brandnew_vip.parser import parse_vip_message
    from src.brandnew_vip.pyramid import build_pyramid_plan
    from src.brandnew_vip.telegram_bot import format_money, format_plan_html, meter_bar

    assert format_money(500000, "IDR") == "Rp 500,000"
    assert format_money(125000, "IDR", signed=True) == "+Rp 125,000"
    assert format_money(-80000, "IDR", signed=True) == "-Rp 80,000"
    assert format_money(30.0, "USD") == "$30.00"
    assert format_money(3000.0, "USC") == "3,000.00 USC"
    assert len(meter_bar(0.5, width=8)) == 8

    orch = _make_orchestrator(tmp_path, mode="auto")
    assert "BRANDNEW-VIP" in orch.bot._status_text()
    assert "LIVE POSITIONS" in orch.bot._positions_text()
    assert "SETTINGS &amp; CHANNELS" in orch.bot._settings_text()
    assert "7D VIP SCORECARD" in orch.bot._scorecard_text(days=7)
    assert "30D VIP SCORECARD" in orch.bot._scorecard_text(days=30)
    assert "EMERGENCY CONTROLS" in orch.bot._controls_text()
    assert "COMMAND REFERENCE" in orch.bot._help_text()

    parsed = parse_vip_message(SAMPLE_G2_BUY, "G2", "VIP Day Trading")
    assert parsed is not None
    plan = build_pyramid_plan(parsed, orch.last_ea_state, orch.settings, layer_weights_override=[1, 1])
    assert plan.approved is True
    card = format_plan_html(parsed, plan, "AUTO-QUEUED VIP SIGNAL", currency="USC")
    assert "ORDER LADDER" in card
    assert "RISK" in card


@pytest.mark.asyncio
async def test_safe_edit_ignores_not_modified(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from telegram.error import BadRequest

    orch = _make_orchestrator(tmp_path, mode="auto")
    query = MagicMock()
    query.edit_message_text = AsyncMock(
        side_effect=BadRequest("Message is not modified: specified new message content")
    )
    # Must swallow cleanly without raising
    await orch.bot._safe_edit(query, "same text")
    query.edit_message_text.assert_awaited_once()
