"""Math-first multi-group VIP XAUUSD signal & admin-command parser.

Designed for emoji-heavy Telegram VIP posts (Bitorex G1/G2/G3) where custom
animated emojis replace BUY/SELL/XAUUSD in plain text. Direction is inferred
strictly from SL/Zone/TP geometry, URLs and promo lines are stripped first,
and outlier typos (e.g. '3648-4647-3646') are filtered against the SL/TP median.
"""

from __future__ import annotations

import re
import statistics
import time
import uuid

from .schemas import AdminAction, Direction, GroupCode, InvalidateMode, ParsedVipSignal, VipAdminCommand

_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]*\)")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_SL_LINE_RE = re.compile(r"\bSL\b[^\d\n]{0,20}(\d{3,5}(?:\.\d{1,3})?)", re.IGNORECASE)
_TP_LINE_RE = re.compile(r"\bTP\s*([123])?\b[^\d\n]{0,20}(\d{3,5}(?:\.\d{1,3})?)", re.IGNORECASE)
_PRICE_NUM_RE = re.compile(r"(?<!\d)(\d{4}(?:\.\d{1,3})?)(?!\d)")
_STANDALONE_BUY_RE = re.compile(r"\bBUY\b", re.IGNORECASE)
_STANDALONE_SELL_RE = re.compile(r"\bSELL\b", re.IGNORECASE)

_REPORT_OR_RULE_MARKERS = (
    "daily report",
    "hasil rangkuman profit",
    "total profit",
    "win rate",
    "trading rules",
    "aturan layering",
    "ketentuan zona",
    "ketentuan sinyal tidak valid",
    "vip signals performance",
    "rincian performa",
    "sop take profit",
)

_NON_GOLD_PAIRS = (
    "GBPJPY",
    "EURUSD",
    "GBPUSD",
    "USDJPY",
    "USDCAD",
    "AUDUSD",
    "NZDUSD",
    "USDCHF",
    "EURJPY",
    "EURGBP",
    "AUDJPY",
    "CADJPY",
    "CHFJPY",
    "EURAUD",
    "EURCAD",
    "EURNZD",
    "GBPAUD",
    "GBPCAD",
    "GBPNZD",
    "BTCUSD",
    "ETHUSD",
    "US30",
    "NAS100",
    "USOIL",
    "UKOIL",
    "XAGUSD",
)

_SKIP_ZONE_LINE_MARKERS = (
    "cicil",
    "pips",
    "join vip",
    "daftar akun",
    "klik disini",
    "klik untuk",
    "hubungi",
    "chat admin",
    "signal",
)

_CANCEL_CMD_MARKERS = (
    "invalid",
    "cancel",
    "batal",
    "void",
    "hapus pending",
    "delete pending",
    "zona selesai",
    "no re-entry",
)
_CLOSE_CMD_MARKERS = ("close all", "cut loss", "tutup semua", "close now")
_BE_CMD_MARKERS = ("geser be", "bep now", "move be", "set be", "sl+", "geser sl")


def _strip_links(text: str) -> str:
    cleaned = _MARKDOWN_LINK_RE.sub(" ", text)
    cleaned = _URL_RE.sub(" ", cleaned)
    return cleaned


def _contains_non_gold_pair(text_upper: str) -> bool:
    for pair in _NON_GOLD_PAIRS:
        if re.search(rf"\b{pair}\b", text_upper):
            return True
    return False


def _extract_zone_candidates(lines: list[str], sl_line_idx: set[int], tp_line_idx: set[int]) -> list[float]:
    """Extract candidate entry-zone numbers, preferring lines labeled Entry/Zone/Zona."""
    labeled: list[float] = []
    unlabeled: list[float] = []

    for idx, line in enumerate(lines):
        if idx in sl_line_idx or idx in tp_line_idx:
            continue
        low = line.lower()
        if any(marker in low for marker in _SKIP_ZONE_LINE_MARKERS):
            # Allow explicit "Entry Zone: ..." lines even if they contain "zone"
            if not ("entry" in low and ("zone" in low or "zona" in low)):
                continue
        nums = [float(m.group(1)) for m in _PRICE_NUM_RE.finditer(line)]
        if len(nums) >= 2:
            if "entry" in low or "zone" in low or "zona" in low:
                labeled.extend(nums)
            else:
                unlabeled.extend(nums)

    return labeled if labeled else unlabeled


def _default_invalidate_mode(group_code: GroupCode) -> InvalidateMode:
    if group_code == "G3":
        return "TP1"
    return "TP3"


