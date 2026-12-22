"""Strict VIP 1-2-3-4-5 pyramid builder, lot sizer, and cross-group risk guards."""

from __future__ import annotations

import math
import time
from typing import Iterable

from .config import Settings
from .schemas import (
    EaState,
    ParsedVipSignal,
    PyramidLayer,
    PyramidPlanResult,
    VipEaSignalPayload,
)


def _round_price(price: float) -> float:
    return round(price, 2)


def _floor_to_step(value: float, step: float) -> float:
    if step <= 0.0:
        return value
    return math.floor((value + 1e-12) / step) * step


def _compute_value_per_usd_per_lot(ea_state: EaState | None) -> float:
    if ea_state is not None and ea_state.tick_value > 0.0 and ea_state.tick_size > 0.0:
        return ea_state.tick_value / ea_state.tick_size
    # Exact fallback for Exness XAUUSDc (100 USC per $1 per 1.00 lot) and XAUUSDm (100 USD)
    return 100.0


def _zones_overlap(
    a_low: float,
    a_high: float,
    b_low: float,
    b_high: float,
    buffer_usd: float,
) -> bool:
    return not (a_high + buffer_usd < b_low or b_high + buffer_usd < a_low)


def _estimate_existing_open_risk_money(
    ea_state: EaState,
    value_per_usd: float,
    spread_pad: float,
) -> float:
    total = 0.0
    for pos in ea_state.open_positions:
        if pos.sl <= 0.0 or pos.volume <= 0.0:
            continue
        if pos.type == "BUY":
            risk_dist = max(0.0, pos.open_price - pos.sl)
        else:
            risk_dist = max(0.0, pos.sl - pos.open_price)
        if risk_dist > 0.0:
            total += pos.volume * (risk_dist + spread_pad) * value_per_usd

    for order in ea_state.pending_orders:
        if order.sl <= 0.0 or order.volume <= 0.0:
            continue
        risk_dist = abs(order.price - order.sl)
        total += order.volume * (risk_dist + spread_pad) * value_per_usd

    return total


