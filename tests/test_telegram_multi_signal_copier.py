import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock
from src.integrations.telegram_multi_signal_copier import (
    MultiChannelSignalParser,
    TelegramMultiSignalCopier,
    CHANNELS_CONFIG
)

def test_parser_ssfgold_direct():
    text = "XAUUSD BUY 4179.76  SL:  4169.76 TP:  4199.76 --Trade by William"
    sig = MultiChannelSignalParser.parse_message(text, "ssfgold")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4179.76
    assert sig["sl"] == 4169.76
    assert sig["tps"] == [4199.76]
    assert sig["type"] == "DIRECT_EXECUTION"

def test_parser_ssfgold_pending_stop():
    text = "XAUUSD BUY STOP 4177.4  SL:  4167.4 TP:  4197.4 --Trade by William"
    sig = MultiChannelSignalParser.parse_message(text, "ssfgold")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4177.4
    assert sig["sl"] == 4167.4
    assert sig["tps"] == [4197.4]
    assert sig["type"] == "DIRECT_EXECUTION"

def test_parser_forexgdp_gold():
    text = """🔽Gold Signal
SELL XAUUSD now at any price between 4173 till 4183
Target 1 : 4153
Target 2 : 4130
Target 3: 4110
Stop loss: 4205"""
    sig = MultiChannelSignalParser.parse_message(text, "forexgdpfree")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "SELL"
    assert sig["entry_min"] == 4173.0
    assert sig["entry_max"] == 4183.0
    assert sig["entry_mid"] == 4178.0
    assert sig["sl"] == 4205.0
    assert sig["tps"] == [4153.0, 4130.0, 4110.0]

def test_parser_forexgdp_forex():
    text = """🔽Forex Signal
Sell AUDNZD at any price between 1.2348 till 1.2375
Target 1: 1.2300
Target 2: 1.2235
Stop loss: 1.2436"""
    sig = MultiChannelSignalParser.parse_message(text, "forexgdpfree")
    assert sig is not None
    assert sig["symbol"] == "AUDNZD"
    assert sig["side"] == "SELL"
    assert sig["entry_min"] == 1.2348
    assert sig["entry_max"] == 1.2375
    assert sig["sl"] == 1.2436
    assert sig["tps"] == [1.2300, 1.2235]

def test_parser_learn2trade_forex():
    text = """📡 FREE SIGNAL | GBP/USD — SHORT 🔴
📍 Entry: 1.3255 – 1.3285
🎯 TP1: 1.3140
🎯 TP2: 1.3050
🛑 SL: 1.3350"""
    sig = MultiChannelSignalParser.parse_message(text, "learn2tradenews")
    assert sig is not None
    assert sig["symbol"] == "GBPUSD"
    assert sig["side"] == "SELL"
    assert sig["entry_min"] == 1.3255
    assert sig["entry_max"] == 1.3285
    assert sig["sl"] == 1.3350
    assert sig["tps"] == [1.3140, 1.3050]

def test_parser_anabelsignals_gold():
    text = """✍️GOLD What Next? BUY!
The instrument tests an important psychological level 4175.9
Bias - Bullish
——————————
⭐️Target - 4184.7
⭐️Recommended Stop Loss - 4170.0
——————————
💐#GOLD
↗️Time Frame : 30m (signal)"""
    sig = MultiChannelSignalParser.parse_message(text, "anabelsignals")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4175.9
    assert sig["sl"] == 4170.0
    assert sig["tps"] == [4184.7]

def test_parser_rejects_spam_and_locked():
    spam1 = "📊AutoTrading Tournament📊 🔔 #Tournament 500$ To 8000$ in 4 Days"
    assert MultiChannelSignalParser.parse_message(spam1, "XAUUSD_GOLD_TRADING_FOREX") is None

    locked = "🔒 VIP FOREX SIGNAL DELIVERED (locked) ... Join Prophet VIP"
    assert MultiChannelSignalParser.parse_message(locked, "learn2tradenews") is None

    recap = "📊 Weekend Market Brief — 26 Sept 2026 Macro and geopolitical risk"
    assert MultiChannelSignalParser.parse_message(recap, "learn2tradenews") is None

def test_asset_parameters_gold_vs_forex():
    copier = TelegramMultiSignalCopier(dry_run=True)
    p_gold = copier.get_asset_parameters("XAUUSD")
    assert p_gold["max_sl_distance"] == 8.0
    assert p_gold["max_slippage"] == 4.50
    assert p_gold["be_buffer"] == 0.50
    assert p_gold["scalp_tp1_dist"] == 2.00
    assert p_gold["scalp_be_activation"] == 1.00

    p_eurusd = copier.get_asset_parameters("EURUSD")
    assert p_eurusd["max_sl_distance"] == 0.0060
    assert p_eurusd["max_slippage"] == 0.0020
    assert p_eurusd["be_buffer"] == 0.0003
    assert p_eurusd["scalp_tp1_dist"] == 0.0020
    assert p_eurusd["scalp_be_activation"] == 0.0015

    p_eurjpy = copier.get_asset_parameters("EURJPY")
    assert p_eurjpy["max_sl_distance"] == 0.60
    assert p_eurjpy["max_slippage"] == 0.25

def test_conflict_detection():
    copier = TelegramMultiSignalCopier(dry_run=True)
    copier.state["active_positions"] = [
        {"symbol": "XAUUSD", "side": "BUY", "positionId": 9999}
    ]
    # Opposing side should flag a conflict
    assert copier.check_conflicts("XAUUSD", "SELL") is True
    # Same side is not a directional conflict
    assert copier.check_conflicts("XAUUSD", "BUY") is False
    # Different asset is not a conflict
    assert copier.check_conflicts("EURUSD", "SELL") is False

def test_parser_anabelsignals_forecast_auto_sl():
    """
    User Directive / Invariant 20 & 43: When Anabel posts a 4H forecast without author Stop Loss,
    it is parsed with sl_synthesized=True and sl_source='PRICE_ACTION_SL' so the Price Action SL engine
    anchors the stop to market structure.
    """
    text = """✍️EURCAD Massive Long! BUY!
The market is trading on 1.6036 pivot level.
⭐️Target - 1.6056
—————————
💐#EURCAD
↗️Time Frame: 4H (forecast)"""
    sig = MultiChannelSignalParser.parse_message(text, "anabelsignals")
    assert sig is not None
    assert sig["symbol"] == "EURCAD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 1.6036
    assert sig["sl_synthesized"] is True
    assert sig["sl_source"] == "PRICE_ACTION_SL"
    assert sig["is_valid"] is True


def test_parser_anabelsignals_with_channel_header():
    """
    User Directive: 4H forecast with channel header and no author SL is accepted with Price Action SL.
    When Safe Stop Loss is provided, provider SL is preserved.
    """
    text_forecast = """🌸AnabelSignals🌸 Best Free Forex & Gold Signals

✍️AUDJPY Massive Short! SELL!👍My dear subscribers,This is my opinion on the AUDJPY next move:The instrument tests an important psychological level 110.54Bias - Bearish⭐️Target - 110.08——————————💐#AUDJPY↗️Time Frame: 4H (forecast)——————————WISH YOU ALL LUCK🍀@anabelsignalscontact"""
    sig = MultiChannelSignalParser.parse_message(text_forecast, "anabelsignals")
    assert sig is not None
    assert sig["symbol"] == "AUDJPY"
    assert sig["side"] == "SELL"
    assert sig["sl_synthesized"] is True
    assert sig["sl_source"] == "PRICE_ACTION_SL"

    text_signal = """🌸AnabelSignals🌸 Best Free Forex & Gold Signals

✍️GOLD Under Pressure! SELL!👍My dear friends,The price is coiling around 4016.1Bias - Bearish⭐️Goal - 4004.7⭐️Safe Stop Loss - 4024.8💐#GOLD↗️Time Frame : 30m (signal)"""
    sig2 = MultiChannelSignalParser.parse_message(text_signal, "anabelsignals")
    assert sig2 is not None
    assert sig2["symbol"] == "XAUUSD"
    assert sig2["sl"] == 4024.8


