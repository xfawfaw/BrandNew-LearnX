"""Tests for equal fixed-lot (2-4x 0.01) 500K IDR Standard and dynamic Cent pyramid modes."""

from __future__ import annotations

from src.brandnew_vip.config import Settings
from src.brandnew_vip.pyramid import build_pyramid_plan
from src.brandnew_vip.schemas import EaPosition, EaState, ParsedVipSignal


def _sample_buy(
    sig_id: str = "G2_1_aaaa",
    group_code: str = "G2",
    zone_start: float = 3634.0,
    zone_end: float = 3632.0,
    sl: float = 3630.0,
    tp1: float = 3636.0,
    tp3: float = 3644.0,
    invalidate_on: str = "TP3",
) -> ParsedVipSignal:
    return ParsedVipSignal(
        signal_id=sig_id,
        group_code=group_code,  # type: ignore[arg-type]
        group_name=group_code,
        direction="BUY",
        zone_start=zone_start,
        zone_end=zone_end,
        sl=sl,
        tp1=tp1,
        tp2=(tp1 + tp3) / 2.0,
        tp3=tp3,
        invalidate_on=invalidate_on,  # type: ignore[arg-type]
    )


def _cent_state(equity: float = 3000.0, bid: float = 3635.0, ask: float = 3635.30) -> EaState:
    return EaState(
        updated_at_unix=1700000000,
        symbol="XAUUSDc",
        currency="USC",
        balance=equity,
        equity=equity,
        bid=bid,
        ask=ask,
        spread_usd=round(ask - bid, 3),
        tick_value=1.0,
        tick_size=0.01,
        vol_min=0.01,
        vol_step=0.01,
        vol_max=100.0,
    )


def _idr_std_state(equity: float = 500000.0, bid: float = 3635.0, ask: float = 3635.30) -> EaState:
    return EaState(
        updated_at_unix=1700000000,
        symbol="XAUUSDm",
        currency="IDR",
        balance=equity,
        equity=equity,
        bid=bid,
        ask=ask,
        spread_usd=round(ask - bid, 3),
        tick_value=16500.0,  # 1 tick ($0.01) per 1.00 Standard lot = $1 = 16,500 IDR (=> 16,500 IDR/$1 per 0.01 lot)
        tick_size=0.01,
        vol_min=0.01,
        vol_step=0.01,
        vol_max=100.0,
    )


def test_idr_500k_standard_2_3_4_equal_001_layers() -> None:
    settings = Settings(
        mt5_symbol="XAUUSDm",
        fixed_layer_lot=0.01,
        pyramid_weights=[1, 1, 1],
        max_concurrent_signals=1,
        max_risk_per_signal_pct=35.0,
        hard_max_risk_per_signal_pct=45.0,
        max_total_open_risk_pct=50.0,
        limit_spread_buffer_usd=0.10,
        cicil_enabled=False,
    )
    state = _idr_std_state(500000.0)

    for n in (2, 3, 4):
        res = build_pyramid_plan(
            _sample_buy(),
            state,
            settings,
            layer_weights_override=[1] * n,
        )
        assert res.approved is True, f"{n} layers failed: {res.reason}"
        assert res.payload is not None
        assert len(res.layers) == n
        assert all(layer.lot == 0.01 for layer in res.layers)
        assert res.total_lots == round(0.01 * n, 2)
        assert res.layers[0].price == 3634.10
        assert res.layers[-1].price == 3632.10
        # Unused payload slots remain 0.0
        assert res.payload.layer5_lot == 0.0
        if n == 2:
            assert res.payload.layer3_lot == 0.0
            assert res.payload.layer4_lot == 0.0
        elif n == 3:
            assert res.payload.layer4_lot == 0.0


