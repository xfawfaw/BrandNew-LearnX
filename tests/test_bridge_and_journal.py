"""Tests for atomic queued bridge, SQLite journal reconciliation, and per-group scorecards."""

from __future__ import annotations

import json
import time
from pathlib import Path

from src.brandnew_vip.bridge import VipMt5Bridge
from src.brandnew_vip.journal import VipJournal
from src.brandnew_vip.schemas import EaClosedDeal, EaState, ParsedVipSignal, VipEaSignalPayload


def test_bridge_queues_multiple_signals_without_overwrite(tmp_path: Path) -> None:
    bridge = VipMt5Bridge(tmp_path / "ipc")
    now_ts = int(time.time())
    for idx, grp in enumerate(("G1", "G2", "G3"), start=1):
        payload = VipEaSignalPayload(
            signal_id=f"{grp}_{idx}",
            group_code=grp,  # type: ignore[arg-type]
            direction="BUY",
            generated_at_unix=now_ts,
            expires_at_unix=now_ts + 21600,
            zone_start=3634.0,
            zone_end=3632.0,
            sl_price=3630.0,
            tp1_price=3636.0,
            comment_prefix=f"BN_{grp}_TEST{idx}",
        )
        bridge.write_signal(payload)

    queued = sorted(bridge.signals_dir.glob("*.json"))
    assert len(queued) == 3
    loaded = json.loads(queued[0].read_text(encoding="utf-8"))
    assert loaded["sl_price"] == 3630.0

    cmd = bridge.send_command("CANCEL_SIGNAL", target_tag="BN_G1_TEST1")
    assert cmd.action == "CANCEL_SIGNAL"
    assert bridge.command_path.exists()


def test_journal_reconciles_deals_and_scores_per_group(tmp_path: Path) -> None:
    journal = VipJournal(tmp_path / "vip_journal.db")
    now_ts = int(time.time())

    sig_g1 = ParsedVipSignal(
        signal_id="G1_101_AAAA",
        group_code="G1",
        group_name="VIP SCALPING XAUUSD",
        tg_msg_id=101,
        direction="BUY",
        zone_start=3604.0,
        zone_end=3602.0,
        sl=3600.0,
        tp1=3606.0,
        detected_at_unix=now_ts,
    )
    sig_g2 = ParsedVipSignal(
        signal_id="G2_202_BBBB",
        group_code="G2",
        group_name="VIP Day Trading",
        tg_msg_id=202,
        direction="SELL",
        zone_start=3654.0,
        zone_end=3656.0,
        sl=3658.99,
        tp1=3652.0,
        detected_at_unix=now_ts,
    )
    journal.record_signal(sig_g1, "QUEUED", 2.5, "Auto", "BN_G1_101AAAA", now_ts + 3600)
    journal.record_signal(sig_g2, "QUEUED", 2.8, "Auto", "BN_G2_202BBBB", now_ts + 3600)

    assert journal.find_signal_by_tg_msg("G1", 101) == ("G1_101_AAAA", "BN_G1_101AAAA")

    ea_state = EaState(
        updated_at_unix=now_ts,
        symbol="XAUUSDc",
        currency="USC",
        balance=3050.0,
        equity=3050.0,
        closed_deals=[
            EaClosedDeal(
                ticket=1001,
                deal_ticket=5001,
                type="BUY",
                volume=0.04,
                close_price=3608.0,
                profit=80.0,
                closed_at_unix=now_ts,
                comment="BN_G1_101AAAA_L2",
            ),
            EaClosedDeal(
                ticket=1002,
                deal_ticket=5002,
                type="SELL",
                volume=0.04,
                close_price=3658.99,
                profit=-30.0,
                closed_at_unix=now_ts,
                comment="BN_G2_202BBBB_L1",
            ),
        ],
    )
    journal.reconcile_ea_state(ea_state)
    cards = {c.group_code: c for c in journal.get_group_scorecards(days=30, now_unix=now_ts)}
    assert cards["G1"].wins == 1 and cards["G1"].net_pnl == 80.0
    assert cards["G2"].losses == 1 and cards["G2"].net_pnl == -30.0
    assert cards["ALL"].trades_closed == 2
    assert cards["ALL"].net_pnl == 50.0
    assert cards["ALL"].win_rate_pct == 50.0