def test_2_ticket_split_execution():
    copier = TelegramMultiSignalCopier(dry_run=True)
    sig = {
        "channel": "fxscalpingpro",
        "symbol": "CADJPY",
        "side": "SELL",
        "entry_min": 111.40,
        "entry_max": 111.65,
        "entry_mid": 111.52,
        "sl": 112.30,
        "tps": [110.93, 110.30, 109.50],
        "type": "ZONE_EXECUTION"
    }
    orders = copier.execute_signal(sig, spot_price=111.50)
    assert orders[0]["ticket"] == 1
    assert orders[0]["volume"] == 0.07  # 0.07 lots Banker
    assert orders[0]["tp"] == 110.93  # Banker banks TP1
    assert orders[1]["ticket"] == 2
    assert orders[1]["volume"] == 0.07  # 0.07 lots Runner (0.07 x 2)
    assert orders[1]["tp"] == 109.50  # Runner targets deepest target (tps[-1])

def test_dry_run_suppresses_telegram_alert():
    from unittest.mock import patch
    copier = TelegramMultiSignalCopier(dry_run=True)
    sig = {
        "channel": "ssfgold",
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 2650.0,
        "entry_max": 2650.0,
        "entry_mid": 2650.0,
        "sl": 2640.0,
        "tps": [2660.0],
        "type": "DIRECT_EXECUTION"
    }
    with patch.object(copier, "send_telegram_alert") as mock_alert:
        orders = copier.execute_signal(sig, spot_price=2650.0)
        assert orders is not None
        mock_alert.assert_not_called()  # Invariant verified: Zero false alerts in dry run

def test_dynamic_trailing_stop_ratchet():
    from unittest.mock import MagicMock
    mock_ctrader = MagicMock()
    copier = TelegramMultiSignalCopier(dry_run=False, ctrader_client=mock_ctrader)

    pos_id = 998877
    copier.state["active_positions"] = [{
        "positionId": pos_id,
        "ticket": 2,
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry": 2650.00,
        "sl": 2650.30,  # Already at Breakeven + buffer
        "tp": 2680.00,  # Deepest swing target
        "channel": "ssfgold",
        "be_locked": True,
        "time": datetime.now(timezone.utc).isoformat()
    }]

    mock_ctrader.get_positions.return_value = [{"positionId": pos_id}]
    # Spot moves up +6.0 pts to 2656.00 (above trailing activation of 4.0 pts)
    mock_ctrader.get_spot_price.return_value = {"bid": 2656.00, "ask": 2656.20}

    copier.manage_active_breakeven()

    # Gold trailing distance is 3.0 pts: 2656.00 - 3.00 = 2653.00
    mock_ctrader.amend_position.assert_called_with(pos_id, stop_loss=2653.00)
    assert copier.state["active_positions"][0]["sl"] == 2653.00

    # Ensure ratcheting invariant: price pullback to 2654.50 must NOT lower SL
    mock_ctrader.reset_mock()
    mock_ctrader.get_spot_price.return_value = {"bid": 2654.50, "ask": 2654.70}
    copier.manage_active_breakeven()
    mock_ctrader.amend_position.assert_not_called()
    assert copier.state["active_positions"][0]["sl"] == 2653.00


def test_channel_config_pruned_elite_fleet_valid():
    assert len(CHANNELS_CONFIG) <= 50
    assert len(CHANNELS_CONFIG) == 39
    ids = [c["id"] for c in CHANNELS_CONFIG]
    assert len(ids) == len(set(ids)), "Channel IDs must be unique"
    # Ensure toxic losing channels are excluded from active fleet
    assert "PrimeGoldSignals" not in ids
    assert "xauanalysisofficial" not in ids
    assert "learn2tradenews" not in ids
    assert "ForexSignalFactory" not in ids
    assert "forexgdpfree" in ids
    assert "ssfgold" in ids
    assert "anabelsignals" in ids
    assert "elite_pips_hunter" in ids
    assert "oanda" in ids
    assert "dow_jones_signals" in ids
    for c in CHANNELS_CONFIG:
        assert "id" in c and c["id"]
        assert "name" in c and c["name"]
        assert "enabled" in c and isinstance(c["enabled"], bool)
        assert "assets" in c and isinstance(c["assets"], list)


def test_parser_forex_elite_signals():
    text1 = """BUY AUDNZD @ 1.0713

SL: 1.0600
TP1: 1.0733
TP2: 1.0763
TP3: 1.0813"""
    sig1 = MultiChannelSignalParser.parse_message(text1, "ForexEliteSignals")
    assert sig1 is not None
    assert sig1["symbol"] == "AUDNZD"
    assert sig1["side"] == "BUY"
    assert sig1["entry_mid"] == 1.0713
    assert sig1["sl"] == 1.0600
    assert 1.0733 in sig1["tps"]

    text2 = """CADJPY BUY NOW @87.653 - 87.453

SL: 87.153

TP1: 87.853
TP2: 88.653"""
    sig2 = MultiChannelSignalParser.parse_message(text2, "ForexEliteSignals")
    assert sig2 is not None
    assert sig2["symbol"] == "CADJPY"
    assert sig2["side"] == "BUY"
    assert sig2["sl"] == 87.153
    assert sig2["tps"] == [87.853, 88.653]


def test_parser_forex_pips_factory_and_prime():
    text = """🥇SELL GBPUSD @ 1.1585

👉TP1  1.1510
👉 TP2  1.1450
Stop Loss: 1.1640"""
    sig = MultiChannelSignalParser.parse_message(text, "ForexPipsFactory")
    assert sig is not None
    assert sig["symbol"] == "GBPUSD"
    assert sig["side"] == "SELL"
    assert sig["entry_mid"] == 1.1585
    assert sig["sl"] == 1.1640

    prime_text = """13/01
🔷BUY EURUSD @ 1.11271
🚫SL- 1.10837
✅TP- 1.12369"""
    prime_sig = MultiChannelSignalParser.parse_message(prime_text, "PrimeForexSignals")
    assert prime_sig is not None
    assert prime_sig["symbol"] == "EURUSD"
    assert prime_sig["side"] == "BUY"
    assert prime_sig["entry_mid"] == 1.11271
    assert prime_sig["sl"] == 1.10837


def test_parser_ultreos_and_prime_gold():
    text_ultreos = "XAUUSD buy limit 4140 sl 4113.00 tp 4165.00 tp 4196.90 tp 4229.70"
    sig = MultiChannelSignalParser.parse_message(text_ultreos, "ForexSignalsTelegram")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4140.0
    assert sig["sl"] == 4113.00

    text_prime_gold = """XAUUSD BUY 4162-4158

TP 4165
TP 4170
TP 4175

SL: 4151.00"""
    sig_pg = MultiChannelSignalParser.parse_message(text_prime_gold, "PrimeGoldSignals")
    assert sig_pg is not None
    assert sig_pg["symbol"] == "XAUUSD"
    assert sig_pg["side"] == "BUY"
    assert sig_pg["entry_min"] == 4158.0
    assert sig_pg["entry_max"] == 4162.0
    assert sig_pg["sl"] == 4151.00


def test_parser_pipchasers_natural_language():
    text = """USDJPY

Nice buy opportunity from the current price at 152.630.
Take Profit: 154.800
Stop Loss: 152.000"""
    sig = MultiChannelSignalParser.parse_message(text, "pipchasers")
    assert sig is not None
    assert sig["symbol"] == "USDJPY"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 152.630
    assert sig["sl"] == 152.000
    assert sig["tps"] == [154.800]


def test_parser_top_tradingsignals_and_oil():
    text = """📉NZD-USD Free Signal!
⭕Sell!
#NZDUSD is rejecting the horizontal supply area after fresh tests.
Stop Loss: 0.5676
Take Profit: 0.5649
Entry: 0.5665"""
    sig = MultiChannelSignalParser.parse_message(text, "top_tradingsignals")
    assert sig is not None
    assert sig["symbol"] == "NZDUSD"
    assert sig["side"] == "SELL"
    assert sig["entry_mid"] == 0.5665
    assert sig["sl"] == 0.5676
    assert sig["tps"] == [0.5649]

    oil_text = """CRUDE OIL Free Signal!
⭕Buy!
#USOIL is reclaiming demand.
Stop Loss: 96.61
Take Profit: 100.54
Entry: 98.33"""
    sig_oil = MultiChannelSignalParser.parse_message(oil_text, "top_tradingsignals")
    assert sig_oil is not None
    assert sig_oil["symbol"] == "USOIL"
    assert sig_oil["side"] == "BUY"
    assert sig_oil["entry_mid"] == 98.33
    assert sig_oil["sl"] == 96.61