def test_idr_500k_rejects_oversized_4_layer_wide_sl() -> None:
    settings = Settings(
        fixed_layer_lot=0.01,
        pyramid_weights=[1, 1, 1, 1],
        max_risk_per_signal_pct=35.0,
        hard_max_risk_per_signal_pct=45.0,
        max_total_open_risk_pct=50.0,
    )
    # Wide zone 3636-3632 with SL 3628 => avg SL dist ~6.10 + 0.30 spread = 6.40 * 4 * 16500 = 422,400 IDR (84.5%)
    wide_buy = _sample_buy(zone_start=3636.0, zone_end=3632.0, sl=3628.0, tp1=3638.0, tp3=3648.0)
    res = build_pyramid_plan(wide_buy, _idr_std_state(500000.0, bid=3637.0, ask=3637.30), settings)
    assert res.approved is False
    assert "hard cap" in res.reason


def test_max_concurrent_signals_blocks_second_setup() -> None:
    settings = Settings(
        fixed_layer_lot=0.01,
        pyramid_weights=[1, 1, 1],
        max_concurrent_signals=1,
        max_risk_per_signal_pct=35.0,
        hard_max_risk_per_signal_pct=45.0,
        max_total_open_risk_pct=50.0,
    )
    state = _idr_std_state(500000.0, bid=3646.0, ask=3646.30)
    state.open_positions = [
        EaPosition(
            ticket=501,
            type="BUY",
            volume=0.01,
            open_price=3620.0,
            sl=3616.0,
            tp=3630.0,
            profit=0.0,
            comment="BN_G1_AAAA1111_L1",
        )
    ]
    res = build_pyramid_plan(
        _sample_buy(sig_id="G2_2_bbbb", group_code="G2", zone_start=3645.0, zone_end=3643.0, sl=3641.0, tp1=3647.0, tp3=3655.0),
        state,
        settings,
    )
    assert res.approved is False
    assert "Max concurrent signals" in res.reason


def test_cent_3000_usc_builds_strict_12345_pyramid() -> None:
    settings = Settings(
        fixed_layer_lot=0.0,
        pyramid_weights=[1, 2, 3, 4, 5],
        max_concurrent_signals=3,
        max_risk_per_signal_pct=3.0,
        hard_max_risk_per_signal_pct=6.0,
        max_total_open_risk_pct=6.0,
        limit_spread_buffer_usd=0.10,
        cicil_enabled=False,
    )
    res = build_pyramid_plan(_sample_buy(), _cent_state(3000.0), settings)
    assert res.approved is True
    assert res.payload is not None
    assert len(res.layers) == 5
    base = res.layers[0].lot
    assert base >= 0.01
    assert [round(l.lot / base) for l in res.layers] == [1, 2, 3, 4, 5]
    assert res.layers[0].price == 3634.10
    assert res.layers[4].price == 3632.10
    assert res.estimated_risk_pct <= 3.05


def test_tiny_standard_30_usd_rejected_by_dynamic_hard_cap() -> None:
    settings = Settings(
        fixed_layer_lot=0.0,
        pyramid_weights=[1, 2, 3, 4, 5],
        max_concurrent_signals=3,
        max_risk_per_signal_pct=3.0,
        hard_max_risk_per_signal_pct=6.0,
        max_total_open_risk_pct=6.0,
    )
    std_state = EaState(
        symbol="XAUUSDm",
        currency="USD",
        balance=30.0,
        equity=30.0,
        bid=3635.0,
        ask=3635.30,
        spread_usd=0.30,
        tick_value=1.0,
        tick_size=0.01,
        vol_min=0.01,
        vol_step=0.01,
        vol_max=100.0,
    )
    res = build_pyramid_plan(_sample_buy(), std_state, settings)
    assert res.approved is False
    assert "Standard Cent" in res.reason
    assert res.estimated_risk_pct > 100.0


def test_overlap_guard_blocks_correlated_group_same_zone() -> None:
    settings = Settings(fixed_layer_lot=0.0, pyramid_weights=[1, 2, 3, 4, 5], max_concurrent_signals=3, overlap_zone_usd=2.50, max_risk_per_signal_pct=3.0, hard_max_risk_per_signal_pct=6.0, max_total_open_risk_pct=6.0)
    active = [_sample_buy(sig_id="G1_1", group_code="G1", zone_start=3635.0, zone_end=3633.0)]
    new_sig = _sample_buy(sig_id="G2_2", group_code="G2", zone_start=3634.0, zone_end=3632.0)
    res = build_pyramid_plan(new_sig, _cent_state(3000.0), settings, active_signals=active)
    assert res.approved is False
    assert "Overlap guard" in res.reason


