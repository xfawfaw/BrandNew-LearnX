"""SQLite signal & trade journal with per-group VIP scorecard tracking."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .schemas import EaState, GroupScorecard, ParsedVipSignal


def _parse_comment_tags(comment: str) -> tuple[str, str, str]:
    """Parse 'BN_<GROUP>_<SIG8>_L<N|C>' into (group_code, sig8, layer_label)."""
    parts = comment.strip().split("_")
    if len(parts) >= 4 and parts[0] == "BN":
        return parts[1], parts[2], parts[3]
    if len(parts) >= 3 and parts[0] == "BN":
        return parts[1], parts[2], ""
    return "UNKNOWN", "", ""


class VipJournal:
    """Persists VIP signals, pyramid tickets, and per-group net PnL scorecards."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vip_signals (
                    signal_id TEXT PRIMARY KEY,
                    sig8 TEXT NOT NULL DEFAULT '',
                    group_code TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    tg_msg_id INTEGER NOT NULL DEFAULT 0,
                    direction TEXT NOT NULL,
                    zone_start REAL NOT NULL,
                    zone_end REAL NOT NULL,
                    sl REAL NOT NULL,
                    tp1 REAL NOT NULL,
                    tp2 REAL NOT NULL DEFAULT 0.0,
                    tp3 REAL NOT NULL DEFAULT 0.0,
                    invalidate_on TEXT NOT NULL DEFAULT 'TP3',
                    status TEXT NOT NULL,
                    estimated_risk_pct REAL NOT NULL DEFAULT 0.0,
                    filtered_typos TEXT NOT NULL DEFAULT '[]',
                    reason TEXT NOT NULL DEFAULT '',
                    comment_prefix TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS vip_trades (
                    ticket INTEGER PRIMARY KEY,
                    signal_id TEXT NOT NULL DEFAULT '',
                    group_code TEXT NOT NULL DEFAULT 'UNKNOWN',
                    layer_label TEXT NOT NULL DEFAULT '',
                    symbol TEXT NOT NULL DEFAULT '',
                    side TEXT NOT NULL DEFAULT '',
                    volume REAL NOT NULL DEFAULT 0.0,
                    open_price REAL NOT NULL DEFAULT 0.0,
                    close_price REAL NOT NULL DEFAULT 0.0,
                    sl REAL NOT NULL DEFAULT 0.0,
                    tp REAL NOT NULL DEFAULT 0.0,
                    opened_at INTEGER NOT NULL DEFAULT 0,
                    closed_at INTEGER,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    comment TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_vip_signals_group ON vip_signals(group_code, created_at);
                CREATE INDEX IF NOT EXISTS idx_vip_signals_msg ON vip_signals(group_code, tg_msg_id);
                CREATE INDEX IF NOT EXISTS idx_vip_trades_group ON vip_trades(group_code, closed_at);
                """
            )

    def record_signal(
        self,
        signal: ParsedVipSignal,
        status: str,
        estimated_risk_pct: float = 0.0,
        reason: str = "",
        comment_prefix: str = "",
        expires_at: int = 0,
    ) -> None:
        sig8 = "".join(ch for ch in signal.signal_id if ch.isalnum())[-8:].upper()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO vip_signals (
                    signal_id, sig8, group_code, group_name, tg_msg_id,
                    direction, zone_start, zone_end, sl, tp1, tp2, tp3,
                    invalidate_on, status, estimated_risk_pct, filtered_typos,
                    reason, comment_prefix, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal.signal_id,
                    sig8,
                    signal.group_code,
                    signal.group_name,
                    signal.tg_msg_id,
                    signal.direction,
                    signal.zone_start,
                    signal.zone_end,
                    signal.sl,
                    signal.tp1,
                    signal.tp2,
                    signal.tp3,
                    signal.invalidate_on,
                    status,
                    estimated_risk_pct,
                    json.dumps(signal.filtered_typos),
                    reason,
                    comment_prefix,
                    signal.detected_at_unix or int(time.time()),
                    expires_at,
                ),
            )

    def update_signal_status(self, signal_id: str, status: str, reason: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE vip_signals SET status = ?, reason = COALESCE(NULLIF(?, ''), reason) WHERE signal_id = ?",
                (status, reason, signal_id),
            )

    def get_active_signals(self, now_unix: int | None = None) -> list[ParsedVipSignal]:
        """Return signals currently QUEUED or PENDING and not yet expired."""
        now_ts = int(now_unix if now_unix is not None else time.time())
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM vip_signals
                WHERE status IN ('QUEUED', 'PENDING_CONFIRM')
                  AND (expires_at = 0 OR expires_at > ?)
                ORDER BY created_at DESC
                """,
                (now_ts,),
            ).fetchall()

        results: list[ParsedVipSignal] = []
        for row in rows:
            results.append(
                ParsedVipSignal(
                    signal_id=row["signal_id"],
                    group_code=row["group_code"],
                    group_name=row["group_name"],
                    tg_msg_id=row["tg_msg_id"],
                    direction=row["direction"],
                    zone_start=row["zone_start"],
                    zone_end=row["zone_end"],
                    sl=row["sl"],
                    tp1=row["tp1"],
                    tp2=row["tp2"],
                    tp3=row["tp3"],
                    invalidate_on=row["invalidate_on"],
                    filtered_typos=json.loads(row["filtered_typos"] or "[]"),
                    detected_at_unix=row["created_at"],
                )
            )
        return results

    def find_signal_by_tg_msg(self, group_code: str, tg_msg_id: int) -> tuple[str, str] | None:
        """Return (signal_id, comment_prefix) matching a Telegram message ID."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT signal_id, comment_prefix FROM vip_signals
                WHERE group_code = ? AND tg_msg_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (group_code, tg_msg_id),
            ).fetchone()
        if row is None:
            return None
        return str(row["signal_id"]), str(row["comment_prefix"])

    def _lookup_signal_id_by_sig8(self, conn: sqlite3.Connection, group_code: str, sig8: str) -> str:
        if not sig8:
            return ""
        row = conn.execute(
            "SELECT signal_id FROM vip_signals WHERE group_code = ? AND sig8 = ? ORDER BY created_at DESC LIMIT 1",
            (group_code, sig8),
        ).fetchone()
        return str(row["signal_id"]) if row is not None else ""

    def reconcile_ea_state(self, ea_state: EaState) -> int:
        """Upsert open positions and closed exit deals from ea_state.json."""
        updated = 0
        with self._connect() as conn:
            for pos in ea_state.open_positions:
                group_code, sig8, layer = _parse_comment_tags(pos.comment)
                sig_id = self._lookup_signal_id_by_sig8(conn, group_code, sig8)
                conn.execute(
                    """
                    INSERT INTO vip_trades (
                        ticket, signal_id, group_code, layer_label, symbol, side,
                        volume, open_price, sl, tp, opened_at, status, comment
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                    ON CONFLICT(ticket) DO UPDATE SET
                        sl = excluded.sl,
                        tp = excluded.tp,
                        volume = excluded.volume,
                        status = CASE WHEN vip_trades.status = 'CLOSED' THEN 'CLOSED' ELSE 'OPEN' END
                    """,
                    (
                        pos.ticket,
                        sig_id,
                        group_code,
                        layer,
                        pos.symbol or ea_state.symbol,
                        pos.type,
                        pos.volume,
                        pos.open_price,
                        pos.sl,
                        pos.tp,
                        pos.opened_at_unix or ea_state.updated_at_unix,
                        pos.comment,
                    ),
                )
                updated += 1

            for deal in ea_state.closed_deals:
                group_code, sig8, layer = _parse_comment_tags(deal.comment)
                sig_id = self._lookup_signal_id_by_sig8(conn, group_code, sig8)
                conn.execute(
                    """
                    INSERT INTO vip_trades (
                        ticket, signal_id, group_code, layer_label, symbol, side,
                        volume, close_price, closed_at, realized_pnl, status, comment
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?)
                    ON CONFLICT(ticket) DO UPDATE SET
                        close_price = excluded.close_price,
                        closed_at = excluded.closed_at,
                        realized_pnl = excluded.realized_pnl,
                        status = 'CLOSED',
                        group_code = CASE WHEN vip_trades.group_code = 'UNKNOWN' THEN excluded.group_code ELSE vip_trades.group_code END,
                        layer_label = CASE WHEN vip_trades.layer_label = '' THEN excluded.layer_label ELSE vip_trades.layer_label END,
                        signal_id = CASE WHEN vip_trades.signal_id = '' THEN excluded.signal_id ELSE vip_trades.signal_id END
                    """,
                    (
                        deal.ticket,
                        sig_id,
                        group_code,
                        layer,
                        deal.symbol or ea_state.symbol,
                        deal.type,
                        deal.volume,
                        deal.close_price,
                        deal.closed_at_unix,
                        round(deal.net_pnl, 4),
                        deal.comment,
                    ),
                )
                updated += 1
        return updated

    def get_group_scorecards(self, days: int = 30, now_unix: int | None = None) -> list[GroupScorecard]:
        """Compute per-group (G1, G2, G3, MANUAL) and combined ALL scorecards."""
        now_ts = int(now_unix if now_unix is not None else time.time())
        cutoff = now_ts - days * 86400
        groups = ["G1", "G2", "G3", "MANUAL"]

        sig_counts: dict[str, dict[str, int]] = {g: {"rx": 0, "q": 0, "rej": 0} for g in groups}
        trade_stats: dict[str, dict[str, float]] = {
            g: {"closed": 0.0, "wins": 0.0, "losses": 0.0, "gross_win": 0.0, "gross_loss": 0.0, "net": 0.0}
            for g in groups
        }

        with self._connect() as conn:
            for row in conn.execute(
                "SELECT group_code, status, COUNT(*) AS cnt FROM vip_signals WHERE created_at >= ? GROUP BY group_code, status",
                (cutoff,),
            ).fetchall():
                g = str(row["group_code"])
                if g not in sig_counts:
                    continue
                cnt = int(row["cnt"])
                sig_counts[g]["rx"] += cnt
                if row["status"] in ("QUEUED", "EXECUTED"):
                    sig_counts[g]["q"] += cnt
                elif row["status"] == "REJECTED":
                    sig_counts[g]["rej"] += cnt

            for row in conn.execute(
                "SELECT group_code, realized_pnl FROM vip_trades WHERE status = 'CLOSED' AND closed_at >= ?",
                (cutoff,),
            ).fetchall():
                g = str(row["group_code"])
                if g not in trade_stats:
                    continue
                pnl = float(row["realized_pnl"])
                trade_stats[g]["closed"] += 1.0
                trade_stats[g]["net"] += pnl
                if pnl > 0.0:
                    trade_stats[g]["wins"] += 1.0
                    trade_stats[g]["gross_win"] += pnl
                elif pnl < 0.0:
                    trade_stats[g]["losses"] += 1.0
                    trade_stats[g]["gross_loss"] += abs(pnl)

        cards: list[GroupScorecard] = []
        total_rx = total_q = total_rej = total_closed = total_w = total_l = 0
        total_gw = total_gl = total_net = 0.0

        for g in groups:
            sc = sig_counts[g]
            ts = trade_stats[g]
            closed = int(ts["closed"])
            wins = int(ts["wins"])
            losses = int(ts["losses"])
            wr = round((wins / closed) * 100.0, 1) if closed > 0 else 0.0
            pf = round(ts["gross_win"] / ts["gross_loss"], 2) if ts["gross_loss"] > 0.0 else (9.99 if ts["gross_win"] > 0 else 0.0)
            cards.append(
                GroupScorecard(
                    group_code=g,
                    signals_received=sc["rx"],
                    signals_queued=sc["q"],
                    signals_rejected=sc["rej"],
                    trades_closed=closed,
                    wins=wins,
                    losses=losses,
                    win_rate_pct=wr,
                    profit_factor=pf,
                    net_pnl=round(ts["net"], 2),
                )
            )
            total_rx += sc["rx"]
            total_q += sc["q"]
            total_rej += sc["rej"]
            total_closed += closed
            total_w += wins
            total_l += losses
            total_gw += ts["gross_win"]
            total_gl += ts["gross_loss"]
            total_net += ts["net"]

        all_wr = round((total_w / total_closed) * 100.0, 1) if total_closed > 0 else 0.0
        all_pf = round(total_gw / total_gl, 2) if total_gl > 0.0 else (9.99 if total_gw > 0 else 0.0)
        cards.append(
            GroupScorecard(
                group_code="ALL",
                signals_received=total_rx,
                signals_queued=total_q,
                signals_rejected=total_rej,
                trades_closed=total_closed,
                wins=total_w,
                losses=total_l,
                win_rate_pct=all_wr,
                profit_factor=all_pf,
                net_pnl=round(total_net, 2),
            )
        )
        return cards