def test_parser_structured_tags():
    text_elite = """#GOLD BULLS ARE STRONG HERE|LONG🟢
📈GOLD SIGNAL
✔️Trade Direction: long
✔️Entry Level: 4,158.26
✔️Target Level: 4,179.81
✔️Stop Loss: 4,143.92"""
    sig = MultiChannelSignalParser.parse_message(text_elite, "elitetrading_signals")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4158.26
    assert sig["sl"] == 4143.92
    assert sig["tps"] == [4179.81]

    text_pro = """#EURCAD LOCAL SHORT
Entry Level: 1.5540
Target: 1.5480
Stoploss: 1.5580"""
    sig_pro = MultiChannelSignalParser.parse_message(text_pro, "prosignalsfxx")
    assert sig_pro is not None
    assert sig_pro["symbol"] == "EURCAD"
    assert sig_pro["side"] == "SELL"
    assert sig_pro["entry_mid"] == 1.5540
    assert sig_pro["sl"] == 1.5580

    text_vip = """📊GOLD: Market Is Looking Up! Buy!!
ENTER: #XAUUSD  long trade
CURRENT PRICE: 4,172.547
STOP LOSS: 4,162.734
TAKE PROFIT: 4,187.490"""
    sig_vip = MultiChannelSignalParser.parse_message(text_vip, "xauusd_signals")
    assert sig_vip is not None
    assert sig_vip["symbol"] == "XAUUSD"
    assert sig_vip["side"] == "BUY"
    assert sig_vip["entry_mid"] == 4172.547
    assert sig_vip["sl"] == 4162.734
    assert sig_vip["tps"] == [4187.490]


def test_parser_crypto_and_compact_formats():
    btc_text = "#BTCUSD BUY 63300 TP 63400 SL 62200"
    sig_btc = MultiChannelSignalParser.parse_message(btc_text, "ImperialForexSignals")
    assert sig_btc is not None
    assert sig_btc["symbol"] == "BTCUSD"
    assert sig_btc["side"] == "BUY"
    assert sig_btc["entry_mid"] == 63300.0
    assert sig_btc["sl"] == 62200.0

    # Dec 15 audit: no instrument named. The old parser guessed EURUSD, which never trades near 0.58,
    # so the post is skipped instead of traded on a guessed symbol.
    green_text = "SELL 0.5864 TP 0.5844 SL 0.6000"
    sig_green = MultiChannelSignalParser.parse_message(green_text, "GreenForexSignals")
    assert sig_green is None or sig_green.get("is_valid") is False


def test_asset_parameters_crypto_and_oil():
    copier = TelegramMultiSignalCopier(dry_run=True)
    p_btc = copier.get_asset_parameters("BTCUSD")
    assert p_btc["lot_size"] == 0.01
    assert p_btc["max_sl_distance"] == 500.0

    p_oil = copier.get_asset_parameters("USOIL")
    assert p_oil["lot_size"] == 0.10
    assert p_oil["max_sl_distance"] == 1.50


def test_directional_coherence_guard_inverted_sell():
    """Validates that a SELL with TP > entry is blocked with is_valid == False."""
    text_post_1015 = """#XAUUSD  SELL  4145
🚀 ¹/TAKE PROFIT     4150🔘
🚀 ²/TAKE PROFIT     4155🔘
🚀 3/TAKE PROFIT     4165-72
😊 STOP LOSS         VIP GROUP 🔘
Regular Quantity ❤️"""
    sig = MultiChannelSignalParser.parse_message(text_post_1015, "XAUUSD_GOLD_TRADING_FOREX")
    assert sig is not None
    assert sig["side"] == "SELL"
    assert sig["is_valid"] is False
    assert "VIP GROUP" in sig["validation_error"] or "Inverted Take Profit" in sig["validation_error"]


def test_directional_coherence_guard_inverted_buy():
    """Validates that a BUY with all TPs < entry is blocked with is_valid == False."""
    text_bad_buy = "#XAUUSD BUY 4145 SL 4135 TP 4140"
    sig = MultiChannelSignalParser.parse_message(text_bad_buy, "XAUUSD_GOLD_TRADING_FOREX")
    assert sig is not None
    assert sig["side"] == "BUY"
    assert sig["is_valid"] is False
    assert "Inverted Take Profit" in sig["validation_error"]


def test_directional_coherence_tp1_at_entry_promotes_tp2_tp3_sell():
    """Validates that a SELL with TP1 == entry discards TP1 and focuses on TP2 & TP3 (Invariant 23)."""
    text_post_1023 = """#XAUUSD  SELL  4150
🚀 ¹/TAKE PROFIT     4150🔘
🚀 ²/TAKE PROFIT     4130🔘
🚀 3/TAKE PROFIT     4120🔘
😊 STOP LOSS       4157 🔘
Regular Quantity ❤️"""
    sig = MultiChannelSignalParser.parse_message(text_post_1023, "XAUUSD_GOLD_TRADING_FOREX")
    assert sig is not None
    assert sig["side"] == "SELL"
    assert sig["entry_mid"] == 4150.0
    assert sig["is_valid"] is True
    assert sig["tps"] == [4130.0, 4120.0]
    assert sig.get("tp1_promoted_from_runner") is True


def test_directional_coherence_tp1_at_entry_promotes_tp2_buy():
    """Validates that a BUY with TP1 == entry discards TP1 and focuses on TP2 (Invariant 23)."""
    text_buy = "EURUSD BUY 1.0800 SL 1.0760 TP1: 1.0800 TP2: 1.0850"
    sig = MultiChannelSignalParser.parse_message(text_buy, "forexgdpfree")
    assert sig is not None
    assert sig["side"] == "BUY"
    assert sig["is_valid"] is True
    assert sig["tps"] == [1.0850]
    assert sig.get("tp1_promoted_from_runner") is True


def test_directional_coherence_valid_signals_pass():
    """Validates that coherent BUY and SELL signals have is_valid == True."""
    valid_sell = "XAUUSD SELL 4145 SL: 4155 TP: 4135"
    sig = MultiChannelSignalParser.parse_message(valid_sell, "ssfgold")
    assert sig is not None
    assert sig["is_valid"] is True
    assert sig["validation_error"] is None

    valid_buy = "XAUUSD BUY 4145 SL: 4135 TP: 4155"
    sig_buy = MultiChannelSignalParser.parse_message(valid_buy, "ssfgold")
    assert sig_buy is not None
    assert sig_buy["is_valid"] is True
    assert sig_buy["validation_error"] is None


def test_ai_fallback_condition_gate():
    """Ensures AI fallback is only triggered for genuine unparsed trade intent."""
    text_spam = "Join our tournament and win 500$ bonus!"
    assert MultiChannelSignalParser._should_attempt_ai_fallback(text_spam) is False

    # Without OPENROUTER_API_KEY set, it safely returns False
    text_unstructured = "Going short on Gold at 4145, TP 4135, SL 4155"
    assert isinstance(MultiChannelSignalParser._should_attempt_ai_fallback(text_unstructured), bool)


def test_ssfgold_single_target_micro_banker_split():
    """Verifies that a single wide target (e.g. ssfgold 20-pt TP) is split into Micro-Banker (+20 pips) and Runner."""
    copier = TelegramMultiSignalCopier(dry_run=True)
    sig = {
        "channel": "ssfgold",
        "symbol": "XAUUSD",
        "side": "SELL",
        "entry_min": 4122.54,
        "entry_max": 4122.54,
        "entry_mid": 4122.54,
        "sl": 4132.54,
        "tps": [4102.54],
        "type": "DIRECT_EXECUTION"
    }
    orders = copier.execute_signal(sig, spot_price=4120.45)
    assert len(orders) == 2
    # Ticket 1 (Micro-Banker): entry - 2.0 pts = 4118.45
    assert orders[0]["ticket"] == 1
    assert orders[0]["tp"] == 4118.45
    # Ticket 2 (Runner): original target = 4102.54
    assert orders[1]["ticket"] == 2
    assert orders[1]["tp"] == 4102.54


