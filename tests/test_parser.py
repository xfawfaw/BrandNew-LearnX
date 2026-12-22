"""Tests for math-first VIP XAUUSD parser using every real G1/G2/G3 sample."""

from __future__ import annotations

from src.brandnew_vip.parser import parse_admin_command, parse_vip_message

G1_BUY = """⚡️⚡️⚡️⚡️🔤🔤🔤🔤🔤
🔤🔤🔤🔤🔤🔤🔤🔤🔤🔤🔤
🟡🟡🟡🟡🟡🟡🟡🟡🟡 🚀🚀🚀
🔤🔤🔤 3604 - 3603 - 3602
SL ➡️3600
TP ➡️3606
TP ➡️3610
TP ➡️3614
Mendekati -10 pips boleh cicil ✔️
Akun cent boleh cicil duluan di @ 3608/06 ✔️
🔔🔔🔔🔔✅✅✅
🟡 Daftar akun disini 😬 [Klik disini](https://one.exness-track.com/boarding/sign-up/a/8x8fqy634c)
🟡Join VIP 30sinyal/hr 😬[Klik disini](https://t.me/DonvitoFxadmin?text=SAYA%20MAU%20JOIN)
"""

G1_SELL = """⚡️⚡️⚡️⚡️🔤🔤🔤🔤🔤
🔤🔤🔤🔤🔤🔤🔤🔤🔤🔤🔤
🟡🟡🟡🟡🟡🟡🟡🟡🟡 👇👇👇
🔤🔤🔤 3631 - 3632 - 3633
SL ➡️3635
TP ➡️3629
TP ➡️3625
TP ➡️3621
Mendekati -10 pips boleh cicil ✔️
Akun cent boleh cicil duluan di @ 3627/29 ✔️
"""

G1_REPORT = """🚨 🔤🔤🔤🔤🔤 🔤🔤🔤🔤🔤🔤🚨
🔘BITOREX VIP SCALPING DAILY REPORT🔘
🗓 Senin, 9 November 2026
• BUY GOLD +30 PIPS ✅ 👑
💰 TOTAL NET PROFIT: +1.170 PIPS
"""

G2_RULES = """📜 TRADING RULES SCALPINGAN XAUUSD 📜
1️⃣ ATURAN LAYERING
Contoh: zona 4000 - 4002
2️⃣ SOP TAKE PROFIT
4️⃣ KETENTUAN SINYAL TIDAK VALID ⛔️
"""

G2_SELL = """🔴 XAUUSD | SELL SIGNAL

Entry Zone: 3654.00 - 3656.00

TP1: 3652.00
TP2: 3650.00
TP3: 3644.00

SL: 3658.99

-10 pips sebelum Zona akun cent boleh cicil dulu
"""

G2_BUY = """🟢 XAUUSD | BUY SIGNAL

Entry Zone: 3634.00 - 3632.00

TP1: 3636.00
TP2: 3638.00
TP3: 3644.00

SL: 3630.00

-10 pips sebelum Zona akun cent boleh cicil dulu
"""

G2_REPORT = """📊 DAILY REPORT VIP DAY TRADING BITOREX
✅ GBPJPY → WIN +150 Pips
✅ XAUUSD → WIN +33 Pips
📈 TOTAL PROFIT: +374 PIPS
🎯 WIN RATE: 100%
"""

G3_BUY = """MAX LEVERAGE 💥
🔤🔤🔤🔤🔤⚡️⚡️⚡️⚡️
🔠🟢🔠🔤🔤🔠🔠
🔤🔤   3645-3644-3643📈
🔴SL ▶️3641.000🚫
TP 1 ➡️3647
TP 2 ➡️3649
TP 3 ➡️3655
-10 PIPS dari zona boleh cicil
akun cent boleh masuk cicil 3647/46
"""

G3_BUY_TYPO = """MAX LEVERAGE 💥
🔤🔤🔤🔤🔤⚡️⚡️⚡️⚡️
🔠🟢🔠🔤🔤🔠🔠
🔤🔤   3648-4647-3646📈
🔴SL ▶️3644.000🚫
TP 1 ➡️3650
TP 2 ➡️3652
TP 3 ➡️3658
-10 PIPS dari zona boleh cicil
akun cent boleh masuk cicil 3850/49
"""

G3_REPORT = """Max Leverage DAILY REPORT
TOTAL PROFIT : +280 PIPS
WIN RATE (WR):92.9%
"""