def test_pending_limit_allowed_when_live_price_above_tp1_or_below_tp3() -> None:
    settings = Settings(
        fixed_layer_lot=0.01,
        pyramid_weights=[1, 1],
        max_risk_per_signal_pct=35.0,
        hard_max_risk_per_signal_pct=45.0,
        max_total_open_risk_pct=50.0,
    )
    # Real G3 BUY 3607-3605 SL 3603 TP1 3609 while live price is 3613.95 (above TP1 before fill!)
    g3_buy = _sample_buy(
        sig_id="G3_3689",
        group_code="G3",
        zone_start=3607.0,
        zone_end=3605.0,
        sl=3603.0,
        tp1=3609.0,
        tp3=3617.0,
        invalidate_on="TP1",
    )
    res_buy = build_pyramid_plan(g3_buy, _idr_std_state(500000.0, bid=3613.95, ask=3614.15), settings)
    assert res_buy.approved is True

    # Real G1 SELL 3628-3630 SL 3632 TP1 3626 TP3 3618 while live price is 3590.06 (below TP3 before fill!)
    g1_sell = ParsedVipSignal(
        signal_id="G1_42788",
        group_code="G1",
        group_name="VIP SCALPING XAUUSD",
        direction="SELL",
        zone_start=3628.0,
        zone_end=3630.0,
        sl=3632.0,
        tp1=3626.0,
        tp2=3622.0,
        tp3=3618.0,
        invalidate_on="TP3",
    )
    res_sell = build_pyramid_plan(g1_sell, _idr_std_state(500000.0, bid=3589.86, ask=3590.06), settings)
    assert res_sell.approved is True

    # Live price past SL is STILL rejected
    res_sl = build_pyramid_plan(g3_buy, _idr_std_state(500000.0, bid=3602.50, ask=3602.70), settings)
    assert res_sl.approved is False
    assert "SL" in res_sl.reason


def test_cicil_is_math_derived_and_respects_tp1_room() -> None:
    settings = Settings(fixed_layer_lot=0.0, pyramid_weights=[1, 2, 3, 4, 5], max_concurrent_signals=3, cicil_enabled=True, cicil_lot=0.01, max_risk_per_signal_pct=3.0, hard_max_risk_per_signal_pct=6.0, max_total_open_risk_pct=6.0)
    res = build_pyramid_plan(_sample_buy(zone_start=3634.0, tp1=3636.0), _cent_state(3000.0), settings)
    assert res.approved is True
    assert res.payload is not None
    assert res.payload.cicil_price == 3635.0
    assert res.payload.cicil_lot == 0.01


def test_global_open_risk_cap_blocks_excess_exposure() -> None:
    settings = Settings(fixed_layer_lot=0.0, pyramid_weights=[1, 2, 3, 4, 5], max_concurrent_signals=3, max_risk_per_signal_pct=3.0, hard_max_risk_per_signal_pct=6.0, max_total_open_risk_pct=5.0)
    state = _cent_state(3000.0, bid=3646.0, ask=3646.30)
    # Existing position risking ~4.3% (0.30 lots * $4.30 * 100 = 129 USC)
    state.open_positions = [
        EaPosition(
            ticket=999,
            type="BUY",
            volume=0.30,
            open_price=3620.0,
            sl=3616.0,
            tp=3630.0,
            profit=0.0,
        )
    ]
    res = build_pyramid_plan(
        _sample_buy(zone_start=3645.0, zone_end=3643.0, sl=3641.0, tp1=3647.0, tp3=3655.0),
        state,
        settings,
    )
    assert res.approved is False
    assert "Global open risk cap" in res.reason