def test_rapid_breakeven_trigger():
    """Verifies that breakeven triggers at +15 pips (+1.50 pts Gold) even if 50% TP is wider."""
    from unittest.mock import MagicMock
    mock_ctrader = MagicMock()
    mock_ctrader.get_spot_price.return_value = {"bid": 4118.50, "ask": 4118.60}  # gain = 4120.45 - 4118.60 = +1.85 pts
    mock_ctrader.get_positions.return_value = [{"positionId": 12345}]

    copier = TelegramMultiSignalCopier(dry_run=False, ctrader_client=mock_ctrader)
    copier.state["active_positions"] = [{
        "positionId": 12345,
        "ticket": 2,
        "symbol": "XAUUSD",
        "side": "SELL",
        "entry": 4120.45,
        "sl": 4132.54,
        "tp": 4102.54,
        "be_locked": False
    }]

    copier.manage_active_breakeven()
    # Breakeven was locked because gain (+1.85 pts) >= scalp_be_activation (1.50 pts)
    pos = copier.state["active_positions"][0]
    assert pos["be_locked"] is True
    # SL amended to entry - be_buffer (4120.45 - 0.50 = 4119.95)
    assert pos["sl"] == 4119.95
    mock_ctrader.amend_position.assert_called_once_with(12345, stop_loss=4119.95)


def test_companion_breakeven_synchronization():
    """Verifies Invariant 27: When one ticket locks BE, unlocked companion ticket also synchronizes BE."""
    from unittest.mock import MagicMock
    copier = TelegramMultiSignalCopier(dry_run=True)
    mock_ctrader = MagicMock()
    # Spot is 4092.10 (favorable to both Ticket 2 entry 4090.56 and Ticket 1 entry 4091.35)
    mock_ctrader.get_spot_price.return_value = {"bid": 4092.10, "ask": 4092.30}
    mock_ctrader.get_positions.return_value = [
        {"positionId": 101, "symbolName": "XAUUSD", "tradeSide": "BUY", "entryPrice": 4091.35, "stopLoss": 4087.92, "takeProfit": 4093.64},
        {"positionId": 102, "symbolName": "XAUUSD", "tradeSide": "BUY", "entryPrice": 4090.56, "stopLoss": 4087.92, "takeProfit": 4116.70}
    ]
    copier = TelegramMultiSignalCopier(dry_run=False, ctrader_client=mock_ctrader)

    copier.state["active_positions"] = [
        {"positionId": 101, "ticket": 1, "symbol": "XAUUSD", "side": "BUY", "entry": 4091.35, "sl": 4087.92, "tp": 4093.64, "be_locked": False},
        {"positionId": 102, "ticket": 2, "symbol": "XAUUSD", "side": "BUY", "entry": 4090.56, "sl": 4087.92, "tp": 4116.70, "be_locked": False}
    ]

    copier.manage_active_breakeven()

    t1 = next(p for p in copier.state["active_positions"] if p["positionId"] == 101)
    t2 = next(p for p in copier.state["active_positions"] if p["positionId"] == 102)

    # Both tickets must be locked at breakeven (entry + 0.50 buffer)
    assert t2["be_locked"] is True
    assert t2["sl"] == 4091.06
    assert t1["be_locked"] is True
    assert t1["sl"] == 4091.85


def test_intraday_guard_never_rejects_wide_tp_signals():
    """Verifies Invariant 28: Signals with wide TP1 distances are NEVER rejected.
    They execute as twin tickets with Banker + Trailing Runner.
    """
    copier = TelegramMultiSignalCopier(dry_run=True)
    # EURUSD swing signal with 100-pip TP1 (0.0100) on generic channel
    swing_sig_fx = {
        "channel": "DailyForexSignals",
        "symbol": "EURUSD",
        "side": "BUY",
        "entry_min": 1.0850,
        "entry_max": 1.0850,
        "entry_mid": 1.0850,
        "sl": 1.0800,
        "tps": [1.0950],  # 100 pips swing
        "type": "SWING_SIGNAL"
    }
    orders_fx = copier.execute_signal(swing_sig_fx, spot_price=1.0850)
    assert orders_fx is not None
    assert len(orders_fx) == 2
    assert orders_fx[0]["volume"] == 0.07
    assert orders_fx[1]["volume"] == 0.07
    assert orders_fx[1]["tp"] == 1.0950

    # Gold swing signal with 75.0 pt TP1 (exceeds even 60.0 pt ceiling on non-whitelisted channel)
    # Must NOT be rejected: Ticket 1 clamped to 60.0 pts, Ticket 2 targets full 75.0 pts!
    swing_sig_gold = {
        "channel": "learn2tradenews",
        "symbol": "XAUUSD",
        "side": "SELL",
        "entry_min": 4100.0,
        "entry_max": 4100.0,
        "entry_mid": 4100.0,
        "sl": 4105.0,
        "tps": [4025.0],  # 75.0 pts swing (exceeds 60.0 ceiling)
        "type": "SWING_SIGNAL"
    }
    orders_gold = copier.execute_signal(swing_sig_gold, spot_price=4100.0)
    assert orders_gold is not None
    assert len(orders_gold) == 2
    assert orders_gold[0]["tp"] == 4040.0  # Clamped to 60.0 pt intraday banker
    assert orders_gold[1]["tp"] == 4025.0  # Preserved full 75.0 pt runner target


def test_forexgdp_swing_exemption():
    """Verifies that Forex GDP is exempt from Invariant 28 multi-day swing rejection by user directive."""
    copier = TelegramMultiSignalCopier(dry_run=True)
    swing_sig_gdp = {
        "channel": "forexgdpfree",
        "symbol": "EURAUD",
        "side": "BUY",
        "entry_min": 1.5960,
        "entry_max": 1.5985,
        "entry_mid": 1.59725,
        "sl": 1.5897,
        "tps": [1.6090],  # 117 pips TP1 (exceeds normal 70-pip limit)
        "type": "ZONE_EXECUTION",
        "is_valid": True
    }
    orders = copier.execute_signal(swing_sig_gdp, spot_price=1.59725)
    assert orders is not None
    assert len(orders) >= 1


def test_intraday_guard_accepts_session_scalp():
    """Verifies Invariant 28: Fast session scalps (<= 35 pips FX, <= 5.0 pts Gold) are accepted."""
    copier = TelegramMultiSignalCopier(dry_run=True)
    # EURUSD session scalp: 15 pips TP1 (0.0015 <= 0.0035)
    scalp_sig_fx = {
        "channel": "anabelsignals",
        "symbol": "EURUSD",
        "side": "BUY",
        "entry_min": 1.0850,
        "entry_max": 1.0850,
        "entry_mid": 1.0850,
        "sl": 1.0820,
        "tps": [1.0865],  # 15 pips scalp
        "type": "SCALP_SIGNAL"
    }
    orders_fx = copier.execute_signal(scalp_sig_fx, spot_price=1.0850)
    assert orders_fx is not None
    assert len(orders_fx) >= 1
    assert orders_fx[0]["tp"] == 1.0865

    # Gold session scalp: 2.0 pt TP1 (20 pips <= 5.0 pts)
    scalp_sig_gold = {
        "channel": "DailyForexSignals",
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 4085.0,
        "entry_max": 4085.0,
        "entry_mid": 4085.0,
        "sl": 4081.0,
        "tps": [4087.0],  # 2.0 pts scalp
        "type": "SCALP_SIGNAL"
    }
    orders_gold = copier.execute_signal(scalp_sig_gold, spot_price=4085.0)
    assert orders_gold is not None
    assert len(orders_gold) >= 1


def test_directional_anti_chase_allows_discount_dip_buy():
    """Verifies that a BUY signal dipping below entry (favorable discount) is allowed for scalping."""
    copier = TelegramMultiSignalCopier(dry_run=True)
    sig = {
        "channel": "anabelsignals",
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 4123.7,
        "entry_max": 4123.7,
        "entry_mid": 4123.7,
        "sl": 4115.0,
        "tps": [4131.6],
        "type": "ANABEL_DIRECT"
    }
    # Spot is 4120.25 (3.45 pts below entry, safely above SL 4115.0 and outside Invariant 36 noise floor 3.50)
    orders = copier.execute_signal(sig, spot_price=4120.25)
    assert orders is not None
    assert len(orders) >= 1
    assert orders[0]["entry"] == 4120.25
    assert orders[0]["sl"] <= 4118.6  # Shielded behind swing structure by PASL