def build_pyramid_plan(
    signal: ParsedVipSignal,
    ea_state: EaState | None,
    settings: Settings,
    active_signals: Iterable[ParsedVipSignal] = (),
    blackout_until_unix: int = 0,
    cicil_enabled_override: bool | None = None,
    now_unix: int | None = None,
) -> PyramidPlanResult:
    """Validate risk/overlap/staleness and compute a strict 1-2-3-4-5 pyramid plan."""
    now_ts = int(now_unix if now_unix is not None else time.time())
    is_buy = signal.direction == "BUY"

    # 1. Cross-group overlap guard (prevents G1/G2/G3 double-stacking same zone)
    for active in active_signals:
        if active.direction == signal.direction and _zones_overlap(
            signal.zone_low,
            signal.zone_high,
            active.zone_low,
            active.zone_high,
            settings.overlap_zone_usd,
        ):
            return PyramidPlanResult(
                approved=False,
                reason=(
                    f"Overlap guard: {signal.group_code} {signal.direction} zone "
                    f"({signal.zone_low:.2f}-{signal.zone_high:.2f}) overlaps active "
                    f"{active.group_code} ({active.zone_low:.2f}-{active.zone_high:.2f})."
                ),
            )

    # 2. Live price staleness & invalidation check
    if ea_state is not None and ea_state.bid > 0.0 and ea_state.ask > 0.0:
        if is_buy:
            if ea_state.ask <= signal.sl:
                return PyramidPlanResult(
                    approved=False,
                    reason=f"Stale BUY: live ask {ea_state.ask:.2f} <= SL {signal.sl:.2f}.",
                )
            if signal.invalidate_on == "TP1" and ea_state.bid >= signal.tp1:
                return PyramidPlanResult(
                    approved=False,
                    reason=f"Stale BUY (G3 rule): live bid {ea_state.bid:.2f} already hit TP1 {signal.tp1:.2f}.",
                )
            if signal.invalidate_on == "TP3" and signal.tp3 > 0.0 and ea_state.bid >= signal.tp3:
                return PyramidPlanResult(
                    approved=False,
                    reason=f"Stale BUY: live bid {ea_state.bid:.2f} already hit TP3 {signal.tp3:.2f}.",
                )
        else:
            if ea_state.bid >= signal.sl:
                return PyramidPlanResult(
                    approved=False,
                    reason=f"Stale SELL: live bid {ea_state.bid:.2f} >= SL {signal.sl:.2f}.",
                )
            if signal.invalidate_on == "TP1" and ea_state.ask <= signal.tp1:
                return PyramidPlanResult(
                    approved=False,
                    reason=f"Stale SELL (G3 rule): live ask {ea_state.ask:.2f} already hit TP1 {signal.tp1:.2f}.",
                )
            if signal.invalidate_on == "TP3" and signal.tp3 > 0.0 and ea_state.ask <= signal.tp3:
                return PyramidPlanResult(
                    approved=False,
                    reason=f"Stale SELL: live ask {ea_state.ask:.2f} already hit TP3 {signal.tp3:.2f}.",
                )

    equity = ea_state.equity if (ea_state is not None and ea_state.equity > 0.0) else 0.0
    if equity <= 0.0:
        return PyramidPlanResult(
            approved=False,
            reason="No valid MT5 equity snapshot yet (ea_state.json missing or equity <= 0).",
        )

    value_per_usd = _compute_value_per_usd_per_lot(ea_state)
    vol_min = ea_state.vol_min if (ea_state is not None and ea_state.vol_min > 0.0) else 0.01
    vol_step = ea_state.vol_step if (ea_state is not None and ea_state.vol_step > 0.0) else 0.01
    vol_max = ea_state.vol_max if (ea_state is not None and ea_state.vol_max > 0.0) else 100.0
    raw_spread = ea_state.spread_usd if ea_state is not None else 0.0
    sl_spread_pad = max(raw_spread, 0.30)

    # 3. Compute 5 evenly spaced prices across [zone_start, zone_end] with spread buffer
    weights = list(settings.pyramid_weights)
    n_layers = len(weights)  # always 5
    step_px = (signal.zone_end - signal.zone_start) / float(n_layers - 1)
    buf = settings.limit_spread_buffer_usd
    min_bound = (signal.sl + 0.50) if is_buy else (signal.tp1 + 0.50)
    max_bound = (signal.tp1 - 0.50) if is_buy else (signal.sl - 0.50)

    layer_prices: list[float] = []
    layer_sl_dists: list[float] = []
    for i in range(n_layers):
        raw_px = signal.zone_start + step_px * i
        buffered_px = raw_px + buf if is_buy else raw_px - buf
        if min_bound < max_bound:
            buffered_px = max(min_bound, min(max_bound, buffered_px))
        px = _round_price(buffered_px)
        layer_prices.append(px)
        layer_sl_dists.append(abs(px - signal.sl))

    # Risk per 1.0 unit of weight vector [1, 2, 3, 4, 5]
    unit_risk_per_lot = sum(
        w * (dist + sl_spread_pad) * value_per_usd
        for w, dist in zip(weights, layer_sl_dists)
    )
    if unit_risk_per_lot <= 0.0:
        return PyramidPlanResult(approved=False, reason="Invalid pyramid SL distance (risk <= 0).")

    # 4. Lot scaling to MAX_RISK_PER_SIGNAL_PCT with HARD_MAX_RISK_PER_SIGNAL_PCT guard
    target_risk_money = equity * (settings.max_risk_per_signal_pct / 100.0)
    hard_cap_money = equity * (settings.hard_max_risk_per_signal_pct / 100.0)
    warning = ""

    raw_base_unit = target_risk_money / unit_risk_per_lot
    base_unit = _floor_to_step(raw_base_unit, vol_step)

    if base_unit < vol_min:
        min_unit_risk = vol_min * unit_risk_per_lot
        min_unit_risk_pct = (min_unit_risk / equity) * 100.0
        if min_unit_risk <= hard_cap_money:
            base_unit = vol_min
            warning = (
                f"Min-lot floor used (u={vol_min:.2f}): risk {min_unit_risk_pct:.2f}% "
                f"exceeds target {settings.max_risk_per_signal_pct:.2f}% "
                f"but stays under hard cap {settings.hard_max_risk_per_signal_pct:.2f}%."
            )
        else:
            return PyramidPlanResult(
                approved=False,
                estimated_risk_pct=round(min_unit_risk_pct, 2),
                estimated_risk_money=round(min_unit_risk, 2),
                value_per_usd_per_lot=value_per_usd,
                reason=(
                    f"Account equity too small for 1-2-3-4-5 pyramid; use Standard Cent. "
                    f"Minimum unit ({vol_min:.2f}) risks {min_unit_risk_pct:.2f}% "
                    f"> hard cap {settings.hard_max_risk_per_signal_pct:.2f}%."
                ),
            )

    layers: list[PyramidLayer] = []
    total_lots = 0.0
    total_risk_money = 0.0
    for idx, (w, px, dist) in enumerate(zip(weights, layer_prices, layer_sl_dists), start=1):
        lot = round(min(vol_max, _floor_to_step(base_unit * w, vol_step)), 2)
        if lot < vol_min:
            lot = vol_min
        risk_m = lot * (dist + sl_spread_pad) * value_per_usd
        total_lots += lot
        total_risk_money += risk_m
        layers.append(
            PyramidLayer(
                label=f"L{idx}",
                weight=w,
                price=px,
                lot=lot,
                sl_distance_usd=round(dist, 2),
                risk_money=round(risk_m, 2),
            )
        )

    # 5. Optional math-derived Cicil (-10 pips before zone edge; never parsed from analyst text)
    use_cicil = settings.cicil_enabled if cicil_enabled_override is None else cicil_enabled_override
    cicil_price = 0.0
    cicil_lot = 0.0
    if use_cicil:
        cand_cicil = _round_price(signal.zone_start + 1.00 if is_buy else signal.zone_start - 1.00)
        tp1_room = (signal.tp1 - cand_cicil) if is_buy else (cand_cicil - signal.tp1)
        if tp1_room >= 1.00:
            c_lot = max(vol_min, round(_floor_to_step(settings.cicil_lot, vol_step), 2))
            c_sl_dist = abs(cand_cicil - signal.sl)
            c_risk_m = c_lot * (c_sl_dist + sl_spread_pad) * value_per_usd
            if total_risk_money + c_risk_m <= hard_cap_money:
                cicil_price = cand_cicil
                cicil_lot = c_lot
                total_lots += c_lot
                total_risk_money += c_risk_m
                layers.append(
                    PyramidLayer(
                        label="C",
                        weight=0,
                        price=cicil_price,
                        lot=cicil_lot,
                        sl_distance_usd=round(c_sl_dist, 2),
                        risk_money=round(c_risk_m, 2),
                    )
                )
            else:
                warning = (warning + " Cicil skipped (exceeds hard risk cap).").strip()
        else:
            warning = (warning + " Cicil skipped (< $1.00 room to TP1).").strip()

    # 6. Global open risk cap check (open positions + pending orders + this signal)
    existing_risk = (
        _estimate_existing_open_risk_money(ea_state, value_per_usd, sl_spread_pad)
        if ea_state is not None
        else 0.0
    )
    projected_total_pct = ((existing_risk + total_risk_money) / equity) * 100.0
    if projected_total_pct > settings.max_total_open_risk_pct:
        return PyramidPlanResult(
            approved=False,
            estimated_risk_pct=round((total_risk_money / equity) * 100.0, 2),
            estimated_risk_money=round(total_risk_money, 2),
            value_per_usd_per_lot=value_per_usd,
            reason=(
                f"Global open risk cap: existing {(existing_risk / equity) * 100.0:.2f}% + "
                f"new {(total_risk_money / equity) * 100.0:.2f}% = {projected_total_pct:.2f}% "
                f"> MAX_TOTAL_OPEN_RISK_PCT ({settings.max_total_open_risk_pct:.2f}%)."
            ),
        )

    risk_pct = round((total_risk_money / equity) * 100.0, 2)
    ttl_sec = int(settings.signal_ttl_hours * 3600)
    sig_short = "".join(ch for ch in signal.signal_id if ch.isalnum())[-8:].upper()
    comment_prefix = f"BN_{signal.group_code}_{sig_short}"[:15]

    payload = VipEaSignalPayload(
        signal_id=signal.signal_id,
        group_code=signal.group_code,
        direction=signal.direction,
        generated_at_unix=now_ts,
        expires_at_unix=now_ts + ttl_sec,
        invalidate_on=signal.invalidate_on,
        zone_start=signal.zone_start,
        zone_end=signal.zone_end,
        sl_price=signal.sl,
        tp1_price=signal.tp1,
        tp2_price=signal.tp2,
        tp3_price=signal.tp3,
        estimated_risk_pct=risk_pct,
        layer1_price=layers[0].price,
        layer1_lot=layers[0].lot,
        layer2_price=layers[1].price,
        layer2_lot=layers[1].lot,
        layer3_price=layers[2].price,
        layer3_lot=layers[2].lot,
        layer4_price=layers[3].price,
        layer4_lot=layers[3].lot,
        layer5_price=layers[4].price,
        layer5_lot=layers[4].lot,
        cicil_price=cicil_price,
        cicil_lot=cicil_lot,
        blackout_until_unix=blackout_until_unix,
        comment_prefix=comment_prefix,
    )

    return PyramidPlanResult(
        approved=True,
        reason="OK",
        warning=warning,
        estimated_risk_pct=risk_pct,
        estimated_risk_money=round(total_risk_money, 2),
        total_lots=round(total_lots, 2),
        value_per_usd_per_lot=value_per_usd,
        layers=layers,
        payload=payload,
    )