def test_g1_emoji_buy_and_sell() -> None:
    buy = parse_vip_message(G1_BUY, "G1", "VIP SCALPING XAUUSD", message_id=101, live_price=3606.0)
    assert buy is not None
    assert buy.direction == "BUY"
    assert buy.zone_start == 3604.0
    assert buy.zone_end == 3602.0
    assert buy.sl == 3600.0
    assert (buy.tp1, buy.tp2, buy.tp3) == (3606.0, 3610.0, 3614.0)
    assert buy.invalidate_on == "TP3"

    sell = parse_vip_message(G1_SELL, "G1", "VIP SCALPING XAUUSD", message_id=102, live_price=3630.0)
    assert sell is not None
    assert sell.direction == "SELL"
    assert sell.zone_start == 3631.0
    assert sell.zone_end == 3633.0
    assert sell.sl == 3635.0
    assert (sell.tp1, sell.tp2, sell.tp3) == (3629.0, 3625.0, 3621.0)


def test_g2_clean_buy_and_sell() -> None:
    sell = parse_vip_message(G2_SELL, "G2", "VIP Day Trading", message_id=201)
    assert sell is not None
    assert sell.direction == "SELL"
    assert sell.zone_start == 3654.0
    assert sell.zone_end == 3656.0
    assert sell.sl == 3658.99
    assert (sell.tp1, sell.tp2, sell.tp3) == (3652.0, 3650.0, 3644.0)
    assert sell.invalidate_on == "TP3"

    buy = parse_vip_message(G2_BUY, "G2", "VIP Day Trading", message_id=202)
    assert buy is not None
    assert buy.direction == "BUY"
    assert buy.zone_start == 3634.0
    assert buy.zone_end == 3632.0
    assert buy.sl == 3630.0
    assert (buy.tp1, buy.tp2, buy.tp3) == (3636.0, 3638.0, 3644.0)


def test_g3_emoji_and_typo_outlier_filter() -> None:
    sig = parse_vip_message(G3_BUY, "G3", "VIP Max Leverage", message_id=301)
    assert sig is not None
    assert sig.direction == "BUY"
    assert sig.zone_start == 3645.0
    assert sig.zone_end == 3643.0
    assert sig.sl == 3641.0
    assert (sig.tp1, sig.tp2, sig.tp3) == (3647.0, 3649.0, 3655.0)
    assert sig.invalidate_on == "TP1"

    typo = parse_vip_message(G3_BUY_TYPO, "G3", "VIP Max Leverage", message_id=302)
    assert typo is not None
    assert typo.direction == "BUY"
    assert typo.zone_start == 3648.0
    assert typo.zone_end == 3646.0
    assert typo.sl == 3644.0
    assert (typo.tp1, typo.tp2, typo.tp3) == (3650.0, 3652.0, 3658.0)
    assert "4647" in typo.filtered_typos


def test_rejects_reports_rules_non_gold_and_far_price() -> None:
    assert parse_vip_message(G1_REPORT, "G1") is None
    assert parse_vip_message(G2_RULES, "G2") is None
    assert parse_vip_message(G2_REPORT, "G2") is None
    assert parse_vip_message(G3_REPORT, "G3") is None

    non_gold = """🟢 GBPJPY | BUY SIGNAL
    Entry Zone: 3634.00 - 3632.00
    TP1: 3636.00
    SL: 3630.00
    """
    assert parse_vip_message(non_gold, "G2") is None

    # Live price deviation guard rejects stale/wrong-instrument prices
    assert parse_vip_message(G2_BUY, "G2", live_price=2650.0, max_price_deviation_usd=60.0) is None

    # Contradicting explicit word rejects
    contradict = """🔴 XAUUSD | SELL SIGNAL
    Entry Zone: 3634.00 - 3632.00
    TP1: 3636.00
    SL: 3630.00
    """
    assert parse_vip_message(contradict, "G2") is None


def test_admin_commands() -> None:
    c1 = parse_admin_command("ZONA INVALID, batal entry", "G3", reply_to_msg_id=301)
    assert c1 is not None and c1.action == "CANCEL_SIGNAL" and c1.reply_to_msg_id == 301

    c2 = parse_admin_command("Cut loss now", "G1")
    assert c2 is not None and c2.action == "CLOSE_GROUP"

    c3 = parse_admin_command("Geser BE sekarang", "G2")
    assert c3 is not None and c3.action == "MOVE_BE"

    assert parse_admin_command(G2_RULES, "G2") is None
    assert parse_admin_command(G2_BUY, "G2") is None