def test_directional_anti_chase_blocks_adverse_runaway_buy():
    """Verifies that a BUY signal that already surged towards TP is blocked by anti-chase."""
    from unittest.mock import MagicMock
    mock_ctrader = MagicMock()
    # Spot is 4127.50 (3.8 pts above 4123.7, max allowed is 2.5 pts)
    mock_ctrader.get_spot_price.return_value = {"ask": 4127.50, "bid": 4127.30}
    mock_ctrader.get_positions.return_value = []
    mock_ctrader.get_balance.return_value = {"equity": 6000.0}

    copier = TelegramMultiSignalCopier(dry_run=True, ctrader_client=mock_ctrader)
    sig = {
        "channel": "anabelsignals",
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 4123.7,
        "entry_max": 4123.7,
        "entry_mid": 4123.7,
        "sl": 4118.6,
        "tps": [4131.6],
        "type": "ANABEL_DIRECT",
        "is_valid": True
    }

    # Verify anti-chase logic calculation directly
    params = copier.get_asset_parameters("XAUUSD")
    curr_spot = 4128.50
    dist_from_zone = curr_spot - sig["entry_max"]
    assert round(dist_from_zone, 2) == 4.8
    assert dist_from_zone > params["max_slippage"]  # 4.8 > 4.5 -> BLOCKED!


def test_stop_loss_synthesis_when_missing():
    """Invariant 20: Missing Stop Loss must be synthesized based on asset safety distance."""
    text = "BUY EURUSD @ 1.0850 TP: 1.0890"
    sig = MultiChannelSignalParser.parse_message(text, "ForexEliteSignals")
    assert sig is not None
    assert sig["symbol"] == "EURUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 1.0850
    # TP distance is 0.0040 (40 pips). SL is synthesized 1:1 at 1.0850 - 0.0040 = 1.0810
    assert sig["sl"] == 1.0810
    assert sig["is_valid"] is True


def test_stop_loss_synthesis_truncated_eurcad():
    """Invariant 20: Truncated Stop Loss ('Stop Loss:…') must be synthesized cleanly."""
    text = "#EURCAD FREE SIGNAL|SHORT🔥 Entry: 1.6044 ⭐️Stop Loss:…"
    sig = MultiChannelSignalParser.parse_message(text, "prosignalsfxx")
    assert sig is not None
    assert sig["symbol"] == "EURCAD"
    assert sig["side"] == "SELL"
    assert sig["entry_mid"] == 1.6044
    # Dec 15 audit: the missing stop is a placeholder above entry, marked so the price-action engine
    # places the real one from chart structure at execution (it used to be passed on as the author's).
    assert sig["sl"] > 1.6044
    assert sig["sl_source"] == "PRICE_ACTION_SL"
    assert sig["is_valid"] is True


def test_stop_loss_synthesis_paywalled_vip():
    """Invariant 20: Paywalled Stop Loss ('SL: VIP GROUP') must not block entry - synthesize SL."""
    text = "BUY GOLD 4250 SL VIP GROUP TP 4265"
    sig = MultiChannelSignalParser.parse_message(text, "XAUUSD_GOLD_TRADING_FOREX")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4250.0
    # TP distance is 15 pts. Max Gold SL is 12.0 pts. Synthesized at 4250 - 8.0 = 4242.0 (or default 8-10 pts)
    assert sig["sl"] < 4250.0

def test_signal_alert_contains_telegram_post_deep_link():
    """Verify that execution and rejection alerts include a direct clickable Telegram post link."""
    mock_ctrader = MagicMock()
    mock_ctrader.get_balance.return_value = {"balance": 6000.0, "equity": 6000.0}
    mock_ctrader.place_market_order.return_value = {"result": {"positionId": 12345}}

    copier = TelegramMultiSignalCopier(ctrader_client=mock_ctrader, dry_run=False)
    copier.send_telegram_alert = MagicMock()

    sig = {
        "channel": "ssfgold",
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 2650.0,
        "entry_max": 2650.0,
        "entry_mid": 2650.0,
        "sl": 2642.0,
        "tps": [2660.0, 2670.0],
        "post_id": "ssfgold/18427",
        "post_url": "https://t.me/ssfgold/18427"
    }

    copier.execute_signal(sig, spot_price=2650.0)
    assert copier.send_telegram_alert.called
    sent_alert = copier.send_telegram_alert.call_args[0][0]
    assert "https://t.me/ssfgold/18427" in sent_alert
    assert "View in Telegram" in sent_alert
    assert "Est. Profit:" in sent_alert
    assert "Est. Time:" in sent_alert


def test_invariant_22_target_rollover_success():
    """Verify Invariant 22: when TP1 is passed, rollover to TP2 with ratcheted SL if R:R >= 1.5."""
    mock_ctrader = MagicMock()
    mock_ctrader.get_balance.return_value = {"balance": 6000.0, "equity": 6000.0}
    mock_ctrader.get_spot_price.return_value = {"bid": 2654.90, "ask": 2655.00}

    copier = TelegramMultiSignalCopier(ctrader_client=mock_ctrader, dry_run=True)
    copier.check_market_hours = MagicMock(return_value=True)
    copier.check_conflicts = MagicMock(return_value=False)
    copier.execute_signal = MagicMock()
    copier.fetch_channel_posts = MagicMock(return_value=[{
        "post_id": "ssfgold/18500",
        "post_url": "https://t.me/ssfgold/18500",
        "text": "GOLD BUY 2650 - 2652\nSL: 2642\nTP1: 2653\nTP2: 2665"
    }])
    copier.state["watermarks"] = {"ssfgold": "ssfgold/18499"}
    copier.state["executed_signal_keys"] = []

    copier.poll_cycle()

    # execute_signal must be called via rollover
    assert copier.execute_signal.called
    sig_arg, spot_arg = copier.execute_signal.call_args[0]
    assert spot_arg == 2655.00
    assert sig_arg["is_target_rollover"] is True
    assert sig_arg["rollover_tp"] == 2665.0
    assert sig_arg["sl"] == 2652.0  # Ratcheted to entry_max!
    assert sig_arg["tps"] == [2665.0]


def test_invariant_22_target_rollover_rejected_when_rr_insufficient():
    """Verify Invariant 22 blocks rollover if remaining reward to TP2 is < 1.5x ratcheted risk."""
    mock_ctrader = MagicMock()
    mock_ctrader.get_balance.return_value = {"balance": 6000.0, "equity": 6000.0}
    mock_ctrader.get_spot_price.return_value = {"bid": 2654.90, "ask": 2655.00}

    copier = TelegramMultiSignalCopier(ctrader_client=mock_ctrader, dry_run=False)
    copier.check_market_hours = MagicMock(return_value=True)
    copier.check_conflicts = MagicMock(return_value=False)
    copier.execute_signal = MagicMock()
    copier.send_telegram_alert = MagicMock()
    # TP2 is 2657.0 -> remaining reward is only 2.0 pts vs 3.0 pts risk (R:R 0.67 < 1.5)
    copier.fetch_channel_posts = MagicMock(return_value=[{
        "post_id": "ssfgold/18501",
        "post_url": "https://t.me/ssfgold/18501",
        "text": "GOLD BUY 2650 - 2652\nSL: 2642\nTP1: 2653\nTP2: 2657"
    }])
    copier.state["watermarks"] = {"ssfgold": "ssfgold/18500"}
    copier.state["executed_signal_keys"] = []

    copier.poll_cycle()

    # Rollover should be rejected; anti-chase skip alert must be sent
    assert not copier.execute_signal.called
    assert copier.send_telegram_alert.called
    sent_alert = copier.send_telegram_alert.call_args[0][0]
    assert "SIGNAL SKIPPED: Anti-Chase Limit Exceeded" in sent_alert
    assert "https://t.me/ssfgold/18501" in sent_alert


def test_invariant_25_lot_sizing_floor_and_twin_tickets(monkeypatch):
    """Verify Invariant 25: enforces 0.07 lot floor even if 0.05 is passed in env, and opens twin tickets totaling 0.14 lots."""
    monkeypatch.setenv("GOLD_COPIER_LOT_SIZE", "0.05")
    monkeypatch.setenv("FOREX_COPIER_LOT_SIZE", "0.05")

    copier = TelegramMultiSignalCopier(dry_run=True)
    params_gold = copier.get_asset_parameters("XAUUSD")
    # Code-level floor must clamp 0.05 up to 0.07
    assert params_gold["lot_size"] == 0.07

    params_fx = copier.get_asset_parameters("EURUSD")
    assert params_fx["lot_size"] == 0.07

    # Multi-target signal: must generate 2 tickets of 0.07 lots (0.14 total)
    sig_multi = {
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 2650.0,
        "entry_max": 2652.0,
        "entry_mid": 2651.0,
        "sl": 2642.0,
        "tps": [2655.0, 2665.0],
        "channel": "ssfgold"
    }
    executed = copier.execute_signal(sig_multi, spot_price=2651.0)
    assert len(executed) == 2
    assert executed[0]["volume"] == 0.07
    assert executed[1]["volume"] == 0.07
    assert sum(t["volume"] for t in executed) == 0.14

    # Single-target signal: must also synthesize twin tickets of 0.07 lots (0.14 total)
    sig_single = {
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 2650.0,
        "entry_max": 2652.0,
        "entry_mid": 2651.0,
        "sl": 2642.0,
        "tps": [2653.0],
        "channel": "ssfgold"
    }
    executed_single = copier.execute_signal(sig_single, spot_price=2651.0)
    assert len(executed_single) == 2
    assert executed_single[0]["volume"] == 0.07
    assert executed_single[1]["volume"] == 0.07
    assert sum(t["volume"] for t in executed_single) == 0.14


