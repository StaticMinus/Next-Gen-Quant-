"""
Regression tests for the Dec 15, 2026 audit of the Telegram signal copier.

Every case here comes from real evidence:
- Reply posts: t.me/s/us30_forex_signals post 9328 (a "TARGET 1 COMPLETE" reply that
  quotes the original signal) was parsed as the quoted signal, re-firing it late.
- JPY P&L: cloud logs of Nov 16 and Nov 17 recorded AUDJPY/GBPJPY losses of ~1,100 yen
  as -$1,078 and -$1,309, tripping the $150 daily-loss halt for 7-11 hours.
- Roster: US30_Forex_Signals posts crypto "invest $200 get $2,800" schemes; fx_signals
  re-posts top_tradingsignals word for word, doubling every position.
- Pending orders: "BUY STOP" / "BUY LIMIT" signals were filled at market immediately.
- Stale posts: nothing checked a post's age before trading it.
- Invented values: posts naming no instrument were assumed to be Gold or EURUSD.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from src.integrations.ctrader_mcp_client import CTraderMCPClient
from src.integrations.telegram_multi_signal_copier import (
    CHANNELS_CONFIG,
    MultiChannelSignalParser,
    TelegramMultiSignalCopier,
)

# Trimmed copy of the real t.me/s HTML for us30_forex_signals/9328 (emoji images removed).
REPLY_POST_HTML = """
<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="us30_forex_signals/9328">
<a class="tgme_widget_message_reply user-color-default" href="https://t.me/us30_forex_signals/9327">
<div class="tgme_widget_message_author accent_color"><span class="tgme_widget_message_author_name" dir="auto">US30 DOW JONES</span></div>
<div class="tgme_widget_message_text js-message_reply_text" dir="auto">GOLD&nbsp;BUY NOW&nbsp; 3693/3690 TP¹ 3698 TP² 3703 TP³ 3708 TP⁴ 3713 SL 3683 Use Proper Money Management</div>
</a>
<div class="tgme_widget_message_text js-message_text" dir="auto">XAUUSD BUY <br/><br/><br/>TARGET ¹ COMPLETE 50 PIPS DONE&nbsp;</div>
<div class="tgme_widget_message_footer compact js-message_footer"><time datetime="2026-12-15T05:01:14+00:00" class="time">05:01</time></div>
</div></div>
"""


def _copier_with_spot(bid, ask, dry_run=True):
    ctr = MagicMock()
    ctr.get_balance.return_value = {"balance": 6000.0, "equity": 6000.0}
    ctr.get_spot_price.return_value = {"bid": bid, "ask": ask}
    ctr.get_positions_strict.return_value = []
    ctr.get_positions.return_value = []
    ctr.get_closed_deals.return_value = []
    copier = TelegramMultiSignalCopier(ctrader_client=ctr, dry_run=dry_run)
    copier.check_market_hours = MagicMock(return_value=True)
    copier.check_conflicts = MagicMock(return_value=False)
    copier.execute_signal = MagicMock(return_value=[{"positionId": 1}])
    copier.state["executed_signal_keys"] = []
    return copier, ctr


def _feed(channel, *posts):
    """fetch_channel_posts stand-in that serves posts for one channel only."""
    return MagicMock(side_effect=lambda ch_id: list(posts) if ch_id == channel else [])


def _post(channel, pid, text, age_sec=5.0):
    return {
        "post_id": f"{channel}/{pid}",
        "post_url": f"https://t.me/{channel}/{pid}",
        "text": text,
        "published_ts": datetime.now(timezone.utc).timestamp() - age_sec,
    }


# ---------------------------------------------------------------- 1. Reply posts

def test_reply_post_yields_its_own_text_not_the_quoted_signal():
    copier = TelegramMultiSignalCopier(dry_run=True, ctrader_client=MagicMock())
    resp = MagicMock(status_code=200, text=REPLY_POST_HTML)
    copier.session.get = MagicMock(return_value=resp)

    posts = copier.fetch_channel_posts("us30_forex_signals")

    assert len(posts) == 1
    assert "TARGET" in posts[0]["text"]
    assert "3693" not in posts[0]["text"]
    assert posts[0]["reply_to_post_id"] == "9327"


def test_reply_result_update_is_not_parsed_as_a_new_signal():
    text = "XAUUSD BUY \n\n\nTARGET ¹ COMPLETE 50 PIPS DONE&nbsp;"
    sig = MultiChannelSignalParser.parse_message(text, "us30_forex_signals")
    assert sig is None or sig.get("is_valid") is False


# ---------------------------------------------------------------- 2. Quote-currency P&L

def _deals_client(symbol, sym_id, entry, exit_, side="BUY", lots=0.07, exit_extra=None, usd_rates=None):
    c = CTraderMCPClient(token="test", url="http://localhost")
    vol = int(round(lots * 100000 * 100))
    exit_deal = {"positionId": 77, "symbolId": sym_id, "tradeSide": "SELL" if side == "BUY" else "BUY",
                 "volume": vol, "executionPrice": exit_, "executionTimestamp": 2_000_000, "commission": -25}
    exit_deal.update(exit_extra or {})
    deals = [
        {"positionId": 77, "symbolId": sym_id, "tradeSide": side, "volume": vol,
         "executionPrice": entry, "executionTimestamp": 1_000_000, "commission": -25},
        exit_deal,
    ]
    c.call_tool = MagicMock(return_value={})
    c._parse_content_json = MagicMock(return_value={"deals": deals})
    rates = usd_rates or {}
    c.get_symbol_map = MagicMock(return_value={symbol: sym_id, **{k: 900 + i for i, k in enumerate(rates)}})
    c.get_symbol_digits = MagicMock(return_value=3 if "JPY" in symbol else 5)
    c.get_spot_price = MagicMock(side_effect=lambda s: {"bid": rates[s], "ask": rates[s]} if s in rates else None)
    return c


def test_audjpy_loss_is_reported_in_dollars_not_yen():
    # 0.07 lot AUDJPY, 15.5 pip loss = -1,085 yen gross; at USDJPY 155 that is about -$7.
    c = _deals_client("AUDJPY", 5, 100.000, 99.845, usd_rates={"USDJPY": 155.0})
    [deal] = c.get_closed_deals(days=1)
    assert -8.0 < deal["gross_pnl"] < -6.5
    assert deal["net_pnl"] > -10.0


def test_usd_base_pair_divides_by_its_own_exit_price():
    # 0.07 lot USDJPY, 20 pip gain = +1,400 yen at exit 157.0 -> about +$8.92.
    c = _deals_client("USDJPY", 4, 156.800, 157.000)
    [deal] = c.get_closed_deals(days=1)
    assert abs(deal["gross_pnl"] - 8.92) < 0.05


def test_broker_reported_gross_profit_wins_when_present():
    c = _deals_client("GBPJPY", 6, 200.000, 200.200, side="SELL",
                      exit_extra={"closePositionDetail": {"grossProfit": -893, "moneyDigits": 2}})
    [deal] = c.get_closed_deals(days=1)
    assert deal["gross_pnl"] == -8.93


def test_unconvertible_pnl_never_feeds_the_loss_guards():
    # No USDJPY quote available: the deal must not be counted as a giant dollar loss.
    # Callers sum these values, so an unconvertible deal is left out rather than returned as None.
    c = _deals_client("AUDJPY", 5, 100.000, 99.845)
    deals = c.get_closed_deals(days=1)
    assert all(d["net_pnl"] > -10.0 for d in deals)


# ---------------------------------------------------------------- 3. Channel roster

def test_scam_and_duplicate_channels_are_disabled():
    enabled = {c["id"] for c in CHANNELS_CONFIG if c["enabled"]}
    assert "US30_Forex_Signals" not in enabled   # crypto investment scam posts
    assert "fx_signals" not in enabled           # word-for-word copy of top_tradingsignals


# ---------------------------------------------------------------- 4. Pending orders

def test_parser_marks_stop_and_limit_order_types():
    stop = MultiChannelSignalParser.parse_message("XAUUSD BUY STOP 4177.4  SL:  4167.4 TP:  4197.4", "ssfgold")
    limit = MultiChannelSignalParser.parse_message("XAUUSD SELL LIMIT 4190.0 SL: 4200.0 TP: 4170.0", "ssfgold")
    market = MultiChannelSignalParser.parse_message("XAUUSD BUY 4179.76  SL:  4169.76 TP:  4199.76", "ssfgold")
    assert stop["order_type"] == "STOP"
    assert limit["order_type"] == "LIMIT"
    assert market["order_type"] == "MARKET"


def test_buy_stop_waits_for_its_trigger_then_executes():
    copier, ctr = _copier_with_spot(4169.8, 4170.0)
    copier.fetch_channel_posts = _feed("ssfgold", _post("ssfgold", 501, "XAUUSD BUY STOP 4177.4  SL:  4167.4 TP:  4197.4"))
    copier.state["watermarks"] = {"ssfgold": "ssfgold/500"}

    copier.poll_cycle()
    assert not copier.execute_signal.called, "BUY STOP must not fill below its 4177.4 trigger"
    assert len(copier.state["pending_signals"]) == 1

    ctr.get_spot_price.return_value = {"bid": 4177.5, "ask": 4177.7}
    copier._last_channel_poll = {}
    copier.poll_cycle()
    assert copier.execute_signal.called, "BUY STOP must execute once ask reaches the trigger"
    assert copier.state["pending_signals"] == []


def test_buy_limit_above_market_price_is_not_chased():
    copier, ctr = _copier_with_spot(4172.8, 4173.0)
    copier.fetch_channel_posts = _feed("ssfgold", _post("ssfgold", 601, "XAUUSD BUY LIMIT 4170.0 SL: 4160.0 TP: 4190.0"))
    copier.state["watermarks"] = {"ssfgold": "ssfgold/600"}

    copier.poll_cycle()
    assert not copier.execute_signal.called, "BUY LIMIT 4170 must not buy at 4173"

    ctr.get_spot_price.return_value = {"bid": 4169.6, "ask": 4169.8}
    copier._last_channel_poll = {}
    copier.poll_cycle()
    assert copier.execute_signal.called


def test_pending_signal_expires_and_is_dropped():
    copier, ctr = _copier_with_spot(4169.8, 4170.0)
    copier.state["pending_signals"] = [{
        "sig": {"channel": "ssfgold", "symbol": "XAUUSD", "side": "BUY", "order_type": "STOP",
                "entry_min": 4177.4, "entry_max": 4177.4, "entry_mid": 4177.4, "sl": 4167.4,
                "tps": [4197.4], "is_valid": True, "post_url": "https://t.me/ssfgold/1"},
        "expires_at": datetime.now(timezone.utc).timestamp() - 1,
    }]
    copier.fetch_channel_posts = MagicMock(return_value=[])
    ctr.get_spot_price.return_value = {"bid": 4178.0, "ask": 4178.2}
    copier.poll_cycle()
    assert not copier.execute_signal.called
    assert copier.state["pending_signals"] == []


# ---------------------------------------------------------------- 5. Stale posts

def test_signal_older_than_max_age_is_not_traded():
    copier, _ = _copier_with_spot(4179.6, 4179.8)
    copier.fetch_channel_posts = _feed("ssfgold", _post("ssfgold", 701, "XAUUSD BUY 4179.76  SL:  4169.76 TP:  4199.76", age_sec=20 * 60))
    copier.state["watermarks"] = {"ssfgold": "ssfgold/700"}
    copier.poll_cycle()
    assert not copier.execute_signal.called


def test_fresh_signal_is_still_traded():
    copier, _ = _copier_with_spot(4179.6, 4179.8)
    copier.fetch_channel_posts = _feed("ssfgold", _post("ssfgold", 801, "XAUUSD BUY 4179.76  SL:  4169.76 TP:  4199.76", age_sec=10))
    copier.state["watermarks"] = {"ssfgold": "ssfgold/800"}
    copier.poll_cycle()
    assert copier.execute_signal.called


# ---------------------------------------------------------------- 6. No invented instrument

def test_post_without_instrument_is_not_guessed_as_eurusd():
    sig = MultiChannelSignalParser.parse_message("BUY 1.0850\nSL: 1.0800\nTP: 1.0900", "top_tradingsignals")
    assert sig is None or sig.get("is_valid") is False


def test_post_without_instrument_is_not_guessed_as_gold_on_multi_asset_channel():
    sig = MultiChannelSignalParser.parse_message("BUY 3693\nSL: 3683\nTP: 3703", "top_tradingsignals")
    assert sig is None or sig.get("is_valid") is False


def test_gold_only_channel_may_omit_the_instrument():
    sig = MultiChannelSignalParser.parse_message("BUY 3693\nSL: 3683\nTP: 3703", "elite_pips_hunter")
    assert sig is not None and sig["symbol"] == "XAUUSD" and sig["is_valid"] is True


def test_anabel_post_without_any_entry_level_is_not_given_a_made_up_entry():
    text = "✍️#EURUSD Bias - Bullish\n⭐️Target - 1.1050\n⭐️Recommended Stop Loss - 1.0950"
    sig = MultiChannelSignalParser.parse_message(text, "anabelsignals")
    assert sig is None or sig.get("is_valid") is False


def test_stop_loss_number_is_never_used_as_the_entry():
    # Old fallback took the first number in the post as the entry: here that is the stop loss.
    text = "✍️ #EURJPY SELL\nSellers are dominating below supply zone.\nRecommended Stop Loss: 185.62"
    sig = MultiChannelSignalParser.parse_message(text, "anabelsignals")
    assert sig is None or sig.get("is_valid") is False


def test_fallback_parser_needs_an_entry_marker():
    from src.integrations.ai_signal_interpreter import AISignalInterpreter
    assert AISignalInterpreter.interpret_signal("GOLD SELL\nResult: 33 pips profit\nSL 3717", "x") is None
    sig = AISignalInterpreter.interpret_signal("GOLD SELL NOW 3708\nSL 3717\nTP 3698", "x")
    assert sig is not None and sig["entry_mid"] == 3708.0 and sig["sl"] == 3717.0


def test_anabel_pivot_point_is_read_as_the_entry_level():
    # Real post anabelsignals/10021: the price level is stated as a "pivot point".
    text = ("✍️GBPCAD My Opinion! SELL!\n👍My dear followers,\nThis is my opinion on the GBPCAD next move:\n"
            "The asset is approaching an important pivot point 1.8562\nBias - Bearish\n\n⭐️Goal - 1.8522\n💐#GBPCAD")
    sig = MultiChannelSignalParser.parse_message(text, "anabelsignals")
    assert sig is not None and sig["is_valid"] is True
    assert sig["symbol"] == "GBPCAD" and sig["side"] == "SELL"
    assert sig["entry_mid"] == 1.8562


def test_percent_discount_advert_is_not_a_price():
    # Real post forexgdpfree/2750.
    text = ("+2100 Points reached in EURJPY \n\n✅ Your power is in patience, not in frequently pressing buy/sell buttons. "
            "\n\n❌ 50% OFF 🎉 Now 85% BLACK FRIDAY OFFER for Forex Signals")
    sig = MultiChannelSignalParser.parse_message(text, "forexgdpfree")
    assert sig is None or sig.get("is_valid") is False


def test_trade_status_update_is_not_a_new_signal():
    # Real post ultreos_forex/10002.
    text = ("📊 XAUUSD UPDATE\n\nEntry: BUY 3665.07\nCurrent: 3735.56 (+704 pips)\n\n"
            "✅ TP1 3700.00 — HIT\n🎯 TP2 3750.00 — approaching (~144 pips away)\n🎯 TP3 3800.988 — still ahead")
    sig = MultiChannelSignalParser.parse_message(text, "ultreos_forex")
    assert sig is None or sig.get("is_valid") is False


def test_full_signal_posted_as_a_reply_is_still_a_signal():
    # Real post ultreos_forex/9993.
    sig = MultiChannelSignalParser.parse_message(
        "XAUUSD buy 4039 sl 3998.00 tp 4066.762 tp 4138.364 tp 4210.000 tp 4260.000", "ultreos_forex")
    assert sig is not None and sig["is_valid"] is True and sig["side"] == "BUY"


def test_price_after_toward_is_a_target_not_an_entry():
    # Real post prosignalsfxx/11625: 174.20 is where price may go, not where to enter.
    text = ("#EURJPY \nLOCAL LONG🚀\n\n✅EURJPY is reacting from a bullish order block in premium; a retest could "
            "support renewed displacement toward the overhead imbalance at 174.20.Time Frame 4H.\nLONG🚀")
    sig = MultiChannelSignalParser.parse_message(text, "prosignalsfxx")
    assert sig is None or sig.get("is_valid") is False or sig["entry_mid"] != 174.20


def test_discount_zone_wording_alone_does_not_hide_a_real_signal():
    sig = MultiChannelSignalParser.parse_message(
        "XAUUSD BUY 4179.76  SL:  4169.76 TP:  4199.76 (buying from the discount zone)", "ssfgold")
    assert sig is not None and sig["is_valid"] is True


# ---------------------------------------------------------------- 7. Instruments the copier cannot size
SILVER_POST = (  # Real post prosignalsfxx/11626; the advert footer names "Xauusd".
    "#SILVER \nFREE SIGNAL|SHORT🔥\n\n✅SILVER is rejecting a bearish order block in premium.\n———————————\n"
    "⭐️Entry: 46.22&#036;\n⭐️Stop Loss: 46.85&#036;\n⭐️Take Profit: 45.30&#036;\n⭐️Time Frame: 4H\n———————————\n"
    "SHORT🔥\n❗️WINNING VIP SIGNALS ❗️\n📈Grow your account with high quality Forex and Xauusd signals&#33; \n"
)


def test_silver_signal_is_never_traded_as_gold():
    sig = MultiChannelSignalParser.parse_message(SILVER_POST, "prosignalsfxx")
    assert sig is None or sig.get("symbol") != "XAUUSD"


def test_instrument_named_in_the_hashtag_wins_over_one_in_the_advert_footer():
    text = "#GBPCHF\nWILL GROW|LONG🚀\nEntry: 1.1125\nStop Loss: 1.1090\nTake Profit: 1.1180\n" \
           "📈Grow your account with high quality Forex and Xauusd signals"
    sig = MultiChannelSignalParser.parse_message(text, "prosignalsfxx")
    assert sig is not None and sig["symbol"] == "GBPCHF"


def test_order_for_an_instrument_without_a_known_lot_size_is_refused():
    # Anything not recognised used to be sized as forex (100,000 units per lot): 0.10 lot of oil
    # would have been 10,000 barrels on a $6,000 account.
    c = CTraderMCPClient(token="test", url="http://localhost")
    c._symbols_cache = {"USOIL": 41, "XAGUSD": 42}
    c.call_tool = MagicMock(return_value={})
    for sym in ("USOIL", "XAGUSD"):
        try:
            c.place_market_order(sym, "SELL", 0.10, stop_loss_price=80.0, bypass_concurrency_check=True)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{sym} order was not refused")
    c.call_tool.assert_not_called()


def test_html_codes_in_a_post_are_decoded():
    sig = MultiChannelSignalParser.parse_message("XAUUSD SELL&#32;4180\nSL&#58; 4190\nTP&#58; 4170", "ssfgold")
    assert sig is not None and sig["is_valid"] is True
    assert sig["entry_mid"] == 4180.0 and sig["sl"] == 4190.0


# ---------------------------------------------------------------- 8. Missing stop loss
def test_signal_without_a_stop_loss_gets_its_stop_from_price_action():
    sig = MultiChannelSignalParser.parse_message("XAUUSD BUY 4180\nTP 4195\nTP 4210", "ssfgold")
    assert sig["is_valid"] is True
    assert sig["sl_source"] == "PRICE_ACTION_SL"


# ---------------------------------------------------------------- 9. Edited posts
def test_post_edited_into_a_signal_is_traded():
    copier, _ = _copier_with_spot(4180.2, 4180.5)
    copier.state["watermarks"] = {"ssfgold": "ssfgold/99"}
    first = _post("ssfgold", 100, "XAUUSD BUY NOW", age_sec=60)
    copier.fetch_channel_posts = _feed("ssfgold", first)
    copier.poll_cycle()
    copier.execute_signal.assert_not_called()

    edited = dict(first, text="XAUUSD BUY 4180\nSL 4172\nTP 4190")
    copier.fetch_channel_posts = _feed("ssfgold", edited)
    copier._last_channel_poll.clear()
    copier.poll_cycle()
    copier.execute_signal.assert_called_once()


def test_edit_to_an_already_traded_post_alerts_instead_of_trading_twice():
    copier, _ = _copier_with_spot(4180.2, 4180.5, dry_run=False)
    copier.send_telegram_alert = MagicMock()
    copier.state["watermarks"] = {"ssfgold": "ssfgold/99"}
    first = _post("ssfgold", 100, "XAUUSD BUY 4180\nSL 4172\nTP 4190", age_sec=60)
    copier.fetch_channel_posts = _feed("ssfgold", first)
    copier.poll_cycle()
    assert copier.execute_signal.call_count == 1

    copier.send_telegram_alert.reset_mock()
    edited = dict(first, text="XAUUSD BUY 4180\nSL 4175\nTP 4195")
    copier.fetch_channel_posts = _feed("ssfgold", edited)
    copier._last_channel_poll.clear()
    copier.poll_cycle()
    assert copier.execute_signal.call_count == 1
    assert any("edited" in str(c.args[0]).lower() for c in copier.send_telegram_alert.call_args_list)


# ---------------------------------------------------------------- 10. Gap between cloud cycles
def test_post_from_a_long_gap_between_cycles_is_still_taken():
    copier, _ = _copier_with_spot(4180.2, 4180.5)
    copier.state["watermarks"] = {"ssfgold": "ssfgold/99"}
    copier.state["last_poll_ts"] = datetime.now(timezone.utc).timestamp() - 600  # previous cycle stopped 10 min ago
    copier._init_startup_gap()
    copier.fetch_channel_posts = _feed("ssfgold", _post("ssfgold", 100, "XAUUSD BUY 4180\nSL 4172\nTP 4190", age_sec=480))
    copier.poll_cycle()
    copier.execute_signal.assert_called_once()


def test_gap_allowance_never_exceeds_fifteen_minutes():
    copier, _ = _copier_with_spot(4180.2, 4180.5)
    copier.state["watermarks"] = {"ssfgold": "ssfgold/99"}
    copier.state["last_poll_ts"] = datetime.now(timezone.utc).timestamp() - 7200
    copier._init_startup_gap()
    copier.fetch_channel_posts = _feed("ssfgold", _post("ssfgold", 100, "XAUUSD BUY 4180\nSL 4172\nTP 4190", age_sec=1200))
    copier.poll_cycle()
    copier.execute_signal.assert_not_called()


# ---------------------------------------------------------------- 11. Targets written in pips
def test_targets_written_in_pips_are_converted_from_the_entry():
    # Real post DailyForexSignals (Sep 17): "50 pips" on gold is 5.0 points, not a shorthand price of 4350.
    text = "XAUUSD SELL\n4307-4312\n\nCheckPoint : 50PiPs - 100PiPS- 500pips\n\n▫️SL : 4315"
    sig = MultiChannelSignalParser.parse_message(text, "DailyForexSignals")
    assert sig is not None and sig["is_valid"] is True
    # The author counts pips from the first price of the zone (4307), not its middle.
    assert sig["tps"] == [4302.0, 4297.0, 4257.0]
    assert not sig.get("tps_synthesized")


def test_take_profit_in_pips_is_not_read_as_a_shorthand_price():
    text = "XAUUSD BUY\n4301 - 4296\n\nTakeprofit : 50PiPs - 100PiPS- 500pips\n\n▫️SL : 4291"
    sig = MultiChannelSignalParser.parse_message(text, "DailyForexSignals")
    assert sig["tps"][0] == 4306.0


# ---------------------------------------------------------------- 12. Channel shortlist
def test_copier_follows_only_the_dec15_shortlist():
    # The shortlist approved on Dec 15 after replaying every signal from Sep 16 to Dec 15 on broker prices,
    # less DailyForexSignals, which lost -0.12R per trade once its targets and stops were read as written.
    from src.integrations.telegram_multi_signal_copier import CHANNELS_CONFIG
    enabled = {c["id"] for c in CHANNELS_CONFIG if c["enabled"]}
    assert enabled == {"prosignalsfxx", "ssfgold"}


def test_numbered_checkpoint_lines_in_pips_are_converted():
    # Real post DailyForexSignals/1855 (Oct): one "CheckPoint N | xxPiPS" line per target.
    text = ("XAUUSD Sell | 4083 - 4087\n\n\U0001f600CheckPoint 1 |  50PiPS\n\U0001f600CheckPoint 2 | 100PiPS\n"
            "\U0001f600CheckPoint 3 | 500PiPS\n\n SL : 4093\n\nRisk Smart, Manage Your Capital \u2699\ufe0f")
    sig = MultiChannelSignalParser.parse_message(text, "DailyForexSignals")
    assert sig["tps"] == [4078.0, 4073.0, 4033.0]


def test_tp_index_lines_in_pips_are_converted_for_sells_and_buys():
    # Real posts DailyForexSignals/2494 and /2514 (Nov-Dec): "TP 1 40PIPS". Before: TPs 3840 and 3100.
    sell = MultiChannelSignalParser.parse_message(
        "GOLD SELL NOW 3853 -3859\n\n\u27a1\ufe0fTP 1 40PIPS \n\u27a1\ufe0fTP 2 70PIPS \n\u27a1\ufe0fTP 3 100 PIPS\n\n"
        "\U0001f4b8 sl brekout 3863", "DailyForexSignals")
    buy = MultiChannelSignalParser.parse_message(
        "GOLD BUY NOW 3869 - 3860\n\n\u27a1\ufe0fTP 1 40PIPS \n\u27a1\ufe0fTP 2 70PIPS \n\u27a1\ufe0fTP 3 100 PIPS\n\n"
        "\U0001f4b8sl breakout 3859\n\nManage your margin", "DailyForexSignals")
    assert sell["tps"] == [3849.0, 3846.0, 3843.0]
    assert buy["tps"] == [3873.0, 3876.0, 3879.0]


def test_tp1_tp2_written_in_pips_are_converted():
    sig = MultiChannelSignalParser.parse_message("XAUUSD BUY 4300\nSL 4290\nTP1: 50 pips\nTP2: 100 pips", "prosignalsfxx")
    assert sig["tps"] == [4305.0, 4310.0]


def test_a_promo_line_in_pips_does_not_replace_written_price_targets():
    text = "XAUUSD BUY 4300\nTP1 4305\nTP2 4310\nSL 4290\nOur target: 500 pips this week"
    sig = MultiChannelSignalParser.parse_message(text, "DailyForexSignals")
    assert sig["tps"] == [4305.0, 4310.0]


def test_parked_order_from_a_channel_no_longer_followed_is_dropped():
    # Orders parked by the old cycle are restored from the Actions cache; a switched-off channel must not trade.
    copier, ctr = _copier_with_spot(4178.0, 4178.2)
    copier.state["pending_signals"] = [{
        "key": "XAUUSD_BUY_4177.4_anabelsignals", "channel": "anabelsignals",
        "sig": {"channel": "anabelsignals", "symbol": "XAUUSD", "side": "BUY", "order_type": "STOP",
                "entry_min": 4177.4, "entry_max": 4177.4, "entry_mid": 4177.4, "sl": 4167.4,
                "tps": [4197.4], "is_valid": True, "post_url": "https://t.me/anabelsignals/1"},
        "expires_at": datetime.now(timezone.utc).timestamp() + 3600,
    }]
    copier.process_pending_signals()
    assert not copier.execute_signal.called
    assert copier.state["pending_signals"] == []


def test_pip_targets_count_from_the_price_written_first_even_in_a_typo_zone():
    # Real post DailyForexSignals/1850: "4122 - 4217" is a typo for a zone at 4122; the author later
    # reported "+60 pips" from there. Measured from 4217 the targets were 100 points off.
    text = "XAUUSD Buy | 4122 - 4217\n\nCheckPoint 1 |  50PiPS\nCheckPoint 2 | 100PiPS\nCheckPoint 3 | 500PiPS\n\n SL : 4112"
    sig = MultiChannelSignalParser.parse_message(text, "DailyForexSignals")
    assert sig["tps"] == [4127.0, 4132.0, 4172.0]


def test_a_pips_line_with_trailing_words_is_not_a_target():
    text = "XAUUSD BUY 4300\nTP1 4305\nTP2 4310\nSL 4290\nTarget: 500 pips this week"
    sig = MultiChannelSignalParser.parse_message(text, "DailyForexSignals")
    assert sig["tps"] == [4305.0, 4310.0]


def test_two_labelled_pip_targets_on_one_line_are_both_read():
    sig = MultiChannelSignalParser.parse_message("XAUUSD BUY 4300\nSL 4290\nTP1: 50 pips, TP2: 100 pips", "prosignalsfxx")
    assert sig["tps"] == [4305.0, 4310.0]


def test_sl_breakout_is_read_as_the_authors_stop():
    # Real post DailyForexSignals/2514: the stop was ignored and a synthetic one used instead.
    text = ("GOLD BUY NOW 3869 - 3860\n\n➡️TP 1 40PIPS \n➡️TP 2 70PIPS \n➡️TP 3 100 PIPS\n\n"
            "\U0001f4b8sl breakout 3859\n\nManage your margin")
    sig = MultiChannelSignalParser.parse_message(text, "DailyForexSignals")
    assert sig["sl"] == 3859.0
    assert sig.get("sl_source") != "PRICE_ACTION_SL"
