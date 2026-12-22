"""Pydantic data contracts shared across parser, pyramid planner, bridge, journal, and bot."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ExecutionMode = Literal["auto", "confirm", "pause"]
Direction = Literal["BUY", "SELL"]
GroupCode = Literal["G1", "G2", "G3", "MANUAL"]
InvalidateMode = Literal["TP1", "TP3"]
AdminAction = Literal["CANCEL_SIGNAL", "CLOSE_GROUP", "MOVE_BE"]
RemoteAction = Literal[
    "PAUSE",
    "RESUME",
    "CLOSE_ALL",
    "CANCEL_PENDING",
    "MOVE_BE_NOW",
    "UNLOCK_HALT",
    "CANCEL_SIGNAL",
    "CLOSE_GROUP",
]


class ParsedVipSignal(BaseModel):
    """Structured XAUUSD signal extracted and validated from a VIP Telegram post."""

    signal_id: str
    group_code: GroupCode
    group_name: str
    tg_msg_id: int = 0
    direction: Direction
    zone_start: float
    zone_end: float
    sl: float
    tp1: float
    tp2: float = 0.0
    tp3: float = 0.0
    invalidate_on: InvalidateMode = "TP3"
    filtered_typos: list[str] = Field(default_factory=list)
    raw_preview: str = ""
    detected_at_unix: int = 0

    @property
    def zone_low(self) -> float:
        return min(self.zone_start, self.zone_end)

    @property
    def zone_high(self) -> float:
        return max(self.zone_start, self.zone_end)

    @property
    def zone_mid(self) -> float:
        return (self.zone_start + self.zone_end) / 2.0


class VipAdminCommand(BaseModel):
    """Actionable update parsed from a VIP analyst follow-up message."""

    group_code: GroupCode
    action: AdminAction
    reply_to_msg_id: int | None = None
    raw_text: str = ""


class PyramidLayer(BaseModel):
    """Single order layer inside a strict VIP 1-2-3-4-5 pyramid."""

    label: str  # L1..L5 or C (cicil)
    weight: int
    price: float
    lot: float
    sl_distance_usd: float
    risk_money: float


class VipEaSignalPayload(BaseModel):
    """Flat JSON payload written to signals/sig_*.json for MQL5 JsonLite.mqh."""

    signal_id: str
    group_code: GroupCode
    direction: Direction
    generated_at_unix: int
    expires_at_unix: int
    invalidate_on: InvalidateMode = "TP3"
    zone_start: float
    zone_end: float
    sl_price: float
    tp1_price: float
    tp2_price: float = 0.0
    tp3_price: float = 0.0
    estimated_risk_pct: float = 0.0
    layer1_price: float = 0.0
    layer1_lot: float = 0.0
    layer2_price: float = 0.0
    layer2_lot: float = 0.0
    layer3_price: float = 0.0
    layer3_lot: float = 0.0
    layer4_price: float = 0.0
    layer4_lot: float = 0.0
    layer5_price: float = 0.0
    layer5_lot: float = 0.0
    cicil_price: float = 0.0
    cicil_lot: float = 0.0
    blackout_until_unix: int = 0
    comment_prefix: str = ""


class PyramidPlanResult(BaseModel):
    """Outcome of pyramid sizing and risk/overlap validation."""

    approved: bool
    reason: str = ""
    warning: str = ""
    estimated_risk_pct: float = 0.0
    estimated_risk_money: float = 0.0
    total_lots: float = 0.0
    value_per_usd_per_lot: float = 100.0
    layers: list[PyramidLayer] = Field(default_factory=list)
    payload: VipEaSignalPayload | None = None


class EaCommandPayload(BaseModel):
    """Flat JSON command written to ea_command.json for MQL5 EA."""

    command_id: str
    action: RemoteAction
    issued_at_unix: int
    target_tag: str = ""
    ticket: int = 0


class EaPosition(BaseModel):
    """Open MT5 position reported by EA_BrandNew_VIP.mq5."""

    ticket: int
    symbol: str = ""
    type: Direction
    volume: float
    open_price: float
    sl: float
    tp: float
    profit: float
    comment: str = ""
    opened_at_unix: int = 0


class EaPendingOrder(BaseModel):
    """Open pending limit order reported by EA_BrandNew_VIP.mq5."""

    ticket: int
    symbol: str = ""
    type: str
    volume: float
    price: float
    sl: float
    tp: float
    comment: str = ""
    expires_at_unix: int = 0


class EaClosedDeal(BaseModel):
    """Closed exit deal reported by EA_BrandNew_VIP.mq5."""

    ticket: int
    deal_ticket: int = 0
    symbol: str = ""
    type: str = ""
    volume: float = 0.0
    close_price: float = 0.0
    profit: float = 0.0
    swap: float = 0.0
    commission: float = 0.0
    fee: float = 0.0
    closed_at_unix: int = 0
    comment: str = ""

    @property
    def net_pnl(self) -> float:
        return self.profit + self.swap + self.commission + self.fee


class EaState(BaseModel):
    """Live snapshot read from ea_state.json written by EA_BrandNew_VIP.mq5."""

    updated_at_unix: int = 0
    symbol: str = "XAUUSDc"
    currency: str = "USC"
    balance: float = 0.0
    equity: float = 0.0
    daily_start_equity: float = 0.0
    daily_peak_balance: float = 0.0
    daily_halt: bool = False
    paused: bool = False
    bid: float = 0.0
    ask: float = 0.0
    spread_usd: float = 0.0
    tick_value: float = 0.0
    tick_size: float = 0.0
    vol_min: float = 0.01
    vol_step: float = 0.01
    vol_max: float = 100.0
    open_positions: list[EaPosition] = Field(default_factory=list)
    pending_orders: list[EaPendingOrder] = Field(default_factory=list)
    closed_deals: list[EaClosedDeal] = Field(default_factory=list)


class CalendarEvent(BaseModel):
    """High/Medium-impact macroeconomic calendar release."""

    title: str
    country: str
    impact: str
    event_time_utc: datetime
    forecast: str = ""
    previous: str = ""


class SessionStatus(BaseModel):
    """Current XAUUSD market/rollover session status."""

    session_name: str
    market_open: bool
    blocked: bool
    reason: str


class GroupScorecard(BaseModel):
    """Aggregated trade performance for one VIP group or combined total."""

    group_code: str
    signals_received: int = 0
    signals_queued: int = 0
    signals_rejected: int = 0
    trades_closed: int = 0
    wins: int = 0
    losses: int = 0
    win_rate_pct: float = 0.0
    profit_factor: float = 0.0
    net_pnl: float = 0.0