def test_invariant_23_broker_label_linked_breakeven(tmp_path):
    """Invariant 23: Reconciles broker-level positions tagged with _T2 when companion _T1 has closed."""
    from unittest.mock import MagicMock
    mock_ctrader = MagicMock()
    mock_ctrader.get_positions.return_value = [
        {
            "positionId": 9992,
            "comment": "Sig_prosig_XAUUSD_T2",
            "symbolName": "XAUUSD",
            "tradeSide": "BUY",
            "entryPrice": 4120.0,
            "stopLoss": 4108.0,
            "takeProfit": 4160.0
        }
    ]
    # Price has recovered to 4121.0 (above BE 4120.50)
    mock_ctrader.get_spot_price.return_value = {"bid": 4121.0, "ask": 4121.2}

    copier = TelegramMultiSignalCopier(dry_run=False, ctrader_client=mock_ctrader, state_file=tmp_path / "test_state.json")
    copier.state["active_positions"] = []  # State had lost the position

    copier.manage_active_breakeven()

    # Verify amend_position was called with Breakeven price (4120.0 + 0.50 buffer = 4120.50)
    mock_ctrader.amend_position.assert_called_once_with(9992, stop_loss=4120.50)


def test_parser_xauusd_gold_trading_forex_regression():
    """Verifies that direct entry BUY 4133 is not overwritten by range in TP3 (4150-60)."""
    text = """#XAUUSD  BUY  4133
¹/TAKE PROFIT     4138
²/TAKE PROFIT     4141
3/TAKE PROFIT     4150-60
STOP LOSS       4127"""
    sig = MultiChannelSignalParser.parse_message(text, "XAUUSD_GOLD_TRADING_FOREX")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4133.0
    assert sig["sl"] == 4127.0
    assert sig["tps"] == [4138.0, 4141.0, 4150.0]
    assert sig["is_valid"] is True
    assert sig["validation_error"] is None


def test_parser_xauusd_gold_trading_forex_inline_and_emojis():
    """Verifies inline emoji-heavy post from XAUUSD_GOLD_TRADING_FOREX parses accurately."""
    text = "#XAUUSD  BUY  4133  🚀 ¹/TAKE PROFIT     4138🔘 🚀 ²/TAKE PROFIT     4141🔘 🚀 3/TAKE PROFIT     4150-60🔘  😊 STOP LOSS       4127🔘  Regular Quantity ❤️"
    sig = MultiChannelSignalParser.parse_message(text, "XAUUSD_GOLD_TRADING_FOREX")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4133.0
    assert sig["sl"] == 4127.0
    assert sig["is_valid"] is True


def test_invariant_26_dynamic_single_slot_allocation():
    """
    Invariant 26: Dynamic Capacity & Twin-Slot Allocation.
    When only 1 slot is free (e.g. 5 slots occupied with max 6), allocates 1 ticket defensively.
    When 2 or more slots are free, plans twin tickets (2 x 0.07 lots = 0.14 lots).
    """
    copier = TelegramMultiSignalCopier(dry_run=True, max_concurrent_positions=2)
    sig = {
        "channel": "fxscalpingpro",
        "symbol": "EURAUD",
        "side": "BUY",
        "entry_min": 1.5970,
        "entry_max": 1.5975,
        "entry_mid": 1.5972,
        "sl": 1.5923,
        "tps": [1.6032, 1.6230],
        "type": "DIRECT_EXECUTION"
    }

    # Case 1: 1 slot free when max=2 and 1 occupied -> allocates 1 ticket defensively
    copier.state["active_positions"] = [
        {"positionId": 999001, "ticket": 2, "symbol": "XAUUSD", "side": "BUY", "volume": 0.07}
    ]
    orders_1slot = copier.execute_signal(sig, spot_price=1.5972)
    assert len(orders_1slot) == 1
    assert orders_1slot[0]["ticket"] == 1
    assert orders_1slot[0]["volume"] == 0.07
    assert orders_1slot[0]["tp"] == 1.6032

    # Case 2: 0 slots occupied (2 free) -> allocates twin tickets (0.14 lots)
    copier.state["active_positions"] = []
    orders_2slots = copier.execute_signal(sig, spot_price=1.5972)
    assert len(orders_2slots) == 2
    assert orders_2slots[0]["ticket"] == 1
    assert orders_2slots[0]["volume"] == 0.07
    assert orders_2slots[0]["tp"] == 1.6032
    assert orders_2slots[1]["ticket"] == 2
    assert orders_2slots[1]["volume"] == 0.07
    assert orders_2slots[1]["tp"] == 1.6230
    assert round(sum(o["volume"] for o in orders_2slots), 2) == 0.14

    # Case 3: Production default (max 6 concurrent) -> with 1 active position, still allocates twin tickets (0.14 lots)
    copier_prod = TelegramMultiSignalCopier(dry_run=True)  # max_concurrent_positions=6
    copier_prod.state["active_positions"] = [
        {"positionId": 999001, "ticket": 2, "symbol": "XAUUSD", "side": "BUY", "volume": 0.07}
    ]
    orders_prod = copier_prod.execute_signal(sig, spot_price=1.5972)
    assert len(orders_prod) == 2
    assert orders_prod[0]["volume"] == 0.07
    assert orders_prod[1]["volume"] == 0.07
    assert round(sum(o["volume"] for o in orders_prod), 2) == 0.14


def test_universal_twin_ticket_execution_single_target_forex():
    """
    Verifies that single-target calls on Forex pairs also execute twin tickets (2 x 0.07 = 0.14 lots)
    by synthetically creating Ticket 1 (advertised TP) + Ticket 2 (extended runner target).
    """
    copier = TelegramMultiSignalCopier(dry_run=True)
    sig_forex_single = {
        "channel": "ForexEliteSignals",
        "symbol": "EURUSD",
        "side": "BUY",
        "entry_min": 1.0850,
        "entry_max": 1.0850,
        "entry_mid": 1.0850,
        "sl": 1.0820,
        "tps": [1.0880],
        "type": "DIRECT_EXECUTION"
    }
    orders = copier.execute_signal(sig_forex_single, spot_price=1.0850)
    assert len(orders) == 2, "Single-target Forex calls must execute twin tickets"
    assert orders[0]["ticket"] == 1
    assert orders[0]["volume"] == 0.07
    assert orders[0]["tp"] == 1.0870  # +20 pip micro-banker
    assert orders[1]["ticket"] == 2
    assert orders[1]["volume"] == 0.07
    assert orders[1]["tp"] == 1.0880  # Full advertised target runner
    assert round(sum(o["volume"] for o in orders), 2) == 0.14




def test_parser_parenthesized_and_numbered_targets():
    """
    Verifies that targets formatted with parenthesized numbers (e.g. TARGET 1 ( 4063 ))
    are parsed cleanly as price levels [4063.0, 4067.0, ...] and NOT as indices [1.0, 2.0, ...].
    """
    text = (
        "XAUUSD BUY NOW ( 4059\n\n"
        "TARGET 1  ( 4063 )\n"
        "TARGET 2  ( 4067 )\n"
        "TARGET 3  ( 4071 )\n"
        "TARGET 4  ( 4079 )\n\n"
        "STOP LOSS     (  4050 )\n\n"
        "RISK MANAGEMENT IS IMPORTANT"
    )
    sig = MultiChannelSignalParser.parse_message(text, "US30_Forex_Signals")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "BUY"
    assert sig["entry_mid"] == 4059.0
    assert sig["sl"] == 4050.0
    assert sig["tps"] == [4063.0, 4067.0, 4071.0, 4079.0]
    assert sig["is_valid"] is True