def parse_vip_message(
    text: str,
    group_code: GroupCode,
    group_name: str = "",
    message_id: int = 0,
    live_price: float | None = None,
    max_price_deviation_usd: float = 60.0,
) -> ParsedVipSignal | None:
    """Parse a raw VIP Telegram message into a validated XAUUSD signal, or None."""
    if not text or not text.strip():
        return None

    cleaned = _strip_links(text)
    lowered = cleaned.lower()

    if any(marker in lowered for marker in _REPORT_OR_RULE_MARKERS):
        return None

    if _contains_non_gold_pair(cleaned.upper()):
        return None

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    sl_val: float | None = None
    sl_lines: set[int] = set()
    tp_numbered: dict[int, float] = {}
    tp_unnumbered: list[float] = []
    tp_lines: set[int] = set()

    for idx, line in enumerate(lines):
        # Skip cicil / pips lines for SL/TP extraction
        line_low = line.lower()
        if "cicil" in line_low or "pips" in line_low:
            continue

        sl_match = _SL_LINE_RE.search(line)
        if sl_match and sl_val is None:
            sl_val = float(sl_match.group(1))
            sl_lines.add(idx)
            continue

        tp_match = _TP_LINE_RE.search(line)
        if tp_match:
            tp_idx_str, tp_num_str = tp_match.group(1), tp_match.group(2)
            tp_num = float(tp_num_str)
            if tp_idx_str:
                tp_numbered[int(tp_idx_str)] = tp_num
            else:
                tp_unnumbered.append(tp_num)
            tp_lines.add(idx)

    if sl_val is None:
        return None

    raw_tps = [tp_numbered[k] for k in sorted(tp_numbered)] + tp_unnumbered
    if not raw_tps:
        return None

    # Validate anchor cluster from SL + TPs
    anchor = statistics.median([sl_val] + raw_tps)
    if not (1500.0 <= anchor <= 10000.0):
        return None

    filtered_typos: list[str] = []
    valid_tps: list[float] = []
    for tp in raw_tps:
        if abs(tp - anchor) <= 25.0:
            valid_tps.append(tp)
        else:
            filtered_typos.append(f"{tp:g}")
    if not valid_tps:
        return None

    raw_zone = _extract_zone_candidates(lines, sl_lines, tp_lines)
    if len(raw_zone) < 2:
        return None

    kept_zone: list[float] = []
    for val in raw_zone:
        if abs(val - anchor) <= 15.0:
            kept_zone.append(val)
        else:
            filtered_typos.append(f"{val:g}")

    if len(kept_zone) < 2:
        return None

    zone_lo = min(kept_zone)
    zone_hi = max(kept_zone)
    zone_mid = (zone_lo + zone_hi) / 2.0

    if not (1500.0 <= zone_mid <= 10000.0):
        return None

    if live_price is not None and live_price > 0.0:
        if abs(zone_mid - live_price) > max_price_deviation_usd:
            return None

    # Infer direction strictly from price geometry
    sorted_tps_asc = sorted(valid_tps)
    sorted_tps_desc = sorted(valid_tps, reverse=True)

    direction: Direction | None = None
    if sl_val < zone_lo and sorted_tps_asc[0] > zone_hi:
        direction = "BUY"
        zone_start, zone_end = zone_hi, zone_lo
        tps = sorted_tps_asc
    elif sl_val > zone_hi and sorted_tps_desc[0] < zone_lo:
        direction = "SELL"
        zone_start, zone_end = zone_lo, zone_hi
        tps = sorted_tps_desc
    else:
        return None

    # Reject if plain text explicitly states a contradicting direction word
    has_buy_word = bool(_STANDALONE_BUY_RE.search(cleaned))
    has_sell_word = bool(_STANDALONE_SELL_RE.search(cleaned))
    if has_buy_word and not has_sell_word and direction != "BUY":
        return None
    if has_sell_word and not has_buy_word and direction != "SELL":
        return None

    tp1 = tps[0]
    tp2 = tps[1] if len(tps) >= 2 else 0.0
    tp3 = tps[2] if len(tps) >= 3 else (tps[-1] if len(tps) >= 2 else 0.0)

    # Geometry sanity bounds (USD distance on XAUUSD)
    zone_width = abs(zone_start - zone_end)
    sl_dist_start = abs(zone_start - sl_val)
    sl_dist_end = abs(zone_end - sl_val)
    tp1_dist = abs(tp1 - zone_start)

    if not (0.50 <= zone_width <= 6.00):
        return None
    if not (1.50 <= sl_dist_start <= 12.00):
        return None
    if not (0.50 <= sl_dist_end <= 10.00):
        return None
    if not (0.80 <= tp1_dist <= 15.00):
        return None

    sig_id = f"{group_code}_{message_id or uuid.uuid4().hex[:6]}_{uuid.uuid4().hex[:4]}"
    preview_lines = [ln for ln in lines[:4]]
    raw_preview = " | ".join(preview_lines)[:180]

    return ParsedVipSignal(
        signal_id=sig_id,
        group_code=group_code,
        group_name=group_name or group_code,
        tg_msg_id=message_id,
        direction=direction,
        zone_start=round(zone_start, 3),
        zone_end=round(zone_end, 3),
        sl=round(sl_val, 3),
        tp1=round(tp1, 3),
        tp2=round(tp2, 3),
        tp3=round(tp3, 3),
        invalidate_on=_default_invalidate_mode(group_code),
        filtered_typos=filtered_typos,
        raw_preview=raw_preview,
        detected_at_unix=int(time.time()),
    )


def parse_admin_command(
    text: str,
    group_code: GroupCode,
    reply_to_msg_id: int | None = None,
) -> VipAdminCommand | None:
    """Detect cancel / invalid / close / BE follow-up commands from VIP analysts."""
    if not text or not text.strip():
        return None

    cleaned = _strip_links(text).strip()
    low = cleaned.lower()

    # Ignore rules / reports that happen to mention words like "invalid" or "bep"
    if any(marker in low for marker in _REPORT_OR_RULE_MARKERS):
        return None
    # Ignore full signal posts
    if _SL_LINE_RE.search(cleaned) and _TP_LINE_RE.search(cleaned):
        return None
    # Only treat short analyst follow-ups (<= 180 chars) as live admin commands
    if len(cleaned) > 180:
        return None

    action: AdminAction | None = None
    if any(m in low for m in _CLOSE_CMD_MARKERS):
        action = "CLOSE_GROUP"
    elif any(m in low for m in _CANCEL_CMD_MARKERS):
        action = "CANCEL_SIGNAL"
    elif any(m in low for m in _BE_CMD_MARKERS):
        action = "MOVE_BE"

    if action is None:
        return None

    return VipAdminCommand(
        group_code=group_code,
        action=action,
        reply_to_msg_id=reply_to_msg_id,
        raw_text=cleaned[:160],
    )