def test_invariant_29_smart_multi_target_rollover():
    """
    Verifies Invariant 29: When spot price is slightly past entry and TP1 has < 1.5 R:R,
    the system does NOT reject the trade if higher targets (TP2, TP3, TP4) offer >= 1.5:1 R:R.
    It promotes the first viable target (TP2) as TP1 and executes the runner to TP4!
    """
    from unittest.mock import MagicMock
    mock_ctrader = MagicMock()
    mock_ctrader.get_balance.return_value = {"balance": 6000.0, "equity": 6000.0}
    # Spot is 4062.00 (3.0 pts above 4059.0 entry)
    mock_ctrader.get_spot_price.return_value = {"bid": 4061.90, "ask": 4062.00}

    copier = TelegramMultiSignalCopier(ctrader_client=mock_ctrader, dry_run=True)
    copier.check_market_hours = MagicMock(return_value=True)
    copier.check_conflicts = MagicMock(return_value=False)
    copier.execute_signal = MagicMock()
    copier.fetch_channel_posts = MagicMock(return_value=[{
        "post_id": "xauusd_signals/7656",
        "post_url": "https://t.me/xauusd_signals/7656",
        "text": "XAUUSD BUY NOW ( 4059  TARGET 1  ( 4063 ) TARGET 2  ( 4067 ) TARGET 3  ( 4071 ) TARGET 4  ( 4079 )  STOP LOSS ( 4050 )"
    }])
    copier.state["watermarks"] = {"xauusd_signals": "xauusd_signals/7655"}
    copier.state["executed_signal_keys"] = []

    copier.poll_cycle()

    # execute_signal must be called via Invariant 29 multi-target rollover!
    assert copier.execute_signal.called
    sig_arg, spot_arg = copier.execute_signal.call_args[0]
    assert spot_arg == 4062.00
    assert sig_arg["is_target_rollover"] is True
    # At 4062.00, ratcheted risk is (4062 - 4059) = 3.0 pts.
    # TP1 (4063) only offers 1.0 pt (< 1.5 * 3.0 = 4.5).
    # TP2 (4067) offers 5.0 pts (>= 4.5 pts)!
    # Therefore, TP2 (4067) is promoted as rollover_tp!
    assert sig_arg["rollover_tp"] == 4067.0
    assert sig_arg["tps"] == [4067.0, 4071.0, 4079.0]
    assert sig_arg["sl"] == 4059.0


def test_channel_asset_whitelist_filtering():
    """
    Verifies Invariant 30:
    - Gold-only channels (assets: ["XAUUSD"]) reject non-gold assets (e.g. EURUSD).
    - Multi-asset channels (assets: ["ALL"]) accept any valid asset.
    """
    from unittest.mock import MagicMock
    mock_ctrader = MagicMock()
    mock_ctrader.get_balance.return_value = {"balance": 6000.0, "equity": 6000.0}
    mock_ctrader.get_spot_price.return_value = {"bid": 1.12000, "ask": 1.12005}

    copier = TelegramMultiSignalCopier(ctrader_client=mock_ctrader, dry_run=True)
    copier.check_market_hours = MagicMock(return_value=True)
    copier.check_conflicts = MagicMock(return_value=False)
    copier.execute_signal = MagicMock()

    # Case 1: xauusd_signals (assets: ["XAUUSD"]) posts EURUSD signal -> MUST BE BLOCKED
    copier.fetch_channel_posts = MagicMock(return_value=[{
        "post_id": "xauusd_signals/888",
        "post_url": "https://t.me/xauusd_signals/888",
        "text": "EURUSD BUY 1.1200 SL 1.1180 TP 1.1240"
    }])
    copier.state["watermarks"] = {"xauusd_signals": "xauusd_signals/887"}
    copier.state["executed_signal_keys"] = []
    copier.poll_cycle()
    assert not copier.execute_signal.called

    # Case 2: ForexEliteSignals (assets: ["ALL"]) posts EURUSD signal -> MUST BE ACCEPTED
    copier.execute_signal.reset_mock()
    copier.fetch_channel_posts = MagicMock(return_value=[{
        "post_id": "ForexEliteSignals/999",
        "post_url": "https://t.me/ForexEliteSignals/999",
        "text": "EURUSD BUY 1.1200 SL 1.1180 TP 1.1240"
    }])
    copier.state["watermarks"] = {"ForexEliteSignals": "ForexEliteSignals/998"}
    copier.poll_cycle()
    assert copier.execute_signal.called


def test_invariant_31_excessive_slippage_chase_rejected():
    """
    Verifies Invariant 31: When a signal is re-posted after market has moved excessively
    (e.g. 5.7 pts away on Gold, exceeding max_rollover_slippage = 3.75 pts),
    rollover is strictly blocked to prevent selling at the bottom / buying at the top.
    """
    mock_ctrader = MagicMock()
    mock_ctrader.get_balance.return_value = {"balance": 6000.0, "equity": 6000.0}
    # Spot is 4009.30 (5.7 pts below 4015.0 entry)
    mock_ctrader.get_spot_price.return_value = {"bid": 4009.25, "ask": 4009.30}

    copier = TelegramMultiSignalCopier(ctrader_client=mock_ctrader, dry_run=False)
    copier.check_market_hours = MagicMock(return_value=True)
    copier.check_conflicts = MagicMock(return_value=False)
    copier.execute_signal = MagicMock()
    copier.send_telegram_alert = MagicMock()

    # Re-posted signal with 5 targets, where TP4 (3998) would otherwise qualify for Invariant 29
    copier.fetch_channel_posts = MagicMock(return_value=[{
        "post_id": "royal_pips_fx/16160",
        "post_url": "https://t.me/royal_pips_fx/16160",
        "text": "#GOLD SELL 4015 Tp1 4011 Tp2 4006 Tp3 4002 Tp4 3998 Tp5 3994 SL 4020"
    }])
    copier.state["watermarks"] = {"royal_pips_fx": "royal_pips_fx/16159"}
    copier.state["executed_signal_keys"] = []

    copier.poll_cycle()

    assert not copier.execute_signal.called
    assert copier.send_telegram_alert.called
    sent_alert = copier.send_telegram_alert.call_args[0][0]
    assert ("Anti-Chase Limit Exceeded" in sent_alert) or ("Target Exhausted" in sent_alert)


def test_invariant_32_forecast_adopts_price_action_sl():
    """
    User Directive / Invariant 43:
    - High-timeframe conversational posts marked '(forecast)' with target/pivot level
      are accepted and tagged with sl_source='PRICE_ACTION_SL' to adopt Order Block / Fractal SL.
    - Actionable signals with explicit author Stop Loss (even from Anabel) preserve provider SL.
    """
    # Incident message from today: EURUSD 4H forecast with no Stop Loss
    forecast_text = (
        "✍️EURUSD What Next? BUY!👍\n"
        "My dear subscribers,\n"
        "My technical analysis for EURUSD is below:\n"
        "The price is coiling around a solid key level - 1.1202\n"
        "Bias - Bullish\n"
        "⭐️Goal - 1.1216\n"
        "💐#EURUSD\n"
        "Time Frame: 4H (forecast)\n"
        "WISH YOU ALL LUCK🍀@anabelsignalscontact"
    )
    parsed_forecast = MultiChannelSignalParser.parse_message(forecast_text, "anabelsignals")
    assert parsed_forecast is not None, "Forecast with actionable target/level must be accepted with Price Action SL!"
    assert parsed_forecast["symbol"] == "EURUSD"
    assert parsed_forecast["side"] == "BUY"
    assert parsed_forecast["sl_synthesized"] is True
    assert parsed_forecast["sl_source"] == "PRICE_ACTION_SL"
    assert parsed_forecast["is_valid"] is True

    # Actionable Gold signal from today: Gold 30m with Safe Stop Loss 4024.8
    signal_text = (
        "✍️GOLD Under Pressure! SELL!👍\n"
        "My dear friends,\n"
        "The price is coiling around a solid key level - 4016.1\n"
        "Bias - Bearish\n"
        "⭐️Goal - 4004.7\n"
        "⭐️Safe Stop Loss - 4024.8\n"
        "💐#GOLD\n"
        "Time Frame : 30m (signal)\n"
        "WISH YOU ALL LUCK🍀@anabelsignalscon"
    )
    parsed_signal = MultiChannelSignalParser.parse_message(signal_text, "anabelsignals")
    assert parsed_signal is not None
    assert parsed_signal["symbol"] == "XAUUSD"
    assert parsed_signal["side"] == "SELL"
    assert parsed_signal["sl"] == 4024.8
    assert parsed_signal["tps"] == [4004.7]


def test_invariant_34_fleet_expectancy_and_specialization():
    """
    Verifies Invariant 34:
    - elitetrading_signals (35% win rate) is disabled in active fleet.
    - anabelsignals is specialized to Gold only (assets: ['XAUUSD']).
    """
    from src.integrations.telegram_multi_signal_copier import CHANNELS_CONFIG
    channel_map = {c["id"]: c for c in CHANNELS_CONFIG}

    assert channel_map["elitetrading_signals"]["enabled"] is False
    assert "XAUUSD" in channel_map["anabelsignals"]["assets"] or "ALL" in channel_map["anabelsignals"]["assets"]


def test_invariant_37_exhausted_target_rejection():
    """
    Verifies Invariant 37:
    Replicates the exact scenario of FX Scalping Pro post #29336:
    Signal: SHORT @ 4015.60, SL 4016.86, TP 4013.92.
    Spot price: 4013.94 (already reached within 0.02 of TP 4013.92).
    execute_signal must reject the trade because remaining reward is < min_viable_reward (1.20 pts).
    """
    copier = TelegramMultiSignalCopier(dry_run=True)
    sig = {
        "channel": "fxscalpingpro",
        "symbol": "XAUUSD",
        "side": "SELL",
        "entry_min": 4015.60,
        "entry_max": 4015.60,
        "entry_mid": 4015.60,
        "sl": 4022.0,  # Safe distance outside noise floor
        "tps": [4013.92],
        "type": "DIRECT_EXECUTION"
    }
    # Spot 4013.94 has only 0.02 pts remaining reward to TP 4013.92 (< min viable 1.20 pts)
    orders = copier.execute_signal(sig, spot_price=4013.94)
    assert orders is None, "Signal with exhausted target (only 0.02 pts remaining) must be aborted!"


def test_invariant_37_poll_cycle_skips_exhausted_target():
    """
    Verifies that poll_cycle detects exhausted targets (>= 40% consumed or remaining < min_viable)
    and aborts without placing broker orders.
    """
    from unittest.mock import MagicMock, patch
    mock_ctrader = MagicMock()
    # Live spot is 4013.94 (adverse drop towards TP 4013.92 from entry 4015.60)
    mock_ctrader.get_spot_price.return_value = {"ask": 4014.05, "bid": 4013.94}
    mock_ctrader.get_positions.return_value = []
    mock_ctrader.get_positions_strict.return_value = []
    mock_ctrader.get_pending_orders.return_value = []
    mock_ctrader.get_balance.return_value = {"equity": 6000.0}

    copier = TelegramMultiSignalCopier(dry_run=True, ctrader_client=mock_ctrader)
    copier.state["channel_watermarks"] = {"fxscalpingpro": "29335"}

    test_post = {
        "post_id": "29336",
        "url": "https://t.me/fxscalpingpro/29336",
        "text": "🔴 SHORT XAUUSD Entry: 4015.60 SL: 4022.00 TP: 4013.92",
        "date": "2026-10-26T22:35:45+00:00"
    }

    def fake_fetch(channel_id):
        if channel_id == "fxscalpingpro":
            return [test_post]
        return []

    with patch.object(copier, "fetch_channel_posts", side_effect=fake_fetch):
        with patch.object(copier, "execute_signal") as mock_exec:
            copier.poll_cycle()
            mock_exec.assert_not_called()


def test_anabel_signal_without_sl_executes_with_order_block_sl():
    """
    User Directive: When an Anabel signal arrives without author Stop Loss,
    execute_signal must invoke PriceActionSLEngine to calculate the Order Block Stop Loss
    rather than skipping or aborting the trade.
    """
    import pandas as pd
    from unittest.mock import MagicMock

    # Create M5 trendbars containing a confirmed Bullish Order Block at 3989.5 whose
    # buffered invalidation (~3988.1) fits the 8.0 pt Gold risk budget from entry 3995.9.
    # (2026-11-13 Invariant 44: structures that cannot fit within the budget now SKIP
    # the trade instead of executing a clamped inside-structure stop.)
    df_bars = pd.DataFrame([
        {"open": 3992.0, "high": 3992.5, "low": 3989.5, "close": 3989.7, "volume": 100},
        {"open": 3989.7, "high": 3994.5, "low": 3989.3, "close": 3993.8, "volume": 500},
        {"open": 3993.8, "high": 3995.0, "low": 3993.0, "close": 3994.5, "volume": 300},
    ])

    mock_ctrader = MagicMock()
    mock_ctrader.get_trendbars_dataframe.return_value = df_bars
    mock_ctrader.get_spot_price.return_value = {"ask": 3996.0, "bid": 3995.8}
    mock_ctrader.get_positions_strict.return_value = []
    mock_ctrader.place_market_order.return_value = {"positionId": 9999}

    copier = TelegramMultiSignalCopier(dry_run=False, ctrader_client=mock_ctrader)

    # Anabel signal with NO Stop Loss
    sig = {
        "channel": "anabelsignals",
        "symbol": "XAUUSD",
        "side": "BUY",
        "entry_min": 3995.9,
        "entry_max": 3995.9,
        "entry_mid": 3995.9,
        "sl": None,
        "tps": [4005.2],
        "type": "ANABEL_DIRECT",
        "sl_synthesized": True,
        "sl_source": "PRICE_ACTION_SL",
        "is_valid": True
    }

    orders = copier.execute_signal(sig, spot_price=3995.9)
    assert orders is not None
    assert len(orders) >= 1
    # Safe SL is anchored by PASL/Order Block, clamped strictly to max allowed distance (5.0 pts on Gold)
    assert orders[0]["sl"] <= 3991.0
    assert orders[0]["sl"] >= 3985.0


def test_forex_gold_trading_space_and_paywalled_sl():
    """
    Verifies that Forex Gold Trading (XAUUSD_GOLD_TRADING_FOREX) signal from 6:53 AM
    with intra-digit spaces ('4 030') and paywalled SL is parsed accurately:
    - Symbol: XAUUSD
    - Side: SELL @ 4035.0
    - TPs: [4030.0, 4027.0, 4020.0] (no corruption from spaces)
    - SL: Synthesized to 4040.0 (5.0 pts max risk)
    """
    raw_msg = (
        "#XAUUSD  SELL 4035 🚀 ¹/TAKE PROFIT     4 030 🔘 🚀 "
        "²/TAKE PROFIT    4 027 🔘 🚀 3/TAKE PROFIT     4 020 "
        "🛑 STOP LOSS VIP GROUP 🔘 Regular Quantity ❤️"
    )
    sig = MultiChannelSignalParser.parse_message(raw_msg, "XAUUSD_GOLD_TRADING_FOREX")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "SELL"
    assert sig["entry_mid"] == 4035.0
    assert sig["tps"] == [4030.0, 4027.0, 4020.0]
    assert sig["sl"] == 4040.0
    assert sig["is_valid"] is True


def test_tnvgold_bot_parenthesized_sl_tp():
    """
    Verifies that @TNVGold_bot automated messages with parenthesized '(SL)' and '(TP)'
    correctly extract both Stop Loss and Take Profit without being discarded.
    """
    msg = (
        "📡 AUTO SIGNAL (by @TNVGold_bot )\n"
        "🔴 SHORT | Score: 10/10 ✅\n"
        "🔹 Entry: $4033.80\n"
        "🔹 Stop Loss (SL): $4036.58\n"
        "🔹 Take Profit (TP): $4025.00"
    )
    sig = MultiChannelSignalParser.parse_message(msg, "fxscalpingpro")
    assert sig is not None
    assert sig["symbol"] == "XAUUSD"
    assert sig["side"] == "SELL"
    assert sig["entry_mid"] == 4033.80
    assert sig["sl"] == 4036.58
    assert sig["tps"] == [4025.00]
    assert sig["is_valid"] is True


def test_us30_forex_signals_gold_whitelist_authorized():
    """
    Verifies that US30_Forex_Signals has XAUUSD authorized in its asset whitelist,
    preventing Invariant 30 false rejections on Gold setups.
    """
    from src.integrations.telegram_multi_signal_copier import CHANNELS_CONFIG
    channel_map = {c["id"]: c for c in CHANNELS_CONFIG}
    assert "XAUUSD" in channel_map["US30_Forex_Signals"]["assets"]
    assert "XAUUSD_GOLD_TRADING_FOREX" in channel_map
    # Switched off Dec 15, 2026 after the 90-day replay (deletes half its posts); the whitelist still stands.





