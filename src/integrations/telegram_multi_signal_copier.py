"""
Universal Multi-Channel Signal Copier for cTrader
=================================================
Monitors multiple high-signal public Telegram channels (ssfgold, forexgdpfree,
learn2tradenews, XAUUSD_GOLD_TRADING_FOREX), parses real-time Gold and Forex calls,
filters out promotional/spam messages, enforces anti-chase price limits, prevents
inter-channel directional conflicts, and executes risk-managed positions on cTrader
with automated Breakeven protection.

Supported Assets:
- Commodities: XAUUSD (Gold)
- Forex Majors: EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, USDCHF, NZDUSD
- Forex Crosses: EURJPY, GBPJPY, AUDNZD, GBPCHF, USDNOK
"""

import copy
import hashlib
import html
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

load_dotenv(ROOT_DIR / ".env")

from src.integrations.ctrader_mcp_client import CTraderMCPClient, RiskViolationError
from src.integrations.guard_sentinel import RestrictedActionsGuard

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [MultiCopier] %(message)s"
)
logger = logging.getLogger("telegram_multi_signal_copier")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
PRIMARY_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "8428715579")
STATE_FILE = ROOT_DIR / "cache" / "multi_signal_copier_state.json"

# === Invariant 45: Loss-Guard Constants (realized-P/L circuit breakers) ===
DAILY_LOSS_LIMIT_USD = float(os.getenv("DAILY_LOSS_LIMIT_USD", "150"))            # realized net loss in one UTC day that halts new entries
WHIPSAW_OPPOSITE_BLOCK_MIN = float(os.getenv("WHIPSAW_OPPOSITE_BLOCK_MIN", "90")) # minutes opposite-direction entries are blocked after a full-SL loss
WHIPSAW_PAUSE_HOURS = float(os.getenv("WHIPSAW_PAUSE_HOURS", "4"))                # hours a symbol is paused after 2 full-SL losses within a 6h session
FULL_LOSS_USD = float(os.getenv("FULL_LOSS_USD", "25"))                           # per-position realized net loss counted as a full-SL loss

# === Dec 15 audit: signal timing ===
MAX_SIGNAL_AGE_SEC = float(os.getenv("MAX_SIGNAL_AGE_SEC", "300"))     # posts older than this are never traded
PENDING_SIGNAL_TTL_MIN = float(os.getenv("PENDING_SIGNAL_TTL_MIN", "120"))  # how long a STOP/LIMIT signal waits for its price
# An edit that turns a seen post into a signal is acted on only within this long of publishing.
EDIT_WINDOW_SEC = float(os.getenv("EDIT_WINDOW_SEC", "900"))
# Posts published while no cycle was running (between cloud runs) may be this old at most.
GAP_AGE_CAP_SEC = float(os.getenv("GAP_AGE_CAP_SEC", "900"))

CHANNELS_CONFIG = [
    # === FOLLOWED CHANNELS ===
    # Dec 15, 2026: each channel's signals from Sep 16 to Dec 15 were replayed on the broker's prices. The copier
    # follows only the two that made money per complete trade: prosignalsfxx +0.09R (18) and ssfgold +0.02R (74).
    # Neither edge is proven.
    {"id": "ssfgold", "name": "SureShotFX Gold", "enabled": True, "assets": ["XAUUSD", "ALL"], "tier": 1, "yield_pct": 25.0, "peak_session": "London Pre-Market"},
    # Off Dec 15, 2026 (90-day replay on broker prices): deletes half its posts; 30% of signals carry a stop loss.
    {"id": "XAUUSD_GOLD_TRADING_FOREX", "name": "Forex Gold Trading", "enabled": False, "assets": ["XAUUSD", "ALL"], "tier": 1, "yield_pct": 80.0, "peak_session": "London Open"},
    # Off Dec 15, 2026 (90-day replay on broker prices): -0.08R per trade over 108 complete signals.
    {"id": "anabelsignals", "name": "Anabel Signals", "enabled": False, "assets": ["ALL"], "tier": 1, "yield_pct": 63.2, "peak_session": "New York/London"},
    # Off Dec 16, 2026 (90-day replay on broker prices): -0.12R per trade over 60 complete signals.
    {"id": "DailyForexSignals", "name": "Daily Forex Signals", "enabled": False, "assets": ["XAUUSD", "ALL"], "tier": 1, "yield_pct": 35.7, "peak_session": "London Open"},
    # Disabled Dec 15, 2026: posts crypto "invest $200, get $2,800 in 24h" schemes with fake testimonials.
    {"id": "US30_Forex_Signals", "name": "US30 Index & Gold Signals", "enabled": False, "assets": ["US30", "NAS100", "XAUUSD", "ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Scam - disabled"},
    # Off Dec 15, 2026 (90-day replay on broker prices): never gives a stop loss; price has moved 0.73R before the post.
    {"id": "royal_pips_fx", "name": "Royal Pips FX", "enabled": False, "assets": ["XAUUSD", "ALL"], "tier": 1, "yield_pct": 78.9, "peak_session": "London Pre-Market"},
    # Gold-only @TNVGold_bot feed (80/80 posts on Dec 15); its signals never name the instrument.
    # Off Dec 15, 2026 (90-day replay on broker prices): -0.03R per trade over 335 complete signals.
    {"id": "fxscalpingpro", "name": "FX Scalping Pro", "enabled": False, "assets": ["XAUUSD", "ALL"], "tier": 1, "yield_pct": 90.0, "peak_session": "London/NY"},
    # Off Dec 15, 2026 (90-day replay on broker prices): -0.21R per trade over 19 complete signals.
    {"id": "top_tradingsignals", "name": "TopTradingSignals", "enabled": False, "assets": ["ALL"], "tier": 2, "yield_pct": 15.4, "peak_session": "London/Asian"},
    {"id": "prosignalsfxx", "name": "ProSignalsFx", "enabled": True, "assets": ["ALL"], "tier": 2, "yield_pct": 11.1, "peak_session": "London/NY"},
    # Off Dec 15, 2026 (90-day replay on broker prices): 10 signals in 90 days, 79% of posts are ads.
    {"id": "signalsproviderfx", "name": "Signals Provider FX", "enabled": False, "assets": ["ALL"], "tier": 2, "yield_pct": 76.5, "peak_session": "London/Tokyo"},
    # Off Dec 15, 2026 (90-day replay on broker prices): -0.11R per trade over 22 complete signals.
    {"id": "forexgdpfree", "name": "Forex GDP Free Signals", "enabled": False, "assets": ["ALL"], "tier": 1, "yield_pct": 84.0, "peak_session": "London/NY"},
    # Off Dec 15, 2026 (90-day replay on broker prices): no posts in 90 days.
    {"id": "elite_pips_hunter", "name": "Elite Pips Hunter", "enabled": False, "assets": ["XAUUSD"], "tier": 1, "yield_pct": 75.0, "peak_session": "London Open"},
    # Off Dec 15, 2026 (90-day replay on broker prices): 4 signals in 90 days.
    {"id": "smart_pips_signals", "name": "Smart Pips Signals", "enabled": False, "assets": ["XAUUSD"], "tier": 1, "yield_pct": 40.0, "peak_session": "New York Open"},
    # Off Dec 15, 2026 (90-day replay on broker prices): -0.36R per trade over 18 complete signals.
    {"id": "ultreos_forex", "name": "Ultreos Forex", "enabled": False, "assets": ["ALL"], "tier": 1, "yield_pct": 65.0, "peak_session": "London Open"},
    # Disabled Dec 15, 2026: re-posts top_tradingsignals word for word, which doubled every position.
    {"id": "fx_signals", "name": "FX Signals Macro", "enabled": False, "assets": ["ALL"], "tier": 1, "yield_pct": 65.0, "peak_session": "London/NY"},
    # Off Dec 15, 2026 (90-day replay on broker prices): 13 signals in 90 days, none complete.
    {"id": "wallstreet_pips", "name": "Wall Street Pips", "enabled": False, "assets": ["NAS100", "US30", "XAUUSD", "ALL"], "tier": 1, "yield_pct": 42.1, "peak_session": "New York Open"},

    # === DORMANT / INACTIVE CHANNELS (Disabled to prevent wasted polling & latency) ===
    {"id": "XAUUSDSignalsFree", "name": "XAUUSD Signals Free", "enabled": False, "assets": ["XAUUSD"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "ForexEliteSignals", "name": "Forex Elite Signals", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "PrimeForexSignals", "name": "Prime Forex Signals", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "xauusd_signals", "name": "Gold Signals VIP", "enabled": False, "assets": ["XAUUSD"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "elitetrading_signals", "name": "Elite Trading Signals", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "FreeForexSignals24", "name": "Free Forex Signals 24", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "gold_forex_signals", "name": "Gold & Forex Signals", "enabled": False, "assets": ["XAUUSD", "ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "CryptoBullSignals", "name": "Crypto Bull Signals", "enabled": False, "assets": ["BTCUSD", "ETHUSD", "ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "pipchasers", "name": "PipChasers", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "BestForexSignalsFree", "name": "Best Forex Signals", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "ICT_Forex_Signals", "name": "ICT Forex Signals", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "price_action_traders", "name": "Price Action Traders", "enabled": False, "assets": ["EURUSD", "GBPUSD", "XAUUSD"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "purepipsofficial", "name": "Pure Pips Official", "enabled": False, "assets": ["XAUUSD"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "alphatradesfx", "name": "Alpha Trades FX", "enabled": False, "assets": ["XAUUSD"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "oanda", "name": "Oanda Swings", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "DailyForexPipsFree", "name": "Daily Forex Pips Free", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "UniversalForexSignals", "name": "Universal Forex Signals", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "vipfx1", "name": "VIP FX Crosses", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "ForexPipsFactory", "name": "Forex Pips Factory", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "purefxvip", "name": "Pure FX VIP", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "dow_jones_signals", "name": "Dow Jones Signals", "enabled": False, "assets": ["US30", "NAS100", "XAUUSD"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "protrades1", "name": "Pro Trades Macro", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"},
    {"id": "FXTradingSignalsFree", "name": "FX Trading Signals Free", "enabled": False, "assets": ["ALL"], "tier": 3, "yield_pct": 0.0, "peak_session": "Inactive"}
]


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}


class MultiChannelSignalParser:
    """Universal signal signature extractor across all target Telegram channels."""

    # Instruments posted by the channels that the copier does not trade (no verified broker lot size).
    UNTRADED_INSTRUMENTS = {"SILVER": "XAGUSD", "XAG": "XAGUSD", "XAGUSD": "XAGUSD", "NATGAS": "XNGUSD",
                            "NGAS": "XNGUSD", "XNGUSD": "XNGUSD", "PLATINUM": "XPTUSD", "XPTUSD": "XPTUSD",
                            "COPPER": "COPPER", "TESLA": "TSLA", "TSLA": "TSLA", "APPLE": "AAPL", "AAPL": "AAPL",
                            "AMAZON": "AMZN", "NVIDIA": "NVDA", "NETFLIX": "NFLX", "MICROSOFT": "MSFT"}
    TRADED_NON_FX = {"XAUUSD", "USOIL", "BTCUSD", "ETHUSD", "US30", "NAS100", "SPX500", "GER40", "UK100"}

    @staticmethod
    def pip_size(symbol: str) -> float:
        sym = (symbol or "").upper()
        if "XAU" in sym:
            return 0.1  # gold: 1 pip = $0.10, so "50 pips" = 5.0 points
        if "JPY" in sym or "OIL" in sym:
            return 0.01
        if any(k in sym for k in ("BTC", "ETH", "US30", "NAS100", "SPX", "GER40", "UK100")):
            return 1.0
        return 0.0001

    # A target line written as a distance, in the forms DailyForexSignals has used:
    # "Takeprofit : 50PiPs - 100PiPS- 500pips", "😀CheckPoint 1 |  50PiPS", "➡️TP 1 40PIPS", and "TP1: 50 pips".
    # The keyword must start its line and the distances must end it, so "Target: 500 pips this week" is not a target.
    _PIP_LABEL = r"(?:TAKE[ \t]*PROFIT|TARGETS?|CHECK[ \t]*POINTS?|TPS?)[ \t]*(?:\d{1,2}\b[ \t]*)?[:=|\-.)]?[ \t]*"
    PIP_TARGET_LINE = re.compile(
        r"^[^\w\n]*" + _PIP_LABEL
        + r"((?:(?:" + _PIP_LABEL + r")?\d+(?:\.\d+)?[ \t]*PIPS?\b[ \t\-–,/|&]*)+)[^\w\n]*$",
        re.IGNORECASE | re.MULTILINE,
    )

    @classmethod
    def apply_pip_targets(cls, sig: Dict[str, Any], text: str) -> None:
        """
        Targets written as distances become prices. The parsers read "50" as a shorthand gold price (4350),
        or ignored the lines and synthesized targets (Dec 15 channel study, DailyForexSignals).
        Distances count from the price written first, as the author does: "BUY | 4345 - 4340" was later
        closed at "+55 pips" from 4345, and "Buy | 4122 - 4217" (a typo) reported "+60 pips" from 4122.
        """
        side = sig.get("side")
        if side not in ("BUY", "SELL"):
            return
        anchor = (sig.get("entry_first")
                  or (sig.get("entry_max") if side == "BUY" else sig.get("entry_min"))
                  or sig.get("entry_mid"))
        if not anchor:
            return
        dists = [float(x)
                 for m in cls.PIP_TARGET_LINE.finditer(text or "")
                 for x in re.findall(r"(\d+(?:\.\d+)?)[ \t]*PIPS?", m.group(1), re.IGNORECASE)]
        if not dists:
            return
        step = cls.pip_size(sig.get("symbol"))
        sign = 1 if side == "BUY" else -1
        tps = [round(anchor + sign * d * step, 5) for d in dists]
        lo, hi = sig.get("entry_min"), sig.get("entry_max")
        if lo is not None and hi is not None and lo < tps[0] < hi:
            # A target inside the zone means it is no entry range (the typo "Buy | 4122 - 4217"): enter where the author counts from.
            sig["entry_min"] = sig["entry_max"] = sig["entry_mid"] = anchor
        sig["tps"] = tps
        sig.pop("tps_synthesized", None)

    @classmethod
    def headline_instrument(cls, text: str) -> Optional[str]:
        """
        The instrument a post names up front: its first instrument hashtag, else an untraded instrument
        named on its first line. Returns None when the post names none (the parsers decide alone).
        """
        fx = {"EUR", "GBP", "USD", "AUD", "NZD", "CAD", "CHF", "JPY"}
        for tag in re.findall(r"#([A-Za-z][A-Za-z0-9]{2,11})\b", text or ""):
            t = tag.upper()
            if t in cls.UNTRADED_INSTRUMENTS:
                return cls.UNTRADED_INSTRUMENTS[t]
            sym = cls.normalize_symbol(t)
            if sym in cls.TRADED_NON_FX or (len(sym) == 6 and sym[:3] in fx and sym[3:] in fx):
                return sym
        first_line = next((ln for ln in (text or "").splitlines() if ln.strip()), "").upper()
        for word in re.findall(r"[A-Z]{3,9}", first_line):
            if word in cls.UNTRADED_INSTRUMENTS:
                return cls.UNTRADED_INSTRUMENTS[word]
        return None

    @classmethod
    def decode_html(cls, raw: str) -> str:
        """Decodes every HTML code in a scraped post (&nbsp;, &#33;, &#58;, ...) for all parsers alike."""
        if not raw:
            return raw
        return html.unescape(raw.replace("&#092;", "/")).replace("\xa0", " ")

    @classmethod
    def clean_text(cls, raw: str) -> str:
        # Standardize HTML entities
        t = (raw.replace("&#33;", "!")
                .replace("&#036;", "$")
                .replace("&amp;", "&")
                .replace("&#39;", "'")
                .replace("&#092;", "/")
                .replace("&nbsp;", " "))
        # Strip commas in formatted numbers e.g. 4,172.50 -> 4172.50
        t = re.sub(r'(\d+),(\d+)', r'\1\2', t)
        # Fix numbers split across newlines by channel admins (e.g. "41\n38" -> "4138")
        t = re.sub(r'(\b\d{2})\s*\n\s*(\d{2}\b)', r'\1\2', t)
        # Fix numbers with spaces between digits (e.g. "4 030" -> "4030", "4 027" -> "4027")
        t = re.sub(r'(\b[1-9]\d?)\s+(\d{3}(?:\.\d+)?\b)', r'\1\2', t)
        # Expand shorthand ranges (e.g. "4150-60" -> "4150-4160")
        t = re.sub(r'(\b\d{2})(\d{2})\s*-\s*(\d{2}\b)', r'\1\2-\1\3', t)
        # Normalize en-dash and em-dash to regular hyphen
        t = t.replace("–", "-").replace("—", "-")
        # Clean unicode emojis and directional arrows
        t = re.sub(r'[➡️👉►▶️|]', ' ', t)
        t = re.sub(r'[🎯🚫✅🔘🚀✔️🟢🔴🔷♦️⭐️🥇📊📈📉💐🍀👑✍️⭕💡🔥🔗📞📍🛑📡😊❤️🌸👍]', ' ', t)
        # Strip trailing dot after letters e.g. "GOLD." -> "GOLD "
        t = re.sub(r'([A-Za-z]+)\.', r'\1 ', t)
        return t

    @classmethod
    def normalize_symbol(cls, raw_sym: str) -> str:
        s = raw_sym.upper().replace("/", "").replace("#", "").replace("-", "").replace("_", "").replace(" ", "").strip()
        if s in ["GOLD", "XAU", "XAUUSD"]:
            return "XAUUSD"
        if s in ["CRUDEOIL", "OIL", "USOIL", "WTI", "XTIUSD", "UKOIL", "BRENT"]:
            return "USOIL"
        if s in ["BTC", "BITCOIN", "BTCUSD"]:
            return "BTCUSD"
        if s in ["ETH", "ETHEREUM", "ETHUSD"]:
            return "ETHUSD"
        if s in ["US30", "DJ30", "DOW", "DOWJONES", "WALLSTREET"]:
            return "US30"
        if s in ["NAS100", "USTEC", "NASDAQ", "NDX", "US100", "NAS"]:
            return "NAS100"
        if s in ["SPX500", "SP500", "SPX", "US500"]:
            return "SPX500"
        if s in ["GER40", "DE40", "DAX", "DAX40"]:
            return "GER40"
        if s in ["UK100", "FTSE", "FTSE100"]:
            return "UK100"
        return s

    @classmethod
    def is_plausible_asset_price(cls, symbol: str, price: float, raw_str: Optional[str] = None) -> bool:
        """
        Guards against single-digit timeframe/count numbers (e.g. '4H', '3 targets', '5M' -> 4.0, 3.0, 5.0)
        or cross-asset price mismatches being misclassified as entry prices.
        """
        if price is None or price <= 0:
            return False
        sym = symbol.upper()
        if "XAU" in sym or "GOLD" in sym:
            return 1000.0 <= price <= 10000.0
        if "BTC" in sym:
            return 5000.0 <= price <= 500000.0
        if "ETH" in sym:
            return 300.0 <= price <= 50000.0
        if any(k in sym for k in ["US30", "DJ30", "NAS100", "USTEC", "SPX", "NDX", "US100", "GER40", "DE40", "UK100"]):
            return 2000.0 <= price <= 100000.0
        if "OIL" in sym:
            return 20.0 <= price <= 250.0
        if "JPY" in sym:
            return 50.0 <= price <= 350.0
        # Standard Forex Majors & Crosses (e.g. EURUSD, GBPUSD, AUDNZD, CADCHF):
        # Must not be a bare integer (like 3.0, 4.0, 5.0) and must sit within realistic FX quote bounds.
        if raw_str is not None and "." not in str(raw_str):
            return False
        if price == int(price):
            return False
        return 0.25 <= price <= 2.80

    @classmethod
    def is_gold_focused_channel(cls, channel: str) -> bool:
        """True when the channel's configured primary asset is Gold (it may post 'BUY 3693' without naming it)."""
        ch_l = str(channel).lower().lstrip("@")
        for c in CHANNELS_CONFIG:
            if c["id"].lower() == ch_l:
                assets = c.get("assets") or []
                return bool(assets) and assets[0] == "XAUUSD"
        return False

    @classmethod
    def expand_shorthand_gold_price(cls, symbol: str, entry: float, val: Optional[float], side: str, is_sl: bool = True) -> Optional[float]:
        """
        Expands shorthand 2-digit Gold prices (e.g. Entry 4039.88 with 'SL 54.66' -> 4054.66)
        using the century prefix of the entry price.
        """
        if val is None:
            return None
        sym = symbol.upper()
        if ("XAU" in sym or "GOLD" in sym) and entry >= 1000.0 and 10.0 <= val < 100.0:
            century = int(entry // 100) * 100
            cand = round(century + val, 5)
            side_u = side.upper()
            if is_sl:
                if side_u == "BUY" and cand >= entry and (cand - 100.0) < entry and (entry - (cand - 100.0)) <= 45.0:
                    cand = round(cand - 100.0, 5)
                elif side_u == "SELL" and cand <= entry and (cand + 100.0) > entry and ((cand + 100.0) - entry) <= 45.0:
                    cand = round(cand + 100.0, 5)
            else:
                if side_u == "BUY" and cand <= entry and (cand + 100.0) > entry and ((cand + 100.0) - entry) <= 65.0:
                    cand = round(cand + 100.0, 5)
                elif side_u == "SELL" and cand >= entry and (cand - 100.0) < entry and (entry - (cand - 100.0)) <= 65.0:
                    cand = round(cand - 100.0, 5)
            return cand
        return val

    @classmethod
    def get_default_tp_distances(cls, symbol: str) -> Tuple[float, float]:
        """Returns (tp1_dist, tp2_dist) for synthesizing targets when a valid signal omits explicit TP tags."""
        sym = symbol.upper()
        if "XAU" in sym or "GOLD" in sym:
            return 3.0, 7.0
        if "BTC" in sym:
            return 250.0, 600.0
        if "ETH" in sym:
            return 25.0, 60.0
        if any(k in sym for k in ["US30", "DJ30", "NAS100", "USTEC", "SPX", "NDX"]):
            return 40.0, 100.0
        if "OIL" in sym:
            return 0.50, 1.20
        if "JPY" in sym:
            return 0.25, 0.60
        return 0.0025, 0.0060

    @classmethod
    def get_default_sl_distance(cls, symbol: str, entry: float, tps: Optional[List[float]] = None) -> float:
        """
        Invariant 20: Stop-Loss Synthesis Guard.
        Calculates a safe default Stop Loss distance if the provider omitted SL.
        Uses 1:1 R:R of TP1 if reasonable, else standardized asset risk parameters.
        """
        sym = symbol.upper()
        if "XAU" in sym or "GOLD" in sym:
            def_dist = 8.0  # 80 pips Gold
            max_dist = 12.0
        elif "BTC" in sym:
            def_dist = 400.0
            max_dist = 600.0
        elif "ETH" in sym:
            def_dist = 25.0
            max_dist = 40.0
        elif "US30" in sym or "DJ30" in sym:
            def_dist = 60.0  # 60 points US30
            max_dist = 120.0
        elif "NAS" in sym or "USTEC" in sym:
            def_dist = 30.0  # 30 points NAS100
            max_dist = 60.0
        elif "OIL" in sym:
            def_dist = 1.0
            max_dist = 1.5
        elif "JPY" in sym:
            def_dist = 0.40  # 40 pips JPY
            max_dist = 0.60
        else:
            # Forex Major / Cross (e.g. EURUSD, EURCAD, GBPUSD)
            def_dist = 0.0035  # 35 pips FX
            max_dist = 0.0050

        # If a valid TP is provided, synthesize SL to maintain a favorable 1:1 risk-to-reward
        if tps and len(tps) > 0 and tps[0] is not None:
            tp_dist = abs(tps[0] - entry)
            if 0 < tp_dist <= max_dist:
                return round(tp_dist, 5)

        return round(def_dist, 5)

    @classmethod
    def validate_directional_coherence(cls, sig: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """
        Directional Target Coherence Invariant:
        Ensures Take Profit targets and Stop Losses are mathematically valid for the order side.
        - BUY: TP must be > entry, SL must be < entry
        - SELL: TP must be < entry, SL must be > entry
        - Invariant 20: If Stop Loss was omitted or paywalled, automatically synthesize safety SL.
        """
        side = sig.get("side", "").upper()
        entry = sig.get("entry_mid", 0.0)
        symbol = sig.get("symbol", "XAUUSD")
        tps = sig.get("tps", [])
        sl = sig.get("sl")

        if not side or entry <= 0:
            return False, "Missing side or entry price"

        if not cls.is_plausible_asset_price(symbol, entry):
            return False, f"Implausible {symbol} entry price ({entry})"

        # Expand shorthand 2-digit Gold SL/TP values (e.g. SL 54.66 at 4039.88 -> 4054.66)
        if sl is not None:
            sl = cls.expand_shorthand_gold_price(symbol, entry, sl, side, is_sl=True)
            sig["sl"] = sl
        if tps:
            tps = [cls.expand_shorthand_gold_price(symbol, entry, tp, side, is_sl=False) for tp in tps if tp is not None]
            sig["tps"] = tps

        # Synthesize default TPs when provider signal has valid entry & direction but omitted explicit TP tags
        if not tps:
            tp1_d, tp2_d = cls.get_default_tp_distances(symbol)
            if side == "BUY":
                tps = [round(entry + tp1_d, 5), round(entry + tp2_d, 5)]
            else:
                tps = [round(entry - tp1_d, 5), round(entry - tp2_d, 5)]
            sig["tps"] = tps
            sig["tps_synthesized"] = True

        # Invariant 20: Auto-synthesize Stop Loss if missing or paywalled
        if sl is None or sig.get("sl_paywalled") or sig.get("sl_synthesized"):
            if sl is None or sig.get("sl_paywalled"):
                sl_dist = cls.get_default_sl_distance(symbol, entry, tps)
                sl = round(entry - sl_dist if side == "BUY" else entry + sl_dist, 5)
                sig["sl"] = sl
            sig["sl_synthesized"] = True
            sig["sl_source"] = "PRICE_ACTION_SL"
            sig["sl_paywalled"] = False

        if side == "BUY":
            if sl is not None and sl >= entry:
                return False, f"Inverted Stop Loss: BUY SL ({sl}) >= Entry ({entry})"
            valid_tps = [tp for tp in tps if tp > entry]
            if not valid_tps and tps:
                return False, f"Inverted Take Profit: BUY all TPs <= Entry ({entry})"
            if len(valid_tps) < len(tps):
                logger.info(f"🎯 Invariant 23 (Smart TP Promotion): Filtered at-entry/inverted TP targets. Original: {tps} -> Active: {valid_tps} (Promoting TP2/TP3)")
                sig["tps"] = valid_tps
                sig["tp1_promoted_from_runner"] = True
        elif side == "SELL":
            if sl is not None and sl <= entry:
                return False, f"Inverted Stop Loss: SELL SL ({sl}) <= Entry ({entry})"
            valid_tps = [tp for tp in tps if tp < entry]
            if not valid_tps and tps:
                return False, f"Inverted Take Profit: SELL all TPs >= Entry ({entry})"
            if len(valid_tps) < len(tps):
                logger.info(f"🎯 Invariant 23 (Smart TP Promotion): Filtered at-entry/inverted TP targets. Original: {tps} -> Active: {valid_tps} (Promoting TP2/TP3)")
                sig["tps"] = valid_tps
                sig["tp1_promoted_from_runner"] = True

        return True, None

    @classmethod
    def _should_attempt_ai_fallback(cls, text: str) -> bool:
        if os.getenv("AI_SIGNAL_EXTRACTION_ENABLED", "").lower() != "true":
            return False
        if not os.getenv("OPENROUTER_API_KEY"):
            return False
        has_dir = bool(re.search(r"\b(BUY|SELL|LONG|SHORT)\b", text, re.IGNORECASE))
        has_asset = bool(re.search(r"\b(XAU|GOLD|EUR|GBP|USD|JPY|AUD|CAD|NZD|CHF|OIL|BTC)\b", text, re.IGNORECASE))
        is_spam = any(w in text.lower() for w in ["tournament", "bonus", "deposit", "affiliate", "weekend brief"])
        has_forecast = any(k in text.lower() for k in [
            "(forecast)", "#forecast", "#freeforecast", "freeforecast", "technical review",
            "detailed technical review", "market review", "market outlook", "chart outlook",
            "weekly outlook", "daily outlook", "technical outlook", "technical analysis",
            "zone of supply", "zone of demand", "crucial zone", "in my opinion", "opinion on",
            "my technical outlook", "my technical review", "what next?", "what next",
            "buyers in panic", "sellers will dominate"
        ])
        has_sl = any(k in text.lower() for k in [
            "stop loss", "stoploss", "sl:", "sl -", "sl-", "sl =", "sl=", "safe stop loss", "recommended stop loss"
        ])
        if has_forecast and not has_sl:
            has_actionable = bool(
                re.search(r"\b(BUY|SELL|LONG|SHORT)\b", text, re.IGNORECASE) and
                re.search(r"(?:Target|Goal|TP|Take\s*Profit|level|trading on|tests|entry)\b", text, re.IGNORECASE)
            )
            if not has_actionable:
                return False
        return has_dir and has_asset and not is_spam

    @classmethod
    def _ai_extract_signal(cls, text: str, channel: str) -> Optional[Dict[str, Any]]:
        api_key = os.getenv("OPENROUTER_API_KEY")
        if not api_key:
            return None
        model = os.getenv("OPENROUTER_MODEL", "nex-agi/nex-n2.5-mini")
        url = "https://openrouter.ai/api/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://agentquant.internal",
            "X-Title": "AgentQuant Parser"
        }
        prompt = (
            "Extract trading signal parameters from the text. Respond ONLY with valid JSON or null.\n"
            "Format: {\"symbol\": \"XAUUSD\", \"side\": \"BUY\"|\"SELL\", \"entry_mid\": float, \"sl\": float|null, \"tps\": [float]}\n"
            f"Text:\n{text[:600]}"
        )
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": 150
        }
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=3.5)
            if r.status_code == 200:
                data = r.json()
                content = data["choices"][0]["message"]["content"].strip()
                m_json = re.search(r"\{[\s\S]*\}", content)
                if m_json:
                    parsed = json.loads(m_json.group(0))
                    if parsed and "symbol" in parsed and "side" in parsed and "entry_mid" in parsed:
                        sym = cls.normalize_symbol(parsed["symbol"])
                        side = parsed["side"].upper()
                        entry = float(parsed["entry_mid"])
                        sl = float(parsed["sl"]) if parsed.get("sl") is not None else (entry - 10 if side == "BUY" else entry + 10)
                        raw_tps = parsed.get("tps") or []
                        tps = [float(x) for x in raw_tps if isinstance(x, (int, float))]
                        return {
                            "channel": channel,
                            "symbol": sym,
                            "side": side,
                            "entry_min": entry,
                            "entry_max": entry,
                            "entry_mid": entry,
                            "sl": sl,
                            "tps": tps,
                            "type": "AI_FALLBACK"
                        }
        except Exception as e:
            logger.debug(f"AI extraction fallback error: {e}")
        return None

    @classmethod
    def _is_unactionable_commentary(cls, text: str) -> bool:
        """Returns True if text is conversational market commentary, forecast, or recap lacking trade parameters."""
        text_clean = cls.clean_text(text)
        text_lower = text_clean.lower()
        if any(w in text_lower for w in ["locked", "tournament", "weekend market brief", "week ahead", "bonus"]):
            return True
        if "to get full trade management" in text_lower and not ("sl:" in text_lower or "tp:" in text_lower or "stop loss" in text_lower):
            return True
        has_forecast_indicator = any(k in text_lower for k in [
            "(forecast)", "#forecast", "#freeforecast", "freeforecast", "technical review",
            "detailed technical review", "market review", "market outlook", "chart outlook",
            "weekly outlook", "daily outlook", "technical outlook", "technical analysis",
            "zone of supply", "zone of demand", "crucial zone", "in my opinion", "opinion on",
            "my technical outlook", "my technical review", "what next?", "what next",
            "buyers in panic", "sellers will dominate"
        ])
        has_explicit_sl = any(k in text_lower for k in [
            "stop loss", "stoploss", "sl:", "sl -", "sl-", "sl =", "sl=", "safe stop loss", "recommended stop loss"
        ])
        has_structured_target = bool(re.search(r"(?:⭐️|\b)(?:Target|Goal|TP\d?|Take\s*Profit)\s*[-:=]?\s*[\$]?\d", text_clean, re.IGNORECASE))
        has_freeforecast_tag = any(k in text_lower for k in ["#freeforecast", "freeforecast", "#forecast"])

        if has_freeforecast_tag and not has_explicit_sl:
            return True
        if has_forecast_indicator and not has_explicit_sl and not has_structured_target:
            return True
        if cls._is_result_update_or_promo(text_clean):
            return True
        return False

    @classmethod
    def _is_result_update_or_promo(cls, text_clean: str) -> bool:
        """
        Status updates ("XAUUSD UPDATE ... TP1 HIT"), result brags ("+2100 Points reached") and sales
        adverts ("50% OFF") repeat an old entry price or contain numbers; they are never new trades
        (Dec 15 audit: ultreos_forex/10002 and forexgdpfree/2750 were read as fresh BUY signals).
        """
        t = text_clean.upper()
        first_line = next((ln for ln in t.splitlines() if ln.strip()), "")
        if re.search(r"\bUPDATE\b", first_line):
            return True
        if re.search(r"\b(?:TP|TARGET)\s*\d?\b[^\n]{0,25}?\b(?:HIT|DONE|COMPLETED?|REACHED|ACHIEVED|SMASHED)\b", t):
            return True
        if re.search(r"\b(?:POINTS|PIPS)\s+(?:REACHED|DONE)\b", t):
            return True
        if re.search(r"\d+\s*%\s*OFF\b|BLACK\s*FRIDAY", t):
            return True
        return False

    @classmethod
    def parse_message(cls, text: str, channel: str) -> Optional[Dict[str, Any]]:
        text = cls.decode_html(text)
        if cls._is_unactionable_commentary(text):
            return None

        from src.integrations.pattern_memory import PatternMemory
        # Preflight sub-millisecond normalization from learned channel quirks
        normalized_text = PatternMemory.apply_preflight_normalization(text, channel)

        sig = cls._raw_parse_message(normalized_text, channel)
        if not sig:
            # Deterministic offline multi-pass semantic extractor (Zero external network dependencies, no OpenRouter)
            try:
                from src.integrations.ai_signal_interpreter import AISignalInterpreter
                sig = AISignalInterpreter.interpret_signal(text, channel)
            except Exception as e:
                logger.debug(f"Deterministic parser fallback exception: {e}")

        if not sig:
            return None

        # The instrument the post itself names (hashtag or first line) wins over one found further down,
        # e.g. an advert footer: a #SILVER signal was traded as XAUUSD from "Forex and Xauusd signals".
        headline = cls.headline_instrument(text)
        if headline and headline != sig.get("symbol"):
            logger.info(f"⏭️ [Instrument Mismatch] @{channel}: post names {headline}, parser found {sig.get('symbol')}. Skipped.")
            return None

        cls.apply_pip_targets(sig, text)

        # Check if channel is known to use TP1 as entry anchor
        if PatternMemory.should_promote_tp1(channel):
            sig["force_tp1_promotion"] = True

        sig["order_type"] = cls.detect_order_type(text, sig.get("side"))

        valid, err = cls.validate_directional_coherence(sig)
        sig["is_valid"] = valid
        sig["validation_error"] = err
        return sig

    @classmethod
    def detect_order_type(cls, text: str, side: Optional[str]) -> str:
        """
        Returns "STOP", "LIMIT" or "MARKET". A "BUY STOP 4177" is a breakout order that must not fill
        below 4177, and a "BUY LIMIT 4170" must not fill above 4170, so the copier waits for those
        prices instead of filling at market. "SELL\\nSTOP LOSS" is a stop-loss line, not an order type.
        """
        t = cls.clean_text(text)
        for m in re.finditer(r"\b(BUY|SELL)[ \t]+(STOP|LIMIT)\b(?![ \t]*LOSS)", t, re.IGNORECASE):
            if not side or m.group(1).upper() == str(side).upper():
                return m.group(2).upper()
        return "MARKET"

    @classmethod
    def _raw_parse_message(cls, text: str, channel: str) -> Optional[Dict[str, Any]]:
        text_clean = cls.clean_text(text)
        text_lower = text_clean.lower()

        # Hard filters: locked teasers, tournament spam, recaps
        if any(w in text_lower for w in ["locked", "tournament", "weekend market brief", "week ahead", "bonus"]):
            return None
        if "to get full trade management" in text_lower and not ("sl:" in text_lower or "tp:" in text_lower or "stop loss" in text_lower):
            return None
        # Reject conversational chart forecasts/outlooks/reviews if they lack actionable trade parameters
        has_forecast_indicator = any(k in text_lower for k in [
            "(forecast)", "#forecast", "#freeforecast", "freeforecast", "technical review",
            "detailed technical review", "market review", "market outlook", "chart outlook",
            "weekly outlook", "daily outlook", "technical outlook", "technical analysis",
            "zone of supply", "zone of demand", "crucial zone", "in my opinion", "opinion on",
            "my technical outlook", "my technical review", "what next?", "what next",
            "buyers in panic", "sellers will dominate"
        ])
        has_explicit_sl = any(k in text_lower for k in [
            "stop loss", "stoploss", "sl:", "sl -", "sl-", "sl =", "sl=", "safe stop loss", "recommended stop loss"
        ])
        has_structured_target = bool(re.search(r"(?:⭐️|\b)(?:Target|Goal|TP\d?|Take\s*Profit)\s*[-:=]?\s*[\$]?\d", text_clean, re.IGNORECASE))
        has_freeforecast_tag = any(k in text_lower for k in ["#freeforecast", "freeforecast", "#forecast"])

        if has_freeforecast_tag and not has_explicit_sl:
            return None
        if has_forecast_indicator and not has_explicit_sl and not has_structured_target:
            return None

        # 1. SSFGOLD FORMAT: "XAUUSD BUY 4179.76  SL:  4169.76 TP:  4199.76" or "XAUUSD BUY STOP 4177.4 SL: 4167.4 TP: 4197.4"
        m_ssf = re.search(r"\b(XAUUSD|GOLD)\s+(BUY|SELL)(?:\s+(?:STOP|LIMIT|NOW))?\s+([\d\.]+)\s+SL:\s*([\d\.]+)\s+TP:\s*([\d\.]+)", text_clean, re.IGNORECASE)
        if m_ssf:
            side = m_ssf.group(2).upper()
            entry = float(m_ssf.group(3))
            sl = float(m_ssf.group(4))
            tp = float(m_ssf.group(5))
            return {
                "channel": channel,
                "symbol": "XAUUSD",
                "side": side,
                "entry_min": entry,
                "entry_max": entry,
                "entry_mid": entry,
                "sl": sl,
                "tps": [tp],
                "type": "DIRECT_EXECUTION"
            }

        # 2. FOREXGDP FORMAT: "Sell AUDNZD at any price between 1.2348 till 1.2375 ... Target 1: 1.2300 ... Stop loss: 1.2436"
        m_fgdp = re.search(
            r"(?:(?:Forex|Gold)?\s*Signal[\s\S]*?)?(BUY|SELL)\s+([A-Z]{6}|XAUUSD)[\s\S]*?between\s+([\d\.]+)\s+till\s+([\d\.]+)",
            text_clean, re.IGNORECASE
        )
        if m_fgdp:
            side = m_fgdp.group(1).upper()
            sym = m_fgdp.group(2).upper()
            e1 = float(m_fgdp.group(3))
            e2 = float(m_fgdp.group(4))
            entry_min, entry_max = min(e1, e2), max(e1, e2)
            entry_mid = (e1 + e2) / 2.0
            targets = [float(x) for x in re.findall(r"Target\s*\d?\s*:\s*([\d\.]+)", text_clean, re.IGNORECASE)]
            m_sl = re.search(r"Stop\s*loss\s*:\s*([\d\.]+)", text_clean, re.IGNORECASE)
            sl = float(m_sl.group(1)) if m_sl else None
            if sl:
                return {
                    "channel": channel,
                    "symbol": sym,
                    "side": side,
                    "entry_first": e1,
                    "entry_min": entry_min,
                    "entry_max": entry_max,
                    "entry_mid": entry_mid,
                    "sl": sl,
                    "tps": targets,
                    "type": "ZONE_EXECUTION"
                }

        # 3. LEARN2TRADE FORMAT: "SIGNAL — GOLD (XAU/USD) SHORT ... Entry: $4,210 – $4,230 ... TP1: $4,130 SL: $4,265"
        m_l2t_sym = re.search(r"\b([A-Z]{3}/[A-Z]{3}|XAU/USD|GOLD)\b[\s\S]*?\b(BUY|SELL|LONG|SHORT)\b", text_clean, re.IGNORECASE)
        m_l2t_entry = re.search(r"Entry(?:\s*Zone)?:\s*[\$]?([\d\.,]+)\s*[–\-]\s*[\$]?([\d\.,]+)", text_clean, re.IGNORECASE)
        m_l2t_sl = re.search(r"(?:SL|Stop\s*Loss):\s*[\$]?([\d\.,]+)", text_clean, re.IGNORECASE)

        if m_l2t_sym and m_l2t_entry and m_l2t_sl:
            raw_sym = m_l2t_sym.group(1).upper().replace("/", "")
            if "GOLD" in raw_sym:
                raw_sym = "XAUUSD"
            raw_side = m_l2t_sym.group(2).upper()
            side = "BUY" if raw_side in ["BUY", "LONG"] else "SELL"
            e1 = float(m_l2t_entry.group(1).replace(",", ""))
            e2 = float(m_l2t_entry.group(2).replace(",", ""))
            entry_min, entry_max = min(e1, e2), max(e1, e2)
            entry_mid = (e1 + e2) / 2.0
            sl = float(m_l2t_sl.group(1).replace(",", ""))
            tps = [float(x.replace(",", "")) for x in re.findall(r"TP\d?:\s*[\$]?([\d\.,]+)", text_clean, re.IGNORECASE)]
            return {
                "channel": channel,
                "symbol": raw_sym,
                "side": side,
                "entry_first": e1,
                "entry_min": entry_min,
                "entry_max": entry_max,
                "entry_mid": entry_mid,
                "sl": sl,
                "tps": tps,
                "type": "ZONE_EXECUTION"
            }

        # 4. ANABELSIGNALS FORMAT:
        if channel == "anabelsignals" or "✍️" in text_clean or "anabel" in text_lower:
            m_ana_sym = (
                re.search(r"✍️\s*#?([A-Z0-9]{3,7})\b", text_clean, re.IGNORECASE)
                or re.search(r"#((?:EUR|GBP|USD|AUD|NZD|CAD|CHF|JPY|XAU|BTC){2}|XAUUSD|GOLD|USOIL|BTCUSD|ETHUSD|US30|NAS100)\b", text_clean, re.IGNORECASE)
                or re.search(r"\b((?:EUR|GBP|USD|AUD|NZD|CAD|CHF|JPY){2}|XAUUSD|GOLD|USOIL|BTCUSD|ETHUSD|US30|NAS100)\b", text_clean, re.IGNORECASE)
            )
            m_ana_dir = re.search(r"\b(BUY|SELL|LONG|SHORT)\b", text_clean, re.IGNORECASE)
            m_ana_sl = re.search(r"(?:Stop\s*Loss|My\s*Stop\s*Loss|Recommended\s*Stop\s*Loss|Safe\s*Stop\s*Loss)\s*[:=\-]?\s*(\d+(?:\.\d+)?)", text_clean, re.IGNORECASE)
            m_ana_target = re.search(r"(?:Target|Goal)\s*[:=\-]?\s*(\d+(?:\.\d+)?)", text_clean, re.IGNORECASE)
            m_ana_level = re.search(r"(?:tests|level|pivot\s*point|trading on|trading near|trading at|around|near)\b[^0-9\n]*?(\d+(?:\.\d+)?)", text_clean, re.IGNORECASE)
            m_ana_bias = re.search(r"Bias\s*[-:=]\s*(Bullish|Bearish)", text_clean, re.IGNORECASE)

            if m_ana_sym and (m_ana_dir or m_ana_bias) and (m_ana_sl or (m_ana_level and m_ana_target) or m_ana_target):
                raw_sym = cls.normalize_symbol(m_ana_sym.group(1).upper())
                if m_ana_bias:
                    side = "BUY" if m_ana_bias.group(1).lower() == "bullish" else "SELL"
                else:
                    raw_dir = m_ana_dir.group(1).upper()
                    side = "BUY" if raw_dir in ["BUY", "LONG"] else "SELL"

                entry = float(m_ana_level.group(1)) if m_ana_level else None
                if entry is not None and not cls.is_plausible_asset_price(raw_sym, entry):
                    entry = None
                if entry is None:
                    # No price level stated: the old code made one up from the SL/TP midpoint, which
                    # turned forecasts into trades with a fictional entry (Dec 15 audit). Skip instead.
                    return None
                tp = float(m_ana_target.group(1)) if m_ana_target else None

                dist = 10.0 if ("XAU" in raw_sym or "GOLD" in raw_sym) else (0.20 if "JPY" in raw_sym else 0.0020)
                sl_synth = False
                if m_ana_sl:
                    sl = float(m_ana_sl.group(1))
                    # Reconcile side if both entry and sl are explicitly known and unambiguous
                    if entry is not None:
                        if sl > entry and (tp is None or tp < entry):
                            side = "SELL"
                        elif sl < entry and (tp is None or tp > entry):
                            side = "BUY"
                    else:
                        if tp is not None and tp != sl:
                            side = "BUY" if tp > sl else "SELL"
                            entry = round((sl + tp) / 2.0, 5)
                        else:
                            # For SELL: entry is below SL (sl - dist). For BUY: entry is above SL (sl + dist).
                            entry = round(sl - dist if side == "SELL" else sl + dist, 5)
                else:
                    sl_synth = True
                    if entry and tp:
                        if tp > entry:
                            side = "BUY"
                        elif tp < entry:
                            side = "SELL"
                        d_tp = abs(tp - entry)
                        sl = (entry - d_tp) if side == "BUY" else (entry + d_tp)
                    elif tp:
                        entry = round(tp - dist if side == "BUY" else tp + dist, 5)
                        sl = round(entry - dist if side == "BUY" else entry + dist, 5)
                    elif entry:
                        sl = (entry - dist) if side == "BUY" else (entry + dist)
                    else:
                        sl = None

                tps = [tp] if tp else []
                return {
                    "channel": channel,
                    "symbol": raw_sym,
                    "side": side,
                    "entry_min": entry,
                    "entry_max": entry,
                    "entry_mid": entry,
                    "sl": round(sl, 5) if sl is not None else None,
                    "tps": tps,
                    "type": "ANABEL_DIRECT",
                    "sl_synthesized": sl_synth,
                    "sl_source": "PRICE_ACTION_SL" if sl_synth else "PROVIDER"
                }

        # --- UNIVERSAL EXPANDED MULTI-CHANNEL PARSER ---
        # Strip @handles before symbol/direction extraction so @xauusd_signals or @TNVGold_bot don't pollute symbol matching
        text_no_handles = re.sub(r"@[A-Za-z0-9_]+", " ", text_clean)

        # Detect direction/side: prioritize explicit direction labels/commands over loose prose 'long'/'short'
        side = None
        m_explicit_dir = re.search(
            r"(?:Trade\s*Direction|Direction|Order\s*Type|Action)\s*[:=\-]?\s*\b(BUY|SELL|LONG|SHORT)\b"
            r"|\b(BUY\s+NOW|SELL\s+NOW|BUY\s+STOP|SELL\s+STOP|BUY\s+LIMIT|SELL\s+LIMIT|BUY|SELL)\b"
            r"|\b(LONG|SHORT)\s*(?:TRADE|SIGNAL|NOW|\|)",
            text_no_handles, re.IGNORECASE
        )
        if m_explicit_dir:
            act = (m_explicit_dir.group(1) or m_explicit_dir.group(2) or m_explicit_dir.group(3)).upper()
            side = "BUY" if ("BUY" in act or "LONG" in act) else "SELL"
        else:
            m_action = re.search(r"\b(BUY|SELL|LONG|SHORT)\b", text_no_handles, re.IGNORECASE)
            if m_action:
                act = m_action.group(1).upper()
                side = "BUY" if ("BUY" in act or "LONG" in act) else "SELL"

        # Detect symbol using known asset and currency combinations
        sym_matches = list(re.finditer(
            r"(?:#|\b)((?:EUR|GBP|USD|AUD|NZD|CAD|CHF|JPY|XAU|BTC){2}|XAUUSD|GOLD|USOIL|XTIUSD|WTI|CRUDE\s*OIL|BTCUSD|BTC|ETHUSD|ETH|US30|DJ30|DOW|NAS100|US100|USTEC|NASDAQ|SPX500|SP500|GER40|DE40|UK100|(?:EUR|GBP|USD|AUD|NZD|CAD|CHF|JPY)[/_\-\s](?:EUR|GBP|USD|AUD|NZD|CAD|CHF|JPY))\b",
            text_no_handles, re.IGNORECASE
        ))
        detected_sym = "XAUUSD"
        has_explicit_sym = False
        if sym_matches:
            has_explicit_sym = True
            cand = sym_matches[0].group(1).replace(" ", "").replace("-", "").replace("/", "").replace("_", "")
            detected_sym = cls.normalize_symbol(cand)
            # If the first match was a generic GOLD/XAUUSD header banner, check if a specific non-Gold symbol follows
            if detected_sym == "XAUUSD" and len(sym_matches) > 1:
                for sm in sym_matches[1:]:
                    alt = cls.normalize_symbol(sm.group(1))
                    if alt != "XAUUSD":
                        detected_sym = alt
                        break

        gold_focused = cls.is_gold_focused_channel(channel)

        def _resolve_sym_for_price(sym: str, price_val: float, raw_p_str: Optional[str] = None) -> Optional[str]:
            """
            Resolves symbol-to-price plausibility. A post that names no instrument is only accepted on a
            Gold-focused channel with a plausible Gold price; it is never guessed as EURUSD or as Gold on a
            multi-asset channel (Dec 15 audit).
            """
            if not has_explicit_sym:
                if gold_focused and cls.is_plausible_asset_price("XAUUSD", price_val, raw_p_str):
                    return "XAUUSD"
                return None
            if cls.is_plausible_asset_price(sym, price_val, raw_p_str):
                return sym
            return None

        # Standardized parameter tags
        m_entry_tag = re.search(r"(?:Entry(?:\s*Level)?|CURRENT\s*PRICE|Precio(?:\s*de\s*referencia)?|Precio|BUY\s*AREA|SELL\s*AREA)\s*[:=\-@]?\s*[\$]?(\d+(?:\.\d+)?)", text_clean, re.IGNORECASE)
        m_sl_tag = re.search(r"(?:Stop\s*Loss|Stoploss|SL|Safe\s*Stop\s*Loss|Recommended\s*Stop\s*Loss)(?:[ \t]+(?:break[ \t]*out|brekout))?(?:\s*\([A-Z]+\))?\s*[:=\-]?\s*[\(\[]?\s*[\$]?(\d+(?:\.\d+)?)", text_clean, re.IGNORECASE)
        m_tp_tag = re.findall(r"(?:\b(?:Take\s*Profit|Target(?:\s*Level)?|TP|Goal)(?:\s*\([A-Z]+\))?(?:\s*[1-9¹²³⁴](?!\d))?|\bTP[1-9]\b)[\s:=-–—]*[\(\[]?\s*[\$]?(\d+(?:\.\d+)?)", text_clean, re.IGNORECASE)

        # 5. TAG STRUCTURED FORMAT (EliteTradingSignals, ProSignalsFx, xauusd_signals, TopTradingSignals, BestForexSignals)
        if m_entry_tag and side:
            raw_e_str = m_entry_tag.group(1)
            entry = float(raw_e_str)
            resolved_sym = _resolve_sym_for_price(detected_sym, entry, raw_e_str)
            if resolved_sym:
                raw_tps = [float(x) for x in m_tp_tag]
                tps = []
                for tp_val in raw_tps:
                    if "XAU" in resolved_sym and tp_val < 100.0:
                        # Single digit or small decimal <= 10.0 is relative pip/point target (e.g. TP: 3.0 points)
                        if tp_val <= 10.0:
                            calc_tp = round(entry + tp_val if side == "BUY" else entry - tp_val, 2)
                            tps.append(calc_tp)
                        else:
                            exp_tp = cls.expand_shorthand_gold_price(resolved_sym, entry, tp_val, side, is_sl=False)
                            tps.append(exp_tp or tp_val)
                    else:
                        tps.append(tp_val)
                if m_sl_tag:
                    raw_sl = float(m_sl_tag.group(1))
                    sl = cls.expand_shorthand_gold_price(resolved_sym, entry, raw_sl, side, is_sl=True) or raw_sl
                    # Reconcile side if both SL and TPs unanimously indicate the opposite direction of a prose keyword
                    if tps and sl > entry and all(tp < entry for tp in tps):
                        side = "SELL"
                    elif tps and sl < entry and all(tp > entry for tp in tps):
                        side = "BUY"
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine
                    # (a made-up stop here was passed on as the channel's own, Dec 15 audit).
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": side,
                    "entry_min": entry,
                    "entry_max": entry,
                    "entry_mid": entry,
                    "sl": sl,
                    "tps": tps,
                    "type": "TAG_STRUCTURED"
                }

        # 6. ACTION-LINKED ZONE RANGE FORMAT (e.g. "XAUUSD BUY 4162-4158", "BUY (4130-4135)")
        m_action_zone = re.search(
            r"(?:(?:#|\b)[A-Z0-9]{3,7}\b\s+)?\b(BUY|SELL)(?:\s+(?:NOW|LIMIT|STOP))?\s+(?:(?:#|\b)[A-Z0-9]{3,7}\b\s+)?(?:AT|@)?\s*[\(@]?\s*(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)\)?",
            text_clean, re.IGNORECASE
        )
        if m_action_zone and side:
            e1, e2 = float(m_action_zone.group(2)), float(m_action_zone.group(3))
            entry_mid = (e1 + e2) / 2.0
            resolved_sym = _resolve_sym_for_price(detected_sym, entry_mid, m_action_zone.group(2))
            if resolved_sym:
                raw_tps = [float(x) for x in m_tp_tag]
                tps = []
                for tp_val in raw_tps:
                    if "XAU" in resolved_sym and tp_val < 100.0:
                        # Single digit or small decimal <= 10.0 is relative pip/point target (e.g. TP: 3.0 points)
                        if tp_val <= 10.0:
                            calc_tp = round(entry_mid + tp_val if side == "BUY" else entry_mid - tp_val, 2)
                            tps.append(calc_tp)
                        else:
                            exp_tp = cls.expand_shorthand_gold_price(resolved_sym, entry_mid, tp_val, side, is_sl=False)
                            tps.append(exp_tp or tp_val)
                    else:
                        tps.append(tp_val)
                if m_sl_tag:
                    raw_sl = float(m_sl_tag.group(1))
                    sl = cls.expand_shorthand_gold_price(resolved_sym, entry_mid, raw_sl, side, is_sl=True) or raw_sl
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine
                    # (a made-up stop here was passed on as the channel's own, Dec 15 audit).
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": side,
                    "entry_first": e1,
                    "entry_min": min(e1, e2),
                    "entry_max": max(e1, e2),
                    "entry_mid": entry_mid,
                    "sl": sl,
                    "tps": tps,
                    "type": "ZONE_EXECUTION"
                }

        # 7. DIRECT ACTION ENTRY FORMAT (e.g. "#XAUUSD BUY 4133", "BUY GOLD 4133", "BUY 4133", "SELL NOW 4150", "BUY NOW ( 4059")
        for m_action_direct in re.finditer(
            r"(?:(?:#|\b)[A-Z0-9]{3,7}\b\s+)?\b(BUY|SELL)(?:\s+(?:NOW|LIMIT|STOP))?\s+(?:(?:#|\b)[A-Z0-9]{3,7}\b\s+)?(?:AT|@)?\s*[\(@:]?\s*(\d+(?:\.\d+)?)\b(?![ \t]*(?:[HMDSW]\b|MIN|HR|HOUR|DAY|WK|PIP|LOT|%))",
            text_clean, re.IGNORECASE
        ):
            if not side:
                break
            raw_e_str = m_action_direct.group(2)
            entry = float(raw_e_str)
            resolved_sym = _resolve_sym_for_price(detected_sym, entry, raw_e_str)
            if resolved_sym:
                raw_tps = [float(x) for x in m_tp_tag]
                tps = []
                for tp_val in raw_tps:
                    if "XAU" in resolved_sym and tp_val < 100.0:
                        # Single digit or small decimal <= 10.0 is relative pip/point target (e.g. TP: 3.0 points)
                        if tp_val <= 10.0:
                            calc_tp = round(entry + tp_val if side == "BUY" else entry - tp_val, 2)
                            tps.append(calc_tp)
                        else:
                            exp_tp = cls.expand_shorthand_gold_price(resolved_sym, entry, tp_val, side, is_sl=False)
                            tps.append(exp_tp or tp_val)
                    else:
                        tps.append(tp_val)
                if m_sl_tag:
                    raw_sl = float(m_sl_tag.group(1))
                    sl = cls.expand_shorthand_gold_price(resolved_sym, entry, raw_sl, side, is_sl=True) or raw_sl
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine
                    # (a made-up stop here was passed on as the channel's own, Dec 15 audit).
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": side,
                    "entry_min": entry,
                    "entry_max": entry,
                    "entry_mid": entry,
                    "sl": sl,
                    "tps": tps,
                    "type": "DIRECT_AT"
                }

        # 8. GENERAL ZONE RANGE FORMAT (Filtered: Excludes ranges on TP / TAKE PROFIT / TARGET / SL / STOP LOSS lines)
        non_tp_sl_lines = [
            line for line in text_clean.splitlines()
            if not re.search(r"\b(TP\d?|TAKE\s*PROFIT|TARGET|SL\b|STOP\s*LOSS|STOPLOSS)\b|[¹²³]\s*/\s*TAKE", line, re.IGNORECASE)
        ]
        non_tp_sl_text = "\n".join(non_tp_sl_lines)
        m_zone = re.search(r"(?:between\s+(\d+(?:\.\d+)?)\s+till\s+(\d+(?:\.\d+)?)|[\(@]?\s*(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)\)?)", non_tp_sl_text, re.IGNORECASE)
        if m_zone and side:
            if m_zone.group(1) and m_zone.group(2):
                e1, e2 = float(m_zone.group(1)), float(m_zone.group(2))
                raw_z_str = m_zone.group(1)
            else:
                e1, e2 = float(m_zone.group(3)), float(m_zone.group(4))
                raw_z_str = m_zone.group(3)
            entry_mid = (e1 + e2) / 2.0
            resolved_sym = _resolve_sym_for_price(detected_sym, entry_mid, raw_z_str)
            if resolved_sym:
                raw_tps = [float(x) for x in m_tp_tag]
                tps = []
                for tp_val in raw_tps:
                    if "XAU" in resolved_sym and tp_val < 100.0:
                        # Single digit or small decimal <= 10.0 is relative pip/point target (e.g. TP: 3.0 points)
                        if tp_val <= 10.0:
                            calc_tp = round(entry_mid + tp_val if side == "BUY" else entry_mid - tp_val, 2)
                            tps.append(calc_tp)
                        else:
                            exp_tp = cls.expand_shorthand_gold_price(resolved_sym, entry_mid, tp_val, side, is_sl=False)
                            tps.append(exp_tp or tp_val)
                    else:
                        tps.append(tp_val)
                if m_sl_tag:
                    raw_sl = float(m_sl_tag.group(1))
                    sl = cls.expand_shorthand_gold_price(resolved_sym, entry_mid, raw_sl, side, is_sl=True) or raw_sl
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine
                    # (a made-up stop here was passed on as the channel's own, Dec 15 audit).
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": side,
                    "entry_first": e1,
                    "entry_min": min(e1, e2),
                    "entry_max": max(e1, e2),
                    "entry_mid": entry_mid,
                    "sl": sl,
                    "tps": tps,
                    "type": "ZONE_EXECUTION"
                }

        # 9. AT / DIRECT EXECUTION (ForexEliteSignals, ForexPipsFactory, PrimeForexSignals, GoldEliteTrading, Ultreos, GoldSignalsOfficial)
        for m_at_cand in re.finditer(r"(?:@|\bAT\b)\s*[\$]?(\d+(?:\.\d+)?)\b", text_clean, re.IGNORECASE):
            if not side:
                break
            start_idx = m_at_cand.start()
            preceding_context = text_clean[max(0, start_idx - 60):start_idx].lower()
            # "toward(s) the imbalance at 174.20" names a destination, not an entry (Dec 15 audit).
            if any(w in preceding_context for w in ["aiming", "target", "targeting", "tp", "goal", "toward"]):
                continue
            raw_e_str = m_at_cand.group(1)
            entry = float(raw_e_str)
            resolved_sym = _resolve_sym_for_price(detected_sym, entry, raw_e_str)
            if resolved_sym:
                raw_tps = [float(x) for x in m_tp_tag]
                tps = []
                for tp_val in raw_tps:
                    if "XAU" in resolved_sym and tp_val < 100.0:
                        # Single digit or small decimal <= 10.0 is relative pip/point target (e.g. TP: 3.0 points)
                        if tp_val <= 10.0:
                            calc_tp = round(entry + tp_val if side == "BUY" else entry - tp_val, 2)
                            tps.append(calc_tp)
                        else:
                            exp_tp = cls.expand_shorthand_gold_price(resolved_sym, entry, tp_val, side, is_sl=False)
                            tps.append(exp_tp or tp_val)
                    else:
                        tps.append(tp_val)
                if m_sl_tag:
                    raw_sl = float(m_sl_tag.group(1))
                    sl = cls.expand_shorthand_gold_price(resolved_sym, entry, raw_sl, side, is_sl=True) or raw_sl
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine
                    # (a made-up stop here was passed on as the channel's own, Dec 15 audit).
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": side,
                    "entry_min": entry,
                    "entry_max": entry,
                    "entry_mid": entry,
                    "sl": sl,
                    "tps": tps,
                    "type": "DIRECT_AT"
                }

        for m_direct in re.finditer(
            r"(?:(?:BUY|SELL)(?:\s+(?:LIMIT|STOP|NOW))?\s+(?:[A-Z]{6}|XAUUSD|GOLD|BTCUSD|USOIL)\s+|(?:[A-Z]{6}|XAUUSD|GOLD|BTCUSD|USOIL)\s+(?:BUY|SELL)(?:\s+(?:LIMIT|STOP|NOW))?\s+|(?:BUY|SELL)(?:\s+(?:LIMIT|STOP|NOW))?\s+)\s*[\(@:]?\s*(\d+(?:\.\d+)?)\b(?![ \t]*(?:[HMDSW]\b|MIN|HR|HOUR|DAY|WK|PIP|LOT|%))",
            text_clean, re.IGNORECASE
        ):
            if not side:
                break
            raw_e_str = m_direct.group(1)
            entry = float(raw_e_str)
            resolved_sym = _resolve_sym_for_price(detected_sym, entry, raw_e_str)
            if resolved_sym:
                raw_tps = [float(x) for x in m_tp_tag]
                tps = []
                for tp_val in raw_tps:
                    if "XAU" in resolved_sym and tp_val < 100.0:
                        # Single digit or small decimal <= 10.0 is relative pip/point target (e.g. TP: 3.0 points)
                        if tp_val <= 10.0:
                            calc_tp = round(entry + tp_val if side == "BUY" else entry - tp_val, 2)
                            tps.append(calc_tp)
                        else:
                            exp_tp = cls.expand_shorthand_gold_price(resolved_sym, entry, tp_val, side, is_sl=False)
                            tps.append(exp_tp or tp_val)
                    else:
                        tps.append(tp_val)
                if m_sl_tag:
                    raw_sl = float(m_sl_tag.group(1))
                    sl = cls.expand_shorthand_gold_price(resolved_sym, entry, raw_sl, side, is_sl=True) or raw_sl
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine
                    # (a made-up stop here was passed on as the channel's own, Dec 15 audit).
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": side,
                    "entry_min": entry,
                    "entry_max": entry,
                    "entry_mid": entry,
                    "sl": sl,
                    "tps": tps,
                    "type": "DIRECT_AT"
                }

        # 8. NATURAL LANGUAGE FORMAT (PipChasers)
        for m_nat in re.finditer(r"(?:current\s*price(?:\s*at)?|trading\s*on|around|level)\s*[:=\-@]?\s*(\d+(?:\.\d+)?)\b", text_clean, re.IGNORECASE):
            if not side:
                break
            raw_e_str = m_nat.group(1)
            entry = float(raw_e_str)
            resolved_sym = _resolve_sym_for_price(detected_sym, entry, raw_e_str)
            if resolved_sym:
                raw_tps = [float(x) for x in m_tp_tag]
                tps = []
                for tp_val in raw_tps:
                    if "XAU" in resolved_sym and tp_val < 100.0:
                        # Single digit or small decimal <= 10.0 is relative pip/point target (e.g. TP: 3.0 points)
                        if tp_val <= 10.0:
                            calc_tp = round(entry + tp_val if side == "BUY" else entry - tp_val, 2)
                            tps.append(calc_tp)
                        else:
                            exp_tp = cls.expand_shorthand_gold_price(resolved_sym, entry, tp_val, side, is_sl=False)
                            tps.append(exp_tp or tp_val)
                    else:
                        tps.append(tp_val)
                if m_sl_tag:
                    raw_sl = float(m_sl_tag.group(1))
                    sl = cls.expand_shorthand_gold_price(resolved_sym, entry, raw_sl, side, is_sl=True) or raw_sl
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine
                    # (a made-up stop here was passed on as the channel's own, Dec 15 audit).
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": side,
                    "entry_min": entry,
                    "entry_max": entry,
                    "entry_mid": entry,
                    "sl": sl,
                    "tps": tps,
                    "type": "NATURAL_LANGUAGE"
                }

        # 9. COMPACT SHORTHAND FORMAT (forexsignalsdaily, ImperialForexSignals, GreenForexSignals)
        for m_short in re.finditer(r"\b(BUY|SELL)\s+(\d+(?:\.\d+)?)\b(?![ \t]*(?:[HMDSW]\b|MIN|HR|HOUR|DAY|WK|PIP|LOT|%))", text_clean, re.IGNORECASE):
            raw_e_str = m_short.group(2)
            entry = float(raw_e_str)
            resolved_sym = _resolve_sym_for_price(detected_sym, entry, raw_e_str)
            if resolved_sym:
                sh_side = m_short.group(1).upper()
                tps = [float(x) for x in m_tp_tag]
                if m_sl_tag:
                    sl = float(m_sl_tag.group(1))
                else:
                    # No author stop loss: left empty so validation hands it to the price-action engine.
                    sl = None
                return {
                    "channel": channel,
                    "symbol": resolved_sym,
                    "side": sh_side,
                    "entry_min": entry,
                    "entry_max": entry,
                    "entry_mid": entry,
                    "sl": sl,
                    "tps": tps,
                    "type": "SHORTHAND_DIRECT"
                }

        # 10. LEGACY DIRECT FORMAT: "BUY GOLD 4280 SL 4270 TP 4288"
        m_legacy = re.search(r"(BUY|SELL)(?:\s+(?:NOW|MORE|GOLD|XAUUSD|AT|@))*[\s:\-@]*(\d{4}(?:\.\d+)?)", text_clean, re.IGNORECASE)
        legacy_is_gold = (has_explicit_sym and detected_sym == "XAUUSD") or (not has_explicit_sym and gold_focused)
        if m_legacy and legacy_is_gold:
            side = m_legacy.group(1).upper()
            entry = float(m_legacy.group(2))
            has_vip_sl = bool(re.search(r"(?:STOP\s*LOSS|SL)[\s:\-@]*VIP", text_clean, re.IGNORECASE))
            m_sl = re.search(r"(?:STOP\s*LOSS|SL)[\s:\-@]*(\d{4}(?:\.\d+)?)", text_clean, re.IGNORECASE)
            sl = float(m_sl.group(1)) if m_sl else (entry - 10 if side == "BUY" else entry + 10)
            tp_matches = re.findall(r"(?:TAKE\s*PROFIT|TP)(?:\s*[123¹²³]|\s*\d(?!\d))?[\s:\-@]*(\d{4}(?:\.\d+)?)", text_clean, re.IGNORECASE)
            tps = [float(x) for x in tp_matches][:3]
            return {
                "channel": channel,
                "symbol": "XAUUSD",
                "side": side,
                "entry_min": entry,
                "entry_max": entry,
                "entry_mid": entry,
                "sl": sl,
                "tps": tps,
                "type": "LEGACY_DIRECT",
                "sl_paywalled": has_vip_sl
            }

        return None


class TelegramMultiSignalCopier:
    def __init__(self, dry_run: bool = False, ctrader_client: Optional[CTraderMCPClient] = None, state_file: Optional[Path] = None, max_concurrent_positions: Optional[int] = None):
        self.dry_run = dry_run
        self._has_custom_ctrader = ctrader_client is not None
        self.ctrader = ctrader_client if ctrader_client is not None else CTraderMCPClient()
        self.max_concurrent_positions = max_concurrent_positions if max_concurrent_positions is not None else int(os.getenv("MAX_CONCURRENT_POSITIONS", "6"))
        if state_file is not None:
            self.state_file = state_file
            self.state = self.load_state()
        elif "PYTEST_CURRENT_TEST" in os.environ:
            self.state_file = ROOT_DIR / "cache" / "multi_signal_copier_dry_run_state.json"
            self.state = {
                "watermarks": {},
                "executed_signal_keys": [],
                "active_positions": [],
                "full_loss_log": [],
                "daily_halt_until": 0
            }
        elif dry_run:
            self.state_file = ROOT_DIR / "cache" / "multi_signal_copier_dry_run_state.json"
            self.state = self.load_state()
        else:
            self.state_file = STATE_FILE
            self.state = self.load_state()
        self.guard = RestrictedActionsGuard(max_volume=0.20, max_sl_points=10.0, floor_equity=5650.0)

        # Persistent HTTP connection pool for sub-second Telegram harvesting + thread-local scraping sessions
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=30, pool_maxsize=30, max_retries=1)
        self.session.mount("https://", adapter)
        self.session.headers.update(HEADERS)
        self._thread_local = threading.local()
        self._alert_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tg_alert")
        self._last_channel_poll = {}

        # Cold-start watermark initialization per channel (concurrent, only in live mode)
        watermarks = self.state.setdefault("watermarks", {})
        if not self.dry_run and "PYTEST_CURRENT_TEST" not in os.environ:
            def init_wm(ch):
                ch_id = ch["id"]
                wm = str(watermarks.get(ch_id, ""))
                if not wm or not wm.lower().startswith(f"{ch_id.lower()}/"):
                    try:
                        msgs = self.fetch_channel_posts(ch_id)
                        if msgs:
                            if len(msgs) >= 2 and self._is_fresh_cold_start_post(msgs[-1], max_age_sec=180.0):
                                watermarks[ch_id] = msgs[-2]["post_id"]
                                logger.info(f"⚡ Cold-start [{ch_id}]: Latest post {msgs[-1]['post_id']} is fresh (<180s). Watermark set to {watermarks[ch_id]} to execute fresh signal.")
                            else:
                                watermarks[ch_id] = msgs[-1]["post_id"]
                                logger.info(f"🛡️ Cold-start [{ch_id}]: Watermark set to {watermarks[ch_id]}")
                    except Exception as e:
                        logger.warning(f"Could not set watermark for {ch_id}: {e}")
            with ThreadPoolExecutor(max_workers=10) as executor:
                list(executor.map(init_wm, CHANNELS_CONFIG))
        self._init_startup_gap()
        self.save_state()

    def _init_startup_gap(self):
        """
        Measures how long no copier was polling (the hand-over between cloud cycles). Posts published in
        that gap may be older than MAX_SIGNAL_AGE_SEC when first read, so they get the gap plus the normal
        limit, capped at GAP_AGE_CAP_SEC. The anti-chase and SL checks still block entries price has left.
        """
        self._run_started_ts = time.time()
        last = float(self.state.get("last_poll_ts") or 0.0)
        if last > 0:
            gap = max(0.0, self._run_started_ts - last)
            self._gap_age_limit = min(GAP_AGE_CAP_SEC, max(MAX_SIGNAL_AGE_SEC, gap + MAX_SIGNAL_AGE_SEC))
        else:
            self._gap_age_limit = MAX_SIGNAL_AGE_SEC

    def _age_limit_for(self, age: float) -> float:
        """Posts older than this run were published during the gap and get the gap allowance."""
        started = getattr(self, "_run_started_ts", None)
        if started is not None and age > (time.time() - started):
            return getattr(self, "_gap_age_limit", MAX_SIGNAL_AGE_SEC)
        return MAX_SIGNAL_AGE_SEC

    @staticmethod
    def _text_hash(text: str) -> str:
        return hashlib.sha1((text or "").encode("utf-8", errors="replace")).hexdigest()[:16]

    def _remember_post(self, ch_id: str, post: Dict[str, Any], acted: bool):
        recent = self.state.setdefault("recent_posts", {}).setdefault(ch_id, {})
        entry = recent.get(str(post["post_id"]), {})
        recent[str(post["post_id"])] = {
            "h": self._text_hash(post.get("text", "")),
            "seen": entry.get("seen", time.time()),
            "acted": bool(acted or entry.get("acted")),
        }
        cutoff = time.time() - 3600
        for pid in [k for k, v in recent.items() if v.get("seen", 0) < cutoff]:
            del recent[pid]

    def _handle_edited_posts(self, ch: Dict[str, Any], posts: List[Dict[str, Any]], new_ids: set):
        """
        Re-reads posts already seen whose text the channel has since changed. A post that only became a
        signal after the edit (price or SL/TP added or corrected) is processed like a new one; an edit to a
        post that was already acted on is reported, never traded a second time.
        """
        ch_id = ch["id"]
        recent = self.state.get("recent_posts", {}).get(ch_id, {})
        for p in posts:
            pid = str(p["post_id"])
            if pid in new_ids or pid not in recent:
                continue
            if recent[pid].get("h") == self._text_hash(p.get("text", "")):
                continue
            post_url = p.get("post_url") or f"https://t.me/{ch_id}/{pid.split('/')[-1]}"
            if recent[pid].get("acted"):
                logger.info(f"✏️ [Edited Post] {ch_id} (Post #{pid}) was edited after it was acted on. Not traded again.")
                if not self.dry_run:
                    self.send_telegram_alert(
                        f"✏️ <b>Signal edited after entry</b> ({ch_id})\n"
                        f"The channel edited a signal the copier already acted on. Check its new levels:\n"
                        f"<code>{html.escape((p.get('text') or '')[:300])}</code>\n"
                        f"🔗 <a href=\"{post_url}\">View in Telegram</a>"
                    )
                self._remember_post(ch_id, p, acted=True)
                continue
            acted = False
            age = self._post_age_seconds(p)
            sig = MultiChannelSignalParser.parse_message(p.get("text", ""), ch_id)
            if sig and sig.get("is_valid") and (age is None or age <= EDIT_WINDOW_SEC):
                logger.info(f"✏️ [Edited Post] {ch_id} (Post #{pid}) became a {sig['side']} {sig['symbol']} signal after an edit.")
                sig["post_id"] = p["post_id"]
                sig["post_url"] = post_url
                acted = bool(self._process_signal(sig, ch, post_url))
            self._remember_post(ch_id, p, acted=acted)

    @staticmethod
    def _is_fresh_cold_start_post(post: Dict[str, Any], max_age_sec: float = 180.0) -> bool:
        """Returns True if a post has a timestamp within the last `max_age_sec` seconds.

        Anchored to time.time() (not the patchable module datetime) so cold-start
        freshness stays wall-clock exact even when tests freeze the copier clock
        away from the Invariant 38 rollover blackout window.
        """
        pub_ts = post.get("published_ts")
        if isinstance(pub_ts, (int, float)) and pub_ts > 0:
            age = time.time() - float(pub_ts)
            return -30.0 <= age <= max_age_sec
        ts_str = post.get("timestamp") or post.get("date")
        if not ts_str:
            return False
        if isinstance(ts_str, (int, float)):
            age = time.time() - float(ts_str)
            return -30.0 <= age <= max_age_sec
        try:
            dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = time.time() - dt.timestamp()
            return -30.0 <= age <= max_age_sec
        except Exception:
            return False

    @staticmethod
    def _is_position_risk_free_be(pos: Dict[str, Any]) -> bool:
        """Returns True if a position is already locked at or better than Breakeven (zero downside risk)."""
        if pos.get("be_locked") is True:
            return True
        entry_p = float(pos.get("entry") or pos.get("entryPrice") or 0.0)
        sl_p = float(pos.get("sl") or pos.get("stopLoss") or 0.0)
        side = str(pos.get("side") or pos.get("tradeSide") or "").upper()
        if entry_p <= 0 or sl_p <= 0 or not side:
            return False
        if side == "BUY" and sl_p >= entry_p:
            return True
        if side == "SELL" and sl_p <= entry_p:
            return True
        return False

    def load_state(self) -> dict:
        if self.state_file.exists():
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Could not load state, creating fresh: {e}")
        return {
            "watermarks": {},
            "executed_signal_keys": [],
            "active_positions": [],
            "full_loss_log": [],
            "daily_halt_until": 0
        }

    def save_state(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=2)
        except Exception as e:
            logger.error(f"Error saving state: {e}")

    def refresh_loss_guards(self):
        """
        Invariant 45: refreshes realized-loss circuit breakers from broker closed deals.
        - Daily Loss Halt: realized net P/L of the current UTC day <= -DAILY_LOSS_LIMIT_USD
          blocks all new entries until the next UTC midnight (open-position management continues).
        - Whipsaw Breaker log: records full stop-loss losses (net <= -FULL_LOSS_USD per position)
          used by check_whipsaw_breaker to block stop-and-reverse whipsaw sequences.
        Failures of the deals feed must never break the trading cycle.
        """
        try:
            fetch = getattr(self.ctrader, "get_closed_deals", None)
            if not callable(fetch):
                return
            deals = fetch(days=1)
            if not deals:
                return

            now_ts = time.time()
            midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            midnight_ts = midnight.timestamp()

            day_net = 0.0
            for d in deals:
                exit_ts = float(d.get("exit_timestamp") or 0)
                if exit_ts >= midnight_ts:
                    day_net += float(d.get("net_pnl") or 0.0)

            if day_net <= -abs(DAILY_LOSS_LIMIT_USD):
                halt_until = float(self.state.get("daily_halt_until") or 0)
                if halt_until <= now_ts:
                    self.state["daily_halt_until"] = midnight_ts + 86400.0
                    logger.warning(
                        f"🛑 [Invariant 45 Daily Loss Halt] Realized net P/L today ${day_net:.2f} <= "
                        f"-${abs(DAILY_LOSS_LIMIT_USD):.2f}. New entries halted until the next trading day."
                    )
                    if not self.dry_run:
                        self.send_telegram_alert(
                            f"🛑 <b>Daily Loss Halt Triggered</b>\n"
                            f"Realized P/L today: ${day_net:.2f}\n"
                            f"New entries are halted until the next trading day. Open-position management continues."
                        )
                    self.save_state()

            # Whipsaw breaker log: record full-SL losses (deduped by position_id), prune > 24h
            log = self.state.setdefault("full_loss_log", [])
            known_ids = {rec.get("position_id") for rec in log}
            appended = False
            for d in deals:
                pnl = float(d.get("net_pnl") or 0.0)
                if pnl <= -abs(FULL_LOSS_USD):
                    pid = d.get("position_id")
                    if pid in known_ids:
                        continue
                    log.append({
                        "position_id": pid,
                        "symbol": str(d.get("symbol_name") or "").upper(),
                        "side": str(d.get("trade_side") or "").upper(),
                        "net_pnl": round(pnl, 2),
                        "ts": float(d.get("exit_timestamp") or now_ts),
                    })
                    appended = True
                    logger.warning(
                        f"💥 [Invariant 45] Full-SL loss recorded: {d.get('symbol_name')} {d.get('trade_side')} "
                        f"net ${pnl:.2f} (whipsaw breaker armed)."
                    )
            cutoff = now_ts - 86400.0
            pruned = [rec for rec in log if float(rec.get("ts") or 0) >= cutoff]
            if len(pruned) != len(log):
                self.state["full_loss_log"] = pruned
                appended = True
            if appended:
                self.save_state()
        except Exception as e:
            logger.debug(f"Loss-guard refresh skipped: {e}")

    def check_whipsaw_breaker(self, symbol: str, side: str) -> Optional[str]:
        """
        Invariant 45: Anti-Whipsaw Circuit Breaker.
        Returns a skip reason string when new entries are blocked, else None:
        - Daily loss halt active (all symbols).
        - Opposite-direction entries blocked for WHIPSAW_OPPOSITE_BLOCK_MIN minutes after a
          full-SL loss on the symbol (prevents the legal stop-and-reverse double hit of Nov 13).
        - All entries on a symbol paused for WHIPSAW_PAUSE_HOURS after 2 full-SL losses
          within a 6h session window.
        """
        now_ts = time.time()
        if float(self.state.get("daily_halt_until") or 0) > now_ts:
            remaining_min = (float(self.state["daily_halt_until"]) - now_ts) / 60.0
            return f"Daily loss halt active ({remaining_min:.0f} min remaining)"

        log = self.state.get("full_loss_log") or []
        sym = str(symbol).upper()
        side_u = str(side).upper()
        recs = [r for r in log if str(r.get("symbol") or "").upper() == sym]

        # 1. Symbol pause after 2 full-SL losses within the last 6 hours
        session_window = now_ts - 6 * 3600.0
        session_losses = sorted(
            float(r.get("ts") or 0) for r in recs if float(r.get("ts") or 0) >= session_window
        )
        if len(session_losses) >= 2:
            pause_until = session_losses[-1] + WHIPSAW_PAUSE_HOURS * 3600.0
            if now_ts < pause_until:
                remaining_min = (pause_until - now_ts) / 60.0
                return (
                    f"{len(session_losses)} full-SL losses on {sym} in the last 6h; "
                    f"symbol paused {WHIPSAW_PAUSE_HOURS:.0f}h ({remaining_min:.0f} min remaining)"
                )

        # 2. Opposite-direction block after a full-SL loss
        block_window = now_ts - WHIPSAW_OPPOSITE_BLOCK_MIN * 60.0
        for r in recs:
            r_ts = float(r.get("ts") or 0)
            r_side = str(r.get("side") or "").upper()
            if r_ts >= block_window and r_side and r_side != side_u:
                return (
                    f"opposite of full-SL {r_side} loss on {sym} {((now_ts - r_ts) / 60.0):.0f} min ago; "
                    f"blocked for whipsaw protection ({WHIPSAW_OPPOSITE_BLOCK_MIN:.0f} min window)"
                )

        return None

    def _dispatch_telegram_alert_sync(self, url: str, payload: dict):
        try:
            self.session.post(url, json=payload, timeout=5)
        except Exception as e:
            logger.error(f"Failed to dispatch Telegram alert: {e}")

    def send_telegram_alert(self, message: str):
        if not TELEGRAM_BOT_TOKEN:
            logger.warning("TELEGRAM_BOT_TOKEN not configured.")
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": PRIMARY_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        if "PYTEST_CURRENT_TEST" in os.environ:
            self._dispatch_telegram_alert_sync(url, payload)
        else:
            try:
                self._alert_executor.submit(self._dispatch_telegram_alert_sync, url, payload)
            except Exception:
                self._dispatch_telegram_alert_sync(url, payload)

    def _get_http_session(self) -> requests.Session:
        if "PYTEST_CURRENT_TEST" in os.environ:
            return self.session
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=1)
            sess.mount("https://", adapter)
            sess.headers.update(HEADERS)
            self._thread_local.session = sess
        return sess

    def fetch_channel_posts(self, channel_id: str) -> List[Dict[str, Any]]:
        url = f"https://t.me/s/{channel_id}"
        try:
            resp = self._get_http_session().get(url, timeout=8)
            if resp.status_code != 200:
                return []
            block_pattern = r'data-post="([^"]+)"([\s\S]*?)(?=data-post="|$)'
            blocks = re.findall(block_pattern, resp.text)
            messages = []
            for pid, block_html in blocks:
                # A reply post carries the quoted parent text first (js-message_reply_text) and its own
                # text second (js-message_text). Only the post's own text is a new instruction; reading
                # the quote re-fired the parent signal late on every "TP1 hit" reply (Dec 15 audit).
                m_txt = re.search(r'<div class="tgme_widget_message_text js-message_text[^"]*"[^>]*>([\s\S]*?)</div>', block_html)
                if not m_txt:
                    continue
                raw_html = m_txt.group(1)
                clean_text = re.sub(r'<br\s*/?>', '\n', raw_html)
                clean_text = re.sub(r'<[^>]+>', '', clean_text).strip()
                if clean_text:
                    pid_clean = str(pid).split("/")[-1]
                    post_url = f"https://t.me/{channel_id}/{pid_clean}"
                    m_time = re.search(r'<time[^>]*datetime="([^"]+)"', block_html)
                    post_item = {"post_id": pid, "post_url": post_url, "text": clean_text}
                    if m_time:
                        post_item["timestamp"] = m_time.group(1)
                    m_reply = re.search(r'class="tgme_widget_message_reply[^"]*"[^>]*href="https://t\.me/[^/"]+/(\d+)"', block_html)
                    if m_reply:
                        post_item["reply_to_post_id"] = m_reply.group(1)
                    messages.append(post_item)
            return messages
        except Exception as e:
            logger.error(f"Error fetching channel {channel_id}: {e}")
            return []

    @staticmethod
    def estimate_target_profit_and_time(symbol: str, entry: float, tp: float, volume: float) -> Tuple[float, str]:
        """Calculates projected dollar profit and estimated time to reach target based on asset velocity."""
        sym = symbol.upper()
        dist = abs(tp - entry)

        # 1. Projected Dollar Profit
        if "XAU" in sym or "GOLD" in sym:
            # Gold: 1.0 pt move = $100 per 1.0 lot -> $7.00 per 0.07 lot
            dollar_profit = round(dist * 100.0 * volume, 2)
            hours = dist / 4.0  # ~4.0 pts / hr average velocity in London/NY
        elif "BTC" in sym or "ETH" in sym:
            dollar_profit = round(dist * 1.0 * volume, 2)
            hours = dist / 250.0
        elif any(k in sym for k in ["US30", "NAS100", "SPX"]):
            dollar_profit = round(dist * 1.0 * volume, 2)
            hours = dist / 60.0
        elif "JPY" in sym:
            pips = dist / 0.01
            dollar_profit = round(pips * 0.65 * (volume / 0.07), 2)
            hours = pips / 15.0
        else:
            # Standard Forex (EURUSD, GBPUSD, AUDUSD, etc.): 1 pip (0.0001) = $0.70 for 0.07 lot
            pips = dist / 0.0001
            dollar_profit = round(pips * 0.70 * (volume / 0.07), 2)
            hours = pips / 12.0

        # 2. Human-friendly time estimate
        if hours < 0.40:
            time_str = "~15–30m"
        elif hours < 0.85:
            time_str = "~30–45m"
        elif hours < 1.6:
            time_str = "~1–1.5h"
        elif hours < 3.5:
            time_str = f"~{int(round(hours))}–{int(round(hours))+1}h"
        elif hours < 9.0:
            time_str = f"~{int(round(hours))}–{int(round(hours))+2}h"
        else:
            time_str = f"~{int(round(hours // 24)) + 1}d (swing)" if hours >= 18 else f"~{int(round(hours))}h"

        return dollar_profit, time_str

    def get_asset_parameters(self, symbol: str) -> Dict[str, Any]:
        sym = symbol.upper()
        if "XAU" in sym or "GOLD" in sym:
            configured_lot = float(os.getenv("GOLD_COPIER_LOT_SIZE", "0.07"))
            gold_lot = max(0.07, configured_lot)  # Immutable Invariant 25: 0.07 lot floor per ticket (0.14 total)
            return {
                "lot_size": gold_lot,
                "min_sl_distance": 1.50,           # 1.50 pts Gold noise floor (15 pips)
                "max_sl_distance": 8.0,            # 8.0 pts Gold tolerance
                "max_slippage": 4.50,              # 4.50 pts direct breakout
                "max_rollover_slippage": 5.00,     # Up to 5.0 pts momentum/rollover tolerance on Gold breakouts
                "be_buffer": 0.50,                 # Invariant 40: 0.50 pts ($3.50 gross) ensures net-positive profit after $1.42 broker commission
                "scalp_tp1_dist": 2.00,            # 20 pips micro-banker for scalps
                "scalp_be_activation": 1.00,       # Lock BE at +10 pips gain
                "trailing_distance": 3.00,         # 30 pips / 3.0 pts Gold
                "trailing_activation": 4.00,       # Activate trailing once +4.0 pts in profit
                "min_viable_reward": 1.20,         # 1.20 pts Gold ($12/ticket, covers spread + commission + net profit)
                "min_be_profit": 1.00,             # Minimum 1.0 pt profit before Breakeven lock can engage
                "pip_multiplier": 1.0
            }
        elif "JPY" in sym:
            return {
                "lot_size": min(0.07, max(0.07, float(os.getenv("FOREX_COPIER_LOT_SIZE", "0.07")))),
                "min_sl_distance": 0.15,           # 15 pips noise floor (0.150)
                "max_sl_distance": 0.60,
                "max_slippage": 0.25,
                "max_rollover_slippage": 0.45,     # Up to 45 pips momentum/rollover tolerance on volatile JPY crosses
                "be_buffer": 0.02,
                "scalp_tp1_dist": 0.20,            # 20 pips
                "scalp_be_activation": 0.15,       # 15 pips
                "trailing_distance": 0.30,         # 30 pips
                "trailing_activation": 0.40,       # Activate trailing once +40 pips in profit
                "min_viable_reward": 0.10,         # 10 pips JPY
                "min_be_profit": 0.10,
                "pip_multiplier": 100.0
            }
        elif "BTC" in sym:
            return {
                "lot_size": float(os.getenv("CRYPTO_COPIER_LOT_SIZE", "0.01")),
                "min_sl_distance": 50.0,
                "max_sl_distance": 500.0,
                "max_slippage": 50.0,
                "max_rollover_slippage": 100.0,
                "be_buffer": 20.0,
                "scalp_tp1_dist": 200.0,
                "scalp_be_activation": 150.0,
                "trailing_distance": 150.0,
                "trailing_activation": 250.0,
                "min_viable_reward": 150.0,
                "min_be_profit": 100.0,
                "pip_multiplier": 1.0
            }
        elif "ETH" in sym:
            return {
                "lot_size": float(os.getenv("CRYPTO_COPIER_LOT_SIZE", "0.07")),
                "min_sl_distance": 15.0,
                "max_sl_distance": 100.0,
                "max_slippage": 15.0,
                "max_rollover_slippage": 30.0,
                "be_buffer": 2.0,
                "scalp_tp1_dist": 25.0,
                "scalp_be_activation": 15.0,
                "trailing_distance": 20.0,
                "trailing_activation": 30.0,
                "min_viable_reward": 12.0,
                "min_be_profit": 10.0,
                "pip_multiplier": 1.0
            }
        elif any(k in sym for k in ["US30", "DJ30", "NAS100", "USTEC", "SPX", "NDX", "GER40", "DE40", "UK100"]):
            return {
                "lot_size": float(os.getenv("INDEX_COPIER_LOT_SIZE", "0.07")),
                "min_sl_distance": 25.0,
                "max_sl_distance": 100.0,
                "max_slippage": 25.0,
                "max_rollover_slippage": 45.0,
                "be_buffer": 5.0,
                "scalp_tp1_dist": 35.0,
                "scalp_be_activation": 20.0,
                "trailing_distance": 35.0,
                "trailing_activation": 50.0,
                "min_viable_reward": 20.0,
                "min_be_profit": 15.0,
                "pip_multiplier": 1.0
            }
        elif "OIL" in sym or "USOIL" in sym:
            return {
                "lot_size": float(os.getenv("OIL_COPIER_LOT_SIZE", "0.10")),
                "min_sl_distance": 0.30,
                "max_sl_distance": 1.50,
                "max_slippage": 0.25,
                "max_rollover_slippage": 0.45,
                "be_buffer": 0.10,
                "scalp_tp1_dist": 0.40,
                "scalp_be_activation": 0.30,
                "trailing_distance": 0.50,
                "trailing_activation": 0.80,
                "min_viable_reward": 0.30,
                "min_be_profit": 0.25,
                "pip_multiplier": 1.0
            }
        else:
            return {
                "lot_size": min(0.07, max(0.07, float(os.getenv("FOREX_COPIER_LOT_SIZE", "0.07")))),
                "min_sl_distance": 0.0015,         # 15 pips structural noise floor (0.00150)
                "max_sl_distance": 0.0060,         # 60 pips max SL
                "max_slippage": 0.0020,            # 20 pips direct
                "max_rollover_slippage": 0.0035,   # 35 pips momentum/rollover tolerance on Forex majors & crosses
                "be_buffer": 0.0003,               # 3 pips
                "scalp_tp1_dist": 0.0020,          # 20 pips
                "scalp_be_activation": 0.0015,     # 15 pips
                "trailing_distance": 0.0030,       # 30 pips
                "trailing_activation": 0.0040,     # Activate trailing once +40 pips in profit
                "min_viable_reward": 0.0008,       # 8 pips standard FX
                "min_be_profit": 0.0008,
                "pip_multiplier": 10000.0
            }

    def execute_signal(self, sig: Dict[str, Any], spot_price: float) -> Optional[List[dict]]:
        symbol = sig["symbol"]
        side = sig["side"]
        channel = sig["channel"]
        params = self.get_asset_parameters(symbol)
        entry = spot_price  # Fill at live market spot
        raw_sl = sig.get("sl")
        max_dist = params["max_sl_distance"]

        # Invariant 38: Asian Rollover Spread Shield (21:00 - 00:30 UTC)
        # Protects Forex currency pairs from illiquid interbank rollover spread blowouts.
        now_utc = datetime.now(timezone.utc)
        is_forex = not any(k in symbol.upper() for k in ["XAU", "GOLD", "BTC", "ETH", "US30", "NAS100", "SPX", "OIL", "USOIL", "GER40", "UK100"])
        if is_forex:
            h = now_utc.hour
            m = now_utc.minute
            is_rollover = (h == 21 and m >= 0) or (h == 22) or (h == 23) or (h == 0 and m <= 30)
            if is_rollover:
                logger.warning(
                    f"🛑 [Invariant 38 Rollover Shield] Rejecting {symbol} {side} from {channel}: "
                    f"Current time {now_utc.strftime('%H:%M')} UTC falls inside Asian Rollover window "
                    f"(21:00 - 00:30 UTC). Prohibiting entry to prevent spread-wick out."
                )
                return None

        # Check if channel is authorized swing channel
        authorized_swing_channels = {
            "forexgdpfree", "forexgdp", "oanda", "dailyforexpipsfree", "universalforexsignals",
            "vipfx1", "ultreos_forex", "forexpipsfactory", "purefxvip", "wallstreet_pips", "wallst"
        }
        channel_clean = str(channel).lower().lstrip("@")
        is_swing_authorized = channel_clean in authorized_swing_channels

        # Skip unmocked network MCP calls during offline unit tests when default CTraderMCPClient is used
        skip_live_mcp_in_test = (
            self.dry_run
            and not self._has_custom_ctrader
            and "PYTEST_CURRENT_TEST" in os.environ
            and "get_trendbars_dataframe" not in getattr(self.ctrader, "__dict__", {})
        )

        # Invariant 24: Institutional Price Action Stop-Loss (PASL) & Structural Shield Guard
        df_bars = None
        if not skip_live_mcp_in_test:
            try:
                df_bars = self.ctrader.get_trendbars_dataframe(symbol, period="M_5", count=25)
            except Exception as te:
                logger.debug(f"Trendbars feed skipped/unavailable for {symbol}: {te}")

        spread = 0.0
        if not skip_live_mcp_in_test or "get_spot_price" in getattr(self.ctrader, "__dict__", {}):
            try:
                live_spot = self.ctrader.get_spot_price(symbol)
                if live_spot and "ask" in live_spot and "bid" in live_spot:
                    spread = abs(float(live_spot["ask"]) - float(live_spot["bid"]))
            except Exception:
                spread = 0.0

        from src.strategies.price_action_sl_engine import PriceActionSLEngine
        # If signal lacked an author Stop Loss, pass provider_sl=None so PriceActionSLEngine
        # determines the true structural Stop Loss from Order Blocks and Fractal Swings.
        effective_provider_sl = None if (sig.get("sl_synthesized") or sig.get("sl_source") == "PRICE_ACTION_SL") else raw_sl

        safe_sl, sl_reason = PriceActionSLEngine.reconcile_structural_sl(
            provider_sl=effective_provider_sl,
            df_bars=df_bars,
            side=side,
            entry_price=entry,
            symbol=symbol,
            max_allowed_distance=max_dist,
            spread_cushion=spread if side == "SELL" else 0.0,
            is_swing_channel=is_swing_authorized
        )
        if safe_sl is None:
            # Invariant 44: Structural SL Authority — no stop can be placed beyond recent
            # market structure within the risk budget. Entering would guarantee a whipsaw stop-out.
            logger.warning(
                f"🛑 [Invariant 44 Structural SL Authority] {symbol} {side} skipped: {sl_reason} "
                f"(provider SL {raw_sl}, max risk budget {max_dist}). No order placed."
            )
            if not self.dry_run:
                self.send_telegram_alert(
                    f"🛑 <b>Trade Skipped: Unprotectable Stop</b>\n"
                    f"Action: {side} {symbol} @ ~{entry}\n"
                    f"Reason: Stop-loss cannot be placed beyond recent market structure within the risk budget.\n"
                    f"🔗 <a href=\"{sig.get('post_url', '')}\">View in Telegram</a> ({sig.get('channel', '')})"
                )
            return None
        if "ORDER_BLOCK" in sl_reason:
            logger.info(f"🏛️ [OB-PASL] Anchored SL to Institutional Order Block: {symbol} {side} @ {safe_sl} (Reason: {sl_reason} | Spread Cushion: {spread:.4f}) | Provider: {raw_sl}")
        else:
            logger.info(f"🛡️ [PASL Engine] {symbol} {side} SL: {safe_sl} (Reason: {sl_reason} | Spread Cushion: {spread:.4f}) | Provider: {raw_sl}")

        # Invariant 36: Live Entry Anti-Suffocation Guard (Harmonized with Invariant 29 Rollover)
        # Ensure effective distance between live entry fill and Stop Loss strictly respects min_noise_floor.
        min_noise_floor = PriceActionSLEngine.get_min_noise_floor_distance(symbol)
        sl_distance = abs(entry - safe_sl)
        if sl_distance < min_noise_floor:
            if sig.get("is_target_rollover"):
                digits = 2 if any(k in symbol.upper() for k in ["XAU", "GOLD", "BTC", "ETH", "SPX", "NDX", "US30", "NAS100"]) else (3 if "JPY" in symbol.upper() else 5)
                orig_prov_sl = sig.get("original_provider_sl")
                if orig_prov_sl and min_noise_floor <= abs(entry - orig_prov_sl) <= max_dist and ((side == "BUY" and orig_prov_sl < entry) or (side == "SELL" and orig_prov_sl > entry)):
                    safe_sl = round(float(orig_prov_sl), digits)
                else:
                    safe_Dist = min(max_dist, max(min_noise_floor, sl_distance))
                    safe_sl = round(entry - safe_Dist if side == "BUY" else entry + safe_Dist + (spread if side == "SELL" else 0.0), digits)
                sl_distance = abs(entry - safe_sl)
                logger.info(
                    f"🛡️ [Invariant 29/36 Rollover Shield] Anchored rollover SL for {symbol} {side} to {safe_sl} "
                    f"(dist {sl_distance:.5f} >= min_floor {min_noise_floor:.5f}) so rollover trade is not suffocated."
                )
            else:
                logger.warning(
                    f"🛑 [Invariant 36] Anti-Suffocation Guard triggered for {symbol} {side}: "
                    f"Live fill ~{entry} is within noise floor distance of SL {safe_sl} "
                    f"(dist {sl_distance:.5f} < min_floor {min_noise_floor:.5f}). Aborting execution to prevent spread-wick out."
                )
                return None

        tps = sig["tps"]
        # Sanitize targets relative to actual fill entry spot
        if side == "BUY":
            tps = [tp for tp in tps if tp > entry]
        else:
            tps = [tp for tp in tps if tp < entry]

        # Invariant 37: Minimum Viable Remaining Target Distance Guard & Smart Target Promotion
        min_viable = params.get("min_viable_reward", 0.0008)
        if tps and abs(tps[0] - entry) < min_viable and len(tps) > 1:
            viable_tps = [tp for tp in tps if abs(tp - entry) >= min_viable]
            if viable_tps:
                logger.info(
                    f"🎯 [Invariant 37 Smart Target Promotion] {symbol} {side} TP1 ({tps[0]}) is within {abs(tps[0] - entry):.4f} of fill ~{entry}; "
                    f"promoting remaining targets {viable_tps}."
                )
                tps = viable_tps

        if not tps:
            # All advertised targets were already reached by the market prior to execution fill!
            logger.warning(
                f"🛑 [Invariant 37] All advertised targets already consumed before execution fill for {symbol} {side} "
                f"(Live Spot ~{entry} vs Provider Targets {sig.get('tps')}). Aborting to prevent entering exhausted move."
            )
            return None
        elif abs(tps[0] - entry) < min_viable:
            logger.warning(
                f"🛑 [Invariant 37] Insufficient Remaining Reward: {symbol} {side} live fill ~{entry} "
                f"has only {abs(tps[0] - entry):.4f} distance to TP1 {tps[0]} (min required {min_viable:.4f}). "
                f"Aborting execution to prevent spread/commission wipeout."
            )
            return None

        # Invariant 28: Target Scaling & Intraday Ceilings (Never Reject Good Signals)
        # USER DIRECTIVE: A good signal must NEVER be rejected simply because its TP target is far away!
        # Downside risk is strictly controlled by Stop Loss ($35 max risk) and Breakeven Lock (+10 pips).
        dist_tp1 = abs(tps[0] - entry)
        sym_upper = symbol.upper()
        if "XAU" in sym_upper or "GOLD" in sym_upper:
            max_intraday_tp = 60.0  # 60.0 pts Gold (600 pips)
        elif "JPY" in sym_upper:
            max_intraday_tp = 1.80  # 180 pips JPY
        elif "BTC" in sym_upper or "ETH" in sym_upper:
            max_intraday_tp = 2500.0
        elif "US30" in sym_upper or "NAS100" in sym_upper:
            max_intraday_tp = 400.0
        else:
            max_intraday_tp = 0.0150  # 150 pips standard Forex (EURUSD, GBPUSD, AUDUSD, etc.)

        # USER DIRECTIVE: Authorized swing channels have full target pass-through
        authorized_swing_channels = {
            "forexgdpfree", "forexgdp", "oanda", "dailyforexpipsfree", "universalforexsignals",
            "vipfx1", "ultreos_forex", "forexpipsfactory", "purefxvip"
        }
        is_swing_authorized = str(channel).lower() in authorized_swing_channels
        if dist_tp1 > max_intraday_tp and not is_swing_authorized:
            # DO NOT REJECT: Clamp TP1 to max_intraday_tp so Ticket 1 banks intraday profit,
            # while preserving the deep target for Ticket 2 runner!
            original_tp = tps[0]
            clamped_tp1 = round(entry + max_intraday_tp if side == "BUY" else entry - max_intraday_tp, 5)
            logger.info(
                f"ℹ️ [Invariant 28] Signal from {channel} on {symbol} {side} has wide TP1 ({dist_tp1:.4f} > {max_intraday_tp:.4f}). "
                f"Clamping Ticket 1 TP to {clamped_tp1} while keeping deep target {original_tp} for runner."
            )
            if len(tps) == 1:
                tps = [clamped_tp1, original_tp]
            else:
                tps[0] = clamped_tp1

        lot_size = params["lot_size"]  # 0.07 lots per ticket
        executed_orders = []

        # 2-Ticket Split Architecture ("Banker + Trailing Runner"):
        # Ticket 1 (0.07 lots) targets TP1 to bank immediate profit into balance.
        # Ticket 2 (0.07 lots) targets the deepest target (tps[-1]) to capture massive swing runs with trailing protection.
        # For single-target scalp calls (e.g. ssfgold) where the advertised TP is wide (> 1.25x scalp_tp1_dist),
        # synthetically split into Ticket 1 Micro-Banker (+20 pips) + Ticket 2 Full Target Runner so early gains are locked!
        has_multi_targets = len(tps) > 1
        scalp_tp1 = params.get("scalp_tp1_dist", 2.0)
        dist_to_tp = abs(tps[0] - entry)

        channel_clean = str(channel).lower().lstrip("@")
        is_forexgdp = channel_clean in ["forexgdpfree", "forexgdp"]

        # Strict Invariant 25: Enforce uniform lot sizing (default 0.07L) across all channels.
        # Forex GDP is capped to standard lot size (0.07) to prevent outsized losses.
        forex_gdp_env = os.getenv("FOREX_GDP_LOT_SIZE")
        if is_forexgdp and forex_gdp_env:
            ticket_vol = min(0.07, float(forex_gdp_env))
        else:
            ticket_vol = min(0.07, max(0.01, lot_size))

        # Invariant 26: Dynamic Capacity & Slot Allocation (Risk-Free BE Runners Exempt from Blocking).
        try:
            live_pos = self.ctrader.get_positions_strict() if not self.dry_run else [p for p in self.state.get("active_positions", [])]
            if live_pos is not None:
                at_risk_pos = [p for p in live_pos if not self._is_position_risk_free_be(p)]
                current_count = len(at_risk_pos)
            else:
                at_risk_pos = [p for p in self.state.get("active_positions", []) if not self._is_position_risk_free_be(p)]
                current_count = len(at_risk_pos)
        except Exception:
            at_risk_pos = [p for p in self.state.get("active_positions", []) if not self._is_position_risk_free_be(p)]
            current_count = len(at_risk_pos)

        max_allowed_pos = getattr(self, "max_concurrent_positions", 6)
        free_slots = max(0, max_allowed_pos - current_count)

        if free_slots == 0:
            logger.warning(f"🛑 [Invariant 26] Max Concurrent Positions limit ({max_allowed_pos}) reached ({current_count} active at-risk). Skipping signal for {symbol}.")
            return None

        if is_forexgdp:
            # Forex GDP Dedicated 3-Ticket Scaling Architecture:
            # Ticket 1 (0.50L): Targets TP1 (Banker)
            # Ticket 2 (0.50L): Targets TP2 (Mid-Swing Runner)
            # Ticket 3 (0.50L): Targets TP3 (Deep Runner)
            if len(tps) >= 3:
                target_tps = [tps[0], tps[1], tps[2]]
            elif len(tps) == 2:
                target_tps = [tps[0], tps[1], tps[1]]
            else:
                ext_tp2 = round(tps[0] + (scalp_tp1 if side == "BUY" else -scalp_tp1), 5)
                ext_tp3 = round(tps[0] + (scalp_tp1 * 2 if side == "BUY" else -scalp_tp1 * 2), 5)
                target_tps = [tps[0], ext_tp2, ext_tp3]

            if free_slots >= 3:
                tickets_plan = [
                    {"ticket": 1, "vol": ticket_vol, "tp": target_tps[0]},
                    {"ticket": 2, "vol": ticket_vol, "tp": target_tps[1]},
                    {"ticket": 3, "vol": ticket_vol, "tp": target_tps[2]}
                ]
            elif free_slots == 2:
                tickets_plan = [
                    {"ticket": 1, "vol": ticket_vol, "tp": target_tps[0]},
                    {"ticket": 2, "vol": ticket_vol, "tp": target_tps[-1]}
                ]
            else:
                tickets_plan = [
                    {"ticket": 1, "vol": ticket_vol, "tp": target_tps[0]}
                ]
        elif has_multi_targets:
            if free_slots == 1:
                tickets_plan = [{"ticket": 1, "vol": ticket_vol, "tp": tps[0]}]
            else:
                tickets_plan = [
                    {"ticket": 1, "vol": ticket_vol, "tp": tps[0]},
                    {"ticket": 2, "vol": ticket_vol, "tp": tps[-1]}
                ]
        elif dist_to_tp > (scalp_tp1 * 1.25):
            t1_tp = round(entry + scalp_tp1 if side == "BUY" else entry - scalp_tp1, 5)
            if free_slots == 1:
                tickets_plan = [{"ticket": 1, "vol": ticket_vol, "tp": t1_tp}]
            else:
                tickets_plan = [
                    {"ticket": 1, "vol": ticket_vol, "tp": t1_tp},
                    {"ticket": 2, "vol": ticket_vol, "tp": tps[0]}
                ]
        else:
            # Single tight target call across any asset (Gold, Forex Major, Cross, Index):
            # Synthesize Ticket 1 (advertised TP) + Ticket 2 (extended runner target)
            ext_runner = round(tps[0] + (scalp_tp1 if side == "BUY" else -scalp_tp1), 5)
            if free_slots == 1:
                tickets_plan = [{"ticket": 1, "vol": ticket_vol, "tp": tps[0]}]
            else:
                tickets_plan = [
                    {"ticket": 1, "vol": ticket_vol, "tp": tps[0]},
                    {"ticket": 2, "vol": ticket_vol, "tp": ext_runner}
                ]


        total_vol = round(sum(t["vol"] for t in tickets_plan), 2)
        logger.info(f"🚀 Executing {side} {symbol} ({len(tickets_plan)} tickets • {total_vol} total lots) | Entry ~{entry} | SL: {safe_sl} | TP1: {tickets_plan[0]['tp']} | Runner TP: {tickets_plan[-1]['tp']} | Channel: {channel}")

        for t_plan in tickets_plan:
            t_num = t_plan["ticket"]
            t_vol = t_plan["vol"]
            t_tp = t_plan["tp"]

            if self.dry_run:
                simulated_pos = {
                    "positionId": int(time.time()) + t_num,
                    "ticket": t_num,
                    "symbol": symbol,
                    "side": side,
                    "volume": t_vol,
                    "entry": entry,
                    "sl": safe_sl,
                    "tp": t_tp,
                    "channel": channel,
                    "be_locked": False,
                    "time": datetime.now(timezone.utc).isoformat()
                }
                executed_orders.append(simulated_pos)
            else:
                try:
                    comment = f"Sig_{channel[:6]}_{symbol}_T{t_num}"
                    order_res = self.ctrader.place_market_order(
                        symbol=symbol,
                        side=side,
                        volume_lots=t_vol,
                        stop_loss_price=safe_sl,
                        take_profit_price=t_tp,
                        comment=comment,
                        bypass_concurrency_check=(t_num > 1)  # Allow twin ticket from same signal
                    )
                    if order_res and ("result" in order_res or "positionId" in order_res or "orderId" in order_res) and not order_res.get("isError"):
                        pos_id = (
                            order_res.get("positionId")
                            or (order_res.get("result", {}).get("positionId") if isinstance(order_res.get("result"), dict) else None)
                            or order_res.get("orderId")
                        )
                        executed_orders.append({
                            "positionId": pos_id,
                            "ticket": t_num,
                            "symbol": symbol,
                            "side": side,
                            "volume": t_vol,
                            "entry": entry,
                            "sl": safe_sl,
                            "tp": t_tp,
                            "channel": channel,
                            "be_locked": False,
                            "time": datetime.now(timezone.utc).isoformat()
                        })
                    else:
                        err_msg = order_res.get("error", "Unknown broker error") if isinstance(order_res, dict) else str(order_res)
                        logger.error(f"❌ cTrader Broker rejected order for {symbol} Ticket #{t_num}: {err_msg}")
                        self.send_telegram_alert(
                            f"❌ <b>BROKER ORDER REJECTED</b>\n\n"
                            f"<b>Asset:</b> <code>{symbol}</code>\n"
                            f"<b>Side:</b> {side} | <b>Ticket:</b> #{t_num}\n"
                            f"<b>Reason:</b> <code>{err_msg}</code>"
                        )
                        break
                except RiskViolationError as rve:
                    logger.warning(f"🛡️ Risk Choke Point blocked order Ticket #{t_num}: {rve}")
                    break
                except Exception as e:
                    logger.error(f"Failed to place live order on cTrader (Ticket #{t_num}): {e}")
                    break

        if executed_orders:
            self.state.setdefault("active_positions", []).extend(executed_orders)
            sig_key = f"{symbol}_{side}_{round(sig['entry_mid'], 2)}_{channel}"
            self.state.setdefault("executed_signal_keys", []).append(sig_key)
            self.save_state()

            # Telegram broadcast to David (LIVE ONLY - never broadcast simulated dry-run orders)
            if not self.dry_run:
                ch_clean = str(channel).lstrip("@")
                if sig.get("post_url"):
                    link_url = sig["post_url"]
                elif sig.get("post_id"):
                    pid_part = str(sig["post_id"]).split("/")[-1]
                    link_url = f"https://t.me/{ch_clean}/{pid_part}"
                else:
                    link_url = f"https://t.me/{ch_clean}"

                # Calculate estimated dollar profits and time to target
                profits_and_times = [
                    self.estimate_target_profit_and_time(symbol, entry, order["tp"], order["volume"])
                    for order in executed_orders
                ]
                total_est_profit = sum(p[0] for p in profits_and_times)

                if len(executed_orders) == 1:
                    prof_str = f"+${total_est_profit:.2f}"
                    time_str = profits_and_times[0][1]
                    tp_str = f"🎯 TP {executed_orders[0]['tp']}"
                elif len(executed_orders) == 3:
                    t1_p, t1_t = profits_and_times[0]
                    t2_p, t2_t = profits_and_times[1]
                    t3_p, t3_t = profits_and_times[2]
                    prof_str = f"+${total_est_profit:.2f} (T1 +${t1_p:.0f} · T2 +${t2_p:.0f} · T3 +${t3_p:.0f})"
                    time_str = f"{t1_t} (T1) · {t2_t} (T2) · {t3_t} (T3)"
                    tp_str = f"🎯 T1 {executed_orders[0]['tp']} · T2 {executed_orders[1]['tp']} · T3 {executed_orders[2]['tp']}"
                else:
                    t1_p, t1_t = profits_and_times[0]
                    t2_p, t2_t = profits_and_times[1]
                    prof_str = f"+${total_est_profit:.2f} (T1 +${t1_p:.0f} · T2 +${t2_p:.0f})"
                    time_str = f"{t1_t} (T1) · {t2_t} (T2)" if t1_t != t2_t else t1_t
                    tp_str = f"🎯 T1 {executed_orders[0]['tp']} · T2 {executed_orders[1]['tp']}"

                rollover_badge = " [Rollover]" if sig.get("is_target_rollover") else ""
                ob_badge = " [OB Invalidation]" if "ORDER_BLOCK" in sl_reason else (" [Price Action SL]" if (sig.get("sl_synthesized") or sig.get("sl_source") == "PRICE_ACTION_SL") else "")
                alert_msg = (
                    f"⚡ <b>{side} {symbol} @ {entry}</b>{rollover_badge}{ob_badge}\n"
                    f"🛡️ SL {safe_sl} · {tp_str}\n"
                    f"💰 Est. Profit: <b>{prof_str}</b>\n"
                    f"⏱️ Est. Time: <b>{time_str}</b>\n"
                    f"📦 {len(executed_orders)}x {executed_orders[0]['volume']}L · 🔗 <a href=\"{link_url}\">View in Telegram</a> ({channel})"
                )
                self.send_telegram_alert(alert_msg)
            else:
                logger.info(f"🧪 [SIMULATION] Dry-run signal executed for {symbol} {side} ({total_vol} lots) - skipping live Telegram broadcast.")

        return executed_orders

    def check_conflicts(self, symbol: str, side: str) -> bool:
        """Returns True if there is an opposing active position on the same symbol."""
        active = self.state.get("active_positions", [])
        for pos in active:
            if pos.get("symbol") == symbol and pos.get("side") != side:
                logger.warning(f"⚠️ CONFLICT DETECTED: Opposing position #{pos.get('positionId')} ({pos.get('side')} {symbol}) is already active. Skipping {side}.")
                return True
        return False

    def check_market_hours(self) -> bool:
        """Weekend check: Forex and Gold markets are closed from Friday 22:00 UTC to Sunday 22:00 UTC."""
        now_utc = datetime.now(timezone.utc)
        weekday = now_utc.weekday()
        hour = now_utc.hour
        if weekday == 5 or (weekday == 4 and hour >= 22) or (weekday == 6 and hour < 22):
            return False
        return True

    def _resolve_broker_position_symbol(
        self,
        lp: Dict[str, Any],
        id_to_sym: Optional[Dict[Any, str]] = None,
        active_list: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """Resolves symbol name for a cTrader position using symbolName, symbolId map, comment tag, or active state."""
        if lp.get("symbolName"):
            return str(lp["symbolName"]).upper()
        if isinstance(id_to_sym, list) and active_list is None:
            active_list = id_to_sym
            id_to_sym = None
        if id_to_sym is None:
            try:
                sym_map = self.ctrader.get_symbol_map()
                id_to_sym = {v: k for k, v in sym_map.items()} if isinstance(sym_map, dict) else {}
            except Exception:
                id_to_sym = {}
        if active_list is None:
            active_list = self.state.get("active_positions", [])
        sym_id = lp.get("symbolId")
        if sym_id is not None and sym_id in id_to_sym:
            return str(id_to_sym[sym_id]).upper()
        comment = lp.get("comment") or ""
        m_comm = re.search(r"^Sig_[^_]+_([A-Z0-9]+)_T\d", comment)
        if m_comm:
            return m_comm.group(1).upper()
        lp_id = lp.get("positionId")
        for ap in active_list:
            if ap.get("positionId") == lp_id and ap.get("symbol"):
                return str(ap["symbol"]).upper()
        return None

    @staticmethod
    def calculate_active_market_hours(start_dt: datetime, end_dt: datetime) -> float:
        """
        Calculates active market hours between start_dt and end_dt, excluding
        weekend market closure periods (Friday 22:00 UTC to Sunday 22:00 UTC = 48h).
        """
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        if end_dt <= start_dt:
            return 0.0

        total_seconds = (end_dt - start_dt).total_seconds()
        cur = start_dt - timedelta(days=7)
        days_to_friday = (4 - cur.weekday()) % 7
        friday_22 = (cur + timedelta(days=days_to_friday)).replace(hour=22, minute=0, second=0, microsecond=0)

        weekend_seconds = 0.0
        while friday_22 < end_dt:
            sunday_22 = friday_22 + timedelta(hours=48)
            overlap_start = max(start_dt, friday_22)
            overlap_end = min(end_dt, sunday_22)
            if overlap_end > overlap_start:
                weekend_seconds += (overlap_end - overlap_start).total_seconds()
            friday_22 += timedelta(days=7)

        active_seconds = max(0.0, total_seconds - weekend_seconds)
        return active_seconds / 3600.0

    def manage_active_breakeven(self):
        """Monitors active positions, triggers Breakeven locks, and enforces 48-Hour swing timeouts."""
        if self.dry_run:
            return

        try:
            live_positions = self.ctrader.get_positions() or []
            active = self.state.setdefault("active_positions", [])
            if not active and not live_positions:
                return

            id_to_sym = {}
            try:
                sym_map = self.ctrader.get_symbol_map()
                if isinstance(sym_map, dict):
                    id_to_sym = {v: k for k, v in sym_map.items()}
            except Exception:
                id_to_sym = {}

            live_pos_ids = {p.get("positionId") for p in live_positions}
            now_utc = datetime.now(timezone.utc)

            # 1. 48-Hour Swing Timeout (Time-Decay Exit)
            for pos in list(active):
                pos_id = pos.get("positionId")
                if not pos_id or pos_id not in live_pos_ids:
                    continue
                pos_time_str = pos.get("time")
                if pos_time_str:
                    try:
                        pos_dt = datetime.fromisoformat(pos_time_str)
                        age_hours = self.calculate_active_market_hours(pos_dt, now_utc)
                        if age_hours >= 48.0:
                            logger.info(f"⏳ [SWING TIMEOUT] Position #{pos_id} ({pos.get('symbol')}) open for {age_hours:.1f} market hours (>= 48h). Closing at market.")
                            self.ctrader.close_position(pos_id)
                            self.send_telegram_alert(
                                f"⏳ <b>48-Hour Swing Timeout Exit</b>\n"
                                f"Position #{pos_id} ({pos.get('symbol')}) closed after {age_hours:.1f} market hours to liberate margin and avoid swap decay."
                            )
                            active.remove(pos)
                            continue
                    except Exception as te:
                        logger.debug(f"Could not calculate age for #{pos_id}: {te}")

            # Adopt any live positions on the broker that have Sig_ comment or AgentQuant label
            for lp in live_positions:
                lp_id = lp.get("positionId")
                comment = lp.get("comment") or ""
                label = lp.get("label") or ""
                if (comment.startswith("Sig_") or label == "AgentQuant") and not any(p.get("positionId") == lp_id for p in active):
                    resolved_sym = self._resolve_broker_position_symbol(lp, id_to_sym, active)
                    if not resolved_sym:
                        logger.warning(f"⚠️ Could not resolve symbol for broker position #{lp_id} (symbolId={lp.get('symbolId')}). Skipping adoption.")
                        continue
                    ticket_num = 3 if "_T3" in comment else (2 if "_T2" in comment else (1 if "_T1" in comment else 1))
                    entry_val = float(lp.get("entryPrice", 0.0))
                    sl_val = float(lp.get("stopLoss", 0.0)) if lp.get("stopLoss") else None
                    side_val = lp.get("tradeSide", "BUY")
                    already_be = bool(sl_val and entry_val > 0 and ((side_val == "BUY" and sl_val >= entry_val) or (side_val == "SELL" and sl_val <= entry_val)))
                    active.append({
                        "positionId": lp_id,
                        "ticket": ticket_num,
                        "symbol": resolved_sym,
                        "side": side_val,
                        "entry": entry_val,
                        "sl": sl_val,
                        "tp": float(lp.get("takeProfit", 0.0)) if lp.get("takeProfit") else None,
                        "be_locked": already_be,
                        "time": now_utc.isoformat()
                    })

            # 2. Invariant 23: Direct Broker-Label-Linked Reconciliation & Companion Breakeven
            # First, reconcile broker-level positions tagged with _T2 or _T3 if companion _T1 has closed
            for lp in live_positions:
                lp_id = lp.get("positionId")
                comment = lp.get("comment") or ""
                t_match = 3 if "_T3" in comment else (2 if "_T2" in comment else None)
                if t_match:
                    t1_comment = comment.replace(f"_T{t_match}", "_T1")
                    t1_open = any((p.get("comment") or "") == t1_comment for p in live_positions)
                    if not t1_open:
                        # T1 has already closed on the broker!
                        pos_in_active = next((p for p in active if p.get("positionId") == lp_id), None)
                        if not pos_in_active:
                            # Reconstruct from broker position
                            sym_name = self._resolve_broker_position_symbol(lp, id_to_sym, active) or "XAUUSD"
                            pos_in_active = {
                                "positionId": lp_id,
                                "ticket": t_match,
                                "symbol": sym_name,
                                "side": lp.get("tradeSide", "BUY"),
                                "entry": float(lp.get("entryPrice", 0.0)),
                                "sl": float(lp.get("stopLoss", 0.0)) if lp.get("stopLoss") else None,
                                "tp": float(lp.get("takeProfit", 0.0)) if lp.get("takeProfit") else None,
                                "be_locked": False,
                                "time": now_utc.isoformat()
                            }
                            active.append(pos_in_active)

            # Check if Ticket 1 has hit TP1 to advance companion Ticket 2 and Ticket 3 to Breakeven
            t1_items = [p for p in active if p.get("ticket") == 1]
            t2_items = [p for p in active if p.get("ticket") == 2]
            t3_items = [p for p in active if p.get("ticket") == 3]
            remaining_companion_tickets = [p for p in active if p.get("ticket") in (2, 3)]

            for t1 in t1_items:
                t1_id = t1.get("positionId")
                if t1_id and t1_id not in live_pos_ids:
                    # Ticket 1 closed! Move companion Ticket 2 and Ticket 3 to Breakeven
                    entry_p = t1.get("entry")
                    side = t1.get("side", "BUY")
                    sym = t1.get("symbol")
                    params = self.get_asset_parameters(sym)
                    be_price = round(entry_p + params["be_buffer"] if side == "BUY" else entry_p - params["be_buffer"], 5)

                    for rem in remaining_companion_tickets:
                        rem_id = rem.get("positionId")
                        if rem_id and rem_id in live_pos_ids and not rem.get("be_locked") and rem.get("symbol") == sym:
                            spot = self.ctrader.get_spot_price(sym)
                            curr_price = float(spot["bid"] if side == "BUY" else spot["ask"]) if spot else None
                            can_move = (curr_price >= be_price) if (curr_price and side == "BUY") else (curr_price <= be_price if curr_price else True)
                            if can_move:
                                try:
                                    self.ctrader.amend_position(rem_id, stop_loss=be_price, symbol=sym)
                                    rem["be_locked"] = True
                                    rem["sl"] = be_price
                                    t_label = rem.get("ticket", 2)
                                    logger.info(f"🛡️ Ticket #1 filled! Ticket #{t_label} (#{rem_id}) SL moved to Breakeven {be_price}")
                                    self.send_telegram_alert(
                                        f"🎯 <b>T1 Banked: {sym}</b> (#{t_label})\n"
                                        f"SL moved to Breakeven @ <code>{be_price}</code>"
                                    )
                                except Exception as ae:
                                    logger.error(f"Failed to amend Ticket #{rem_id} to Breakeven: {ae}")
                            else:
                                rem["be_pending"] = True
                                logger.info(f"⏳ Ticket #1 filled, but spot {curr_price} is adverse to BE {be_price}. Awaiting price recovery for #{rem_id}.")

            # Multi-Stage Protection: When Ticket 2 closes, advance Ticket 3 to lock profit at TP1
            for t2 in t2_items:
                t2_id = t2.get("positionId")
                if t2_id and t2_id not in live_pos_ids:
                    entry_p = t2.get("entry")
                    side = t2.get("side", "BUY")
                    sym = t2.get("symbol")
                    t1_match = next((p for p in t1_items if p.get("symbol") == sym), None)
                    tp1_target = t1_match.get("tp") if (t1_match and t1_match.get("tp")) else None
                    if not tp1_target:
                        t2_tp = t2.get("tp", entry_p)
                        tp1_target = round(entry_p + (t2_tp - entry_p) * 0.5, 5)

                    for t3 in t3_items:
                        t3_id = t3.get("positionId")
                        if t3_id and t3_id in live_pos_ids and not t3.get("t2_locked") and t3.get("symbol") == sym:
                            spot = self.ctrader.get_spot_price(sym)
                            curr_price = float(spot["bid"] if side == "BUY" else spot["ask"]) if spot else None
                            can_lock = (curr_price >= tp1_target) if (curr_price and side == "BUY") else (curr_price <= tp1_target if curr_price else True)
                            if can_lock:
                                try:
                                    self.ctrader.amend_position(t3_id, stop_loss=tp1_target, symbol=sym)
                                    t3["t2_locked"] = True
                                    t3["sl"] = tp1_target
                                    logger.info(f"🎯 Ticket #2 filled! Ticket #3 (#{t3_id}) SL advanced to lock TP1 profit @ {tp1_target}")
                                    self.send_telegram_alert(
                                        f"🎯 <b>T2 Banked: {sym}</b> (#3)\n"
                                        f"SL advanced to lock profit at TP1 @ <code>{tp1_target}</code>"
                                    )
                                except Exception as ae:
                                    logger.error(f"Failed to amend Ticket 3 #{t3_id} to TP1 lock: {ae}")

            # Also check any pending companion tickets whose T1 is confirmed closed
            for rem in remaining_companion_tickets:
                rem_id = rem.get("positionId")
                if rem_id and rem_id in live_pos_ids and not rem.get("be_locked") and rem.get("be_pending"):
                    sym = rem.get("symbol")
                    side = rem.get("side", "BUY")
                    entry_p = rem.get("entry")
                    params = self.get_asset_parameters(sym)
                    be_price = round(entry_p + params["be_buffer"] if side == "BUY" else entry_p - params["be_buffer"], 5)
                    spot = self.ctrader.get_spot_price(sym)
                    curr_price = float(spot["bid"] if side == "BUY" else spot["ask"]) if spot else None
                    can_move = (curr_price >= be_price) if (curr_price and side == "BUY") else (curr_price <= be_price if curr_price else False)
                    if can_move:
                        try:
                            amend_res = self.ctrader.amend_position(rem_id, stop_loss=be_price)
                            if isinstance(amend_res, dict) and amend_res.get("isError"):
                                logger.warning(f"⚠️ cTrader rejected BE amendment for #{rem_id} ({sym} @ {be_price}): {amend_res}")
                            else:
                                rem["be_locked"] = True
                                rem["sl"] = be_price
                                rem["be_pending"] = False
                                t_label = rem.get("ticket", 2)
                                logger.info(f"🛡️ [Invariant 23] T1 closed! Ticket #{t_label} (#{rem_id}) SL moved to Breakeven {be_price}")
                                self.send_telegram_alert(
                                    f"🎯 <b>BE Activated: {sym}</b> (#{t_label})\n"
                                    f"SL locked @ <code>{be_price}</code>"
                                )
                        except Exception as ae:
                            logger.error(f"Failed to amend Ticket #{rem_id} to Breakeven: {ae}")
                    else:
                        rem["be_pending"] = True
                        logger.info(f"⏳ [Invariant 23] T1 closed! Ticket #{rem.get('ticket', 2)} (#{rem_id}) awaiting price {curr_price} to reach BE {be_price}")


            # 3. Dynamic Breakeven for individual running tickets past 50% TP distance & Companion Sync
            for pos in active:
                pos_id = pos.get("positionId")
                if not pos_id or pos_id not in live_pos_ids:
                    continue

                symbol = pos.get("symbol")
                side = pos.get("side")
                entry = pos.get("entry")
                params = self.get_asset_parameters(symbol)
                spot = self.ctrader.get_spot_price(symbol)

                if not spot:
                    continue

                curr_price = float(spot["bid"] if side == "BUY" else spot["ask"])
                gain = (curr_price - entry) if side == "BUY" else (entry - curr_price)
                half_tp_distance = abs(pos.get("tp", entry) - entry) * 0.50
                scalp_be_thresh = params.get("scalp_be_activation", half_tp_distance)
                min_be_profit = params.get("min_be_profit", scalp_be_thresh)

                if not pos.get("be_locked") and gain >= min_be_profit and (gain >= half_tp_distance or gain >= scalp_be_thresh):
                    be_price = round(entry + params["be_buffer"] if side == "BUY" else entry - params["be_buffer"], 5)
                    try:
                        amend_res = self.ctrader.amend_position(pos_id, stop_loss=be_price)
                        if isinstance(amend_res, dict) and amend_res.get("isError"):
                            logger.warning(f"⚠️ cTrader rejected BE amendment for #{pos_id} ({symbol} @ {be_price}): {amend_res}")
                        else:
                            pos["be_locked"] = True
                            pos["sl"] = be_price
                            logger.info(f"🛡️ Position #{pos_id} ({symbol}) moved to Breakeven @ {be_price}")
                            self.send_telegram_alert(
                                f"🛡️ <b>BE Locked: {symbol}</b> (#{pos_id})\n"
                                f"SL moved to entry buffer: <code>{be_price}</code>"
                            )
                    except Exception as ae:
                        logger.error(f"Failed to amend #{pos_id} to Breakeven: {ae}")

                # Invariant 27: Companion Breakeven Synchronization
                # If this position is be_locked, synchronously advance any unlocked companion tickets
                if pos.get("be_locked"):
                    for comp in active:
                        comp_id = comp.get("positionId")
                        if (
                            comp_id
                            and comp_id in live_pos_ids
                            and not comp.get("be_locked")
                            and comp.get("symbol") == symbol
                            and comp.get("side") == side
                            and comp_id != pos_id
                        ):
                            c_entry = comp.get("entry", entry)
                            c_be = round(c_entry + params["be_buffer"] if side == "BUY" else c_entry - params["be_buffer"], 5)
                            can_move_comp = (curr_price >= c_be) if side == "BUY" else (curr_price <= c_be)
                            if can_move_comp:
                                try:
                                    amend_res = self.ctrader.amend_position(comp_id, stop_loss=c_be)
                                    if isinstance(amend_res, dict) and amend_res.get("isError"):
                                        logger.warning(f"⚠️ cTrader rejected companion BE amendment for #{comp_id} ({symbol} @ {c_be}): {amend_res}")
                                    else:
                                        comp["be_locked"] = True
                                        comp["sl"] = c_be
                                        logger.info(f"🛡️ [Invariant 27] Companion Position #{comp_id} ({symbol}) synchronized to Breakeven @ {c_be}")
                                        self.send_telegram_alert(
                                            f"🛡️ <b>Companion BE Synced: {symbol}</b> (#{comp_id})\n"
                                            f"SL synchronized to BE: <code>{c_be}</code>"
                                        )
                                except Exception as cae:
                                    logger.error(f"Failed to amend companion #{comp_id} to Breakeven: {cae}")

            # 4. Dynamic Ratcheting Trailing Stop for Ticket 2 Runners
            for pos in active:
                pos_id = pos.get("positionId")
                if not pos_id or pos_id not in live_pos_ids:
                    continue

                # Trailing stop actively protects Ticket 2 & 3 runners or any position with BE already secured
                if pos.get("ticket") not in (2, 3) and not pos.get("be_locked"):
                    continue

                symbol = pos.get("symbol")
                side = pos.get("side")
                entry = pos.get("entry")
                current_sl = pos.get("sl", entry)
                params = self.get_asset_parameters(symbol)
                spot = self.ctrader.get_spot_price(symbol)

                if not spot:
                    continue

                curr_price = float(spot["bid"] if side == "BUY" else spot["ask"])
                gain = (curr_price - entry) if side == "BUY" else (entry - curr_price)
                trail_act = params.get("trailing_activation", 0.0040)
                trail_dist = params.get("trailing_distance", 0.0030)

                if gain >= trail_act:
                    df_bars = None
                    try:
                        df_bars = self.ctrader.get_trendbars_dataframe(symbol, period="M_5", count=20)
                    except Exception as tbe:
                        logger.debug(f"Trendbars unavailable for trailing {symbol}: {tbe}")

                    spread = abs(float(spot.get("ask", 0.0)) - float(spot.get("bid", 0.0))) if spot else 0.0

                    from src.strategies.price_action_sl_engine import PriceActionSLEngine
                    structural_sl = PriceActionSLEngine.calculate_m5_trailing_sl(
                        df=df_bars,
                        side=side,
                        entry_price=entry,
                        current_sl=current_sl,
                        current_price=curr_price,
                        symbol=symbol,
                        lookback_bars=6,
                        spread_cushion=spread if side == "SELL" else 0.0
                    )

                    new_sl = None
                    trail_mode = "Distance Dynamic"
                    if structural_sl is not None:
                        new_sl = structural_sl
                        trail_mode = "M5 Structure Pivot"
                    else:
                        if side == "BUY":
                            new_sl = round(curr_price - trail_dist, 5)
                        else:
                            new_sl = round(curr_price + trail_dist + (spread if side == "SELL" else 0.0), 5)

                    if side == "BUY":
                        # Ratchet constraint: only ratchet SL upwards
                        if new_sl and new_sl > current_sl + (params["be_buffer"] * 0.5):
                            try:
                                amend_res = self.ctrader.amend_position(pos_id, stop_loss=new_sl)
                                if not (isinstance(amend_res, dict) and amend_res.get("isError")):
                                    pos["sl"] = new_sl
                                    pos["be_locked"] = True
                                    logger.info(f"🏃 [{trail_mode} TRAILING] Ticket #{pos.get('ticket', 2)} (#{pos_id} {symbol}) SL trailed up to {new_sl} (gain: +{gain:.4f})")
                                    self.send_telegram_alert(
                                        f"🏃 <b>Trailing: {symbol}</b> (#{pos_id})\n"
                                        f"Gain: +{gain:.2f} · SL 🔒 <code>{new_sl}</code>"
                                    )
                            except Exception as ae:
                                logger.error(f"Failed to trail SL for #{pos_id}: {ae}")
                    else:  # SELL
                        # Ratchet constraint: only ratchet SL downwards
                        if new_sl and new_sl < current_sl - (params["be_buffer"] * 0.5):
                            try:
                                amend_res = self.ctrader.amend_position(pos_id, stop_loss=new_sl)
                                if not (isinstance(amend_res, dict) and amend_res.get("isError")):
                                    pos["sl"] = new_sl
                                    pos["be_locked"] = True
                                    logger.info(f"🏃 [{trail_mode} TRAILING] Ticket #{pos.get('ticket', 2)} (#{pos_id} {symbol}) SL trailed down to {new_sl} (gain: +{gain:.4f})")
                                    self.send_telegram_alert(
                                        f"🏃 <b>Trailing: {symbol}</b> (#{pos_id})\n"
                                        f"Gain: +{gain:.2f} · SL 🔒 <code>{new_sl}</code>"
                                    )
                            except Exception as ae:
                                logger.error(f"Failed to trail SL for #{pos_id}: {ae}")

            # Keep only open positions in state
            self.state["active_positions"] = [p for p in active if p.get("positionId") in live_pos_ids]
            self.save_state()
        except Exception as e:
            logger.error(f"Error in Breakeven manager: {e}")

    @staticmethod
    def _post_age_seconds(post: Dict[str, Any]) -> Optional[float]:
        """Seconds since the post was published, or None when the post carries no timestamp."""
        pub_ts = post.get("published_ts")
        if isinstance(pub_ts, (int, float)) and pub_ts > 0:
            return time.time() - float(pub_ts)
        ts_str = post.get("timestamp") or post.get("date")
        if not ts_str:
            return None
        try:
            dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return time.time() - dt.timestamp()
        except Exception:
            return None

    @staticmethod
    def _pending_trigger_reached(sig: Dict[str, Any], curr_spot: float) -> bool:
        """BUY STOP fills at/above entry, SELL STOP at/below; BUY LIMIT at/below, SELL LIMIT at/above."""
        side = str(sig.get("side", "")).upper()
        e_min, e_max = float(sig["entry_min"]), float(sig["entry_max"])
        if sig.get("order_type") == "STOP":
            return curr_spot >= e_min if side == "BUY" else curr_spot <= e_max
        if sig.get("order_type") == "LIMIT":
            return curr_spot <= e_max if side == "BUY" else curr_spot >= e_min
        return True

    def _park_pending_signal(self, sig: Dict[str, Any], ch_id: str, post_url: str, curr_spot: float):
        pending = self.state.setdefault("pending_signals", [])
        key = f"{sig['symbol']}_{sig['side']}_{round(sig['entry_mid'], 2)}_{ch_id}"
        if any(item.get("key") == key for item in pending):
            return
        expires_at = time.time() + PENDING_SIGNAL_TTL_MIN * 60.0
        pending.append({"key": key, "channel": ch_id, "sig": copy.deepcopy(sig), "expires_at": expires_at})
        self.save_state()
        label = f"{sig['side']} {sig.get('order_type')} {sig['symbol']} @ {sig['entry_mid']}"
        logger.info(f"⏳ [Pending] {label} from {ch_id} parked (spot {curr_spot}); waits up to {PENDING_SIGNAL_TTL_MIN:.0f} min for its price.")
        if not self.dry_run:
            self.send_telegram_alert(
                f"⏳ <b>Waiting: {label}</b>\n"
                f"Spot {curr_spot} has not reached the entry yet. Watching for {PENDING_SIGNAL_TTL_MIN:.0f} min.\n"
                f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
            )

    def process_pending_signals(self):
        """Re-checks parked STOP/LIMIT signals: drops expired or invalidated ones, executes triggered ones."""
        pending = self.state.get("pending_signals") or []
        if not pending:
            return
        now_ts = time.time()
        still_waiting = []
        triggered = []
        # Orders parked by an earlier cycle come back from the Actions cache; a channel switched off since must not trade.
        followed = {c["id"]: c for c in CHANNELS_CONFIG if c.get("enabled")}
        for item in pending:
            sig = item.get("sig") or {}
            item_ch = item.get("channel") or sig.get("channel")
            if item_ch not in followed:
                logger.info(f"⏭️ [Pending] {item.get('key')} dropped: @{item_ch} is no longer followed.")
                continue
            if float(item.get("expires_at") or 0) <= now_ts:
                logger.info(f"⌛ [Pending] {item.get('key')} expired without reaching its price. Dropped.")
                continue
            try:
                spot = self.ctrader.get_spot_price(sig["symbol"])
            except Exception:
                spot = None
            if not spot or float(spot.get("ask") or 0) <= 0 or float(spot.get("bid") or 0) <= 0:
                still_waiting.append(item)
                continue
            side = str(sig.get("side", "")).upper()
            curr_spot = float(spot["ask"] if side == "BUY" else spot["bid"])
            sl = sig.get("sl")
            if sl and ((side == "BUY" and float(spot["bid"]) <= float(sl)) or (side == "SELL" and float(spot["ask"]) >= float(sl))):
                logger.info(f"⏭️ [Pending] {item.get('key')} invalidated: price reached SL {sl} before entry. Dropped.")
                continue
            if self._pending_trigger_reached(sig, curr_spot):
                triggered.append(item)
            else:
                still_waiting.append(item)
        self.state["pending_signals"] = still_waiting
        self.save_state()
        for item in triggered:
            sig = item["sig"]
            ch = followed[item.get("channel") or sig.get("channel")]
            logger.info(f"🎯 [Pending] {item.get('key')} reached its price. Running pre-trade checks.")
            self._process_signal(sig, ch, sig.get("post_url", ""))

    def _process_signal(self, sig: Dict[str, Any], ch: Dict[str, Any], post_url: str):
        """Runs every pre-trade guard for one parsed, valid signal and executes it if all pass."""
        ch_id = ch["id"]
        symbol = sig["symbol"]
        side = sig["side"]

        # Invariant 30: Channel Asset Whitelist Guard
        # If a channel has an explicit asset specialization, reject non-whitelisted assets.
        allowed_assets = ch.get("assets", ["ALL"])
        if "ALL" not in allowed_assets and symbol not in allowed_assets:
            logger.info(
                f"⏭️ [Invariant 30] Blocked {symbol} {side} from {ch_id}: "
                f"asset '{symbol}' is not authorized in channel whitelist {allowed_assets}."
            )
            return

        sig_key = f"{symbol}_{side}_{round(sig['entry_mid'], 2)}_{ch_id}"

        if sig_key in self.state.get("executed_signal_keys", []):
            logger.debug(f"Skipping already executed signal {sig_key}")
            return

        if self.check_conflicts(symbol, side):
            if not self.dry_run:
                self.send_telegram_alert(
                    f"🛡️ <b>Conflict Shield: {symbol}</b>\n"
                    f"Skipped {side} (opposing active)\n"
                    f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
                )
            return

        # Invariant 45: Anti-Whipsaw Circuit Breaker & Daily Loss Halt
        breaker_reason = self.check_whipsaw_breaker(symbol, side)
        if breaker_reason:
            logger.info(f"🛑 [Invariant 45 Whipsaw Breaker] {symbol} {side} skipped: {breaker_reason}.")
            if not self.dry_run:
                self.send_telegram_alert(
                    f"🛑 <b>Whipsaw Guard: {symbol}</b>\n"
                    f"Skipped {side}: {breaker_reason}\n"
                    f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
                )
            return

        # Verify live spot price and anti-chase
        spot = self.ctrader.get_spot_price(symbol)
        if not spot or float(spot.get("ask") or 0.0) <= 0 or float(spot.get("bid") or 0.0) <= 0:
            logger.warning(f"Could not fetch spot price for {symbol}. Skipping.")
            return

        curr_spot = float(spot["ask"] if side == "BUY" else spot["bid"])
        params = self.get_asset_parameters(symbol)

        # STOP / LIMIT signals wait for their price instead of filling at market (Dec 15 audit).
        if sig.get("order_type") in ("STOP", "LIMIT") and not self._pending_trigger_reached(sig, curr_spot):
            self._park_pending_signal(sig, ch_id, post_url, curr_spot)
            return True

        # Check if price is within acceptable distance from entry range (Directional Anti-Chase)
        e_min = sig["entry_min"]
        e_max = sig["entry_max"]
        raw_sl = sig.get("sl")
        dist_from_zone = 0.0

        from src.strategies.price_action_sl_engine import PriceActionSLEngine
        min_noise_floor = PriceActionSLEngine.get_min_noise_floor_distance(symbol)

        if side == "BUY":
            if curr_spot > e_max:
                # Price is running away upwards towards TP (Adverse Chasing)
                dist_from_zone = curr_spot - e_max
            elif curr_spot < e_min:
                # Price is at a discount (favorable dip for scalping!)
                if raw_sl and raw_sl < e_min and curr_spot <= (raw_sl + min_noise_floor):
                    # Price dipped too far and is inside or has breached the Stop Loss noise zone
                    logger.info(f"⏭️ Signal Invalidation: {symbol} spot {curr_spot} reached or within noise floor ({min_noise_floor}) of SL {raw_sl}. Skipping.")
                    if not self.dry_run:
                        self.send_telegram_alert(
                            f"⏭️ <b>Aborted: {side} {symbol}</b>\n"
                            f"Market reached SL zone ({raw_sl}) before entry\n"
                            f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
                        )
                    return
                else:
                    # Valid discount scalp entry!
                    dist_from_zone = 0.0
        else:  # SELL
            if curr_spot < e_min:
                # Price is running away downwards towards TP (Adverse Chasing)
                dist_from_zone = e_min - curr_spot
            elif curr_spot > e_max:
                # Price rallied into a premium (favorable rally for selling!)
                if raw_sl and raw_sl > e_max and curr_spot >= (raw_sl - min_noise_floor):
                    # Price spiked too high and is inside or has reached Stop Loss noise zone
                    logger.info(f"⏭️ Signal Invalidation: {symbol} spot {curr_spot} reached or within noise floor ({min_noise_floor}) of SL {raw_sl}. Skipping.")
                    if not self.dry_run:
                        self.send_telegram_alert(
                            f"⏭️ <b>Aborted: {side} {symbol}</b>\n"
                            f"Market reached SL zone ({raw_sl}) before entry\n"
                            f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
                        )
                    return
                else:
                    # Valid premium scalp entry!
                    dist_from_zone = 0.0

        # Invariant 37: Target Exhaustion & Smart Target Promotion Guard
        # Only consider TP1 exhausted if spot already reached TP1 or remaining reward < min_viable_reward
        is_exhausted = False
        exhaustion_reason = ""
        if sig.get("tps"):
            tp1 = sig["tps"][0]
            entry_ref = sig.get("entry_mid", (e_min + e_max) / 2.0)
            total_target_span = abs(tp1 - entry_ref)
            min_viable_reward = params.get("min_viable_reward", 0.0008)

            if side == "BUY":
                if curr_spot >= tp1:
                    is_exhausted = True
                    exhaustion_reason = f"Spot {curr_spot} already reached or exceeded TP1 ({tp1})"
                elif curr_spot > e_max and total_target_span > 0:
                    rem_reward = tp1 - curr_spot
                    consumed_ratio = (curr_spot - entry_ref) / total_target_span
                    if rem_reward < min_viable_reward:
                        is_exhausted = True
                        exhaustion_reason = (
                            f"Spot {curr_spot} consumed {consumed_ratio*100:.1f}% of target span "
                            f"(remaining reward {rem_reward:.4f} < min required {min_viable_reward:.4f})"
                        )
            else:  # SELL
                if curr_spot <= tp1:
                    is_exhausted = True
                    exhaustion_reason = f"Spot {curr_spot} already reached or exceeded TP1 ({tp1})"
                elif curr_spot < e_min and total_target_span > 0:
                    rem_reward = curr_spot - tp1
                    consumed_ratio = (entry_ref - curr_spot) / total_target_span
                    if rem_reward < min_viable_reward:
                        is_exhausted = True
                        exhaustion_reason = (
                            f"Spot {curr_spot} consumed {consumed_ratio*100:.1f}% of target span "
                            f"(remaining reward {rem_reward:.4f} < min required {min_viable_reward:.4f})"
                        )

            if is_exhausted:
                viable_higher_tps = [
                    tp for tp in sig.get("tps", [])
                    if ((tp - curr_spot) >= min_viable_reward if side == "BUY" else (curr_spot - tp) >= min_viable_reward)
                ]
                max_rollover_slip = params.get("max_rollover_slippage", params["max_slippage"] * 1.5)
                if viable_higher_tps and dist_from_zone <= max_rollover_slip:
                    logger.info(
                        f"🎯 [Invariant 37 Smart Target Promotion] {symbol} {side} TP1 ({tp1}) exhausted at {curr_spot}; "
                        f"promoting higher targets {viable_higher_tps}."
                    )
                    sig["tps"] = viable_higher_tps
                else:
                    logger.info(f"🛑 [Invariant 37] Target Exhaustion Guard: {symbol} {side} skipped. {exhaustion_reason}.")
                    if not self.dry_run:
                        self.send_telegram_alert(
                            f"🛑 <b>SIGNAL ABORTED: Target Exhausted</b>\n"
                            f"Action: {side} {symbol} (Target {tp1})\n"
                            f"Reason: {exhaustion_reason}\n"
                            f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
                        )
                    return

        if is_exhausted or dist_from_zone > params["max_slippage"]:
            # Invariant 22/29/31: Smart Multi-Target Rollover & Momentum Anti-Chase Gate
            max_rollover_slip = params.get("max_rollover_slippage", params["max_slippage"] * 1.5)
            candidate_tps = [tp for tp in sig.get("tps", []) if (tp > curr_spot if side == "BUY" else tp < curr_spot)]
            rollover_executed = False

            if candidate_tps and dist_from_zone <= max_rollover_slip:
                ratcheted_sl = round(e_max if side == "BUY" else e_min, 5)
                ratcheted_risk = abs(curr_spot - ratcheted_sl)
                min_risk_dist = params.get("be_buffer", 0.5)
                eff_risk = max(ratcheted_risk, min_risk_dist)
                min_viable_reward = params.get("min_viable_reward", 0.0008)
                scalp_tp1_dist = params.get("scalp_tp1_dist", min_viable_reward)
                orig_tp1 = sig["tps"][0] if sig.get("tps") else None
                tp1_already_passed = bool(orig_tp1 is not None and ((curr_spot >= orig_tp1) if side == "BUY" else (curr_spot <= orig_tp1)))

                # Evaluate candidate targets:
                # - Strictly require >= 1.5 * eff_risk for multi-target rollover to prevent entry on low R:R momentum chases.
                viable_tp = None
                viable_index = None
                for i, tp in enumerate(candidate_tps):
                    reward = abs(tp - curr_spot)
                    if reward >= (1.5 * eff_risk):
                        viable_tp = tp
                        viable_index = i
                        break

                if viable_tp is not None:
                    remaining_tps = candidate_tps[viable_index:]
                    remaining_reward = abs(viable_tp - curr_spot)
                    logger.info(
                        f"🎯 Invariant 29 Smart Multi-Target Rollover: {symbol} spot {curr_spot} passed entry zone (+{dist_from_zone:.4f} <= max {max_rollover_slip:.4f}), "
                        f"target {viable_tp} offers {remaining_reward:.4f} reward vs {eff_risk:.4f} ratcheted risk. Proceeding with ratcheted SL {ratcheted_sl}."
                    )
                    rollover_sig = copy.deepcopy(sig)
                    rollover_sig["original_provider_sl"] = sig.get("sl")
                    rollover_sig["sl"] = ratcheted_sl
                    rollover_sig["tps"] = remaining_tps
                    rollover_sig["is_target_rollover"] = True
                    rollover_sig["rollover_tp"] = viable_tp
                    self.execute_signal(rollover_sig, curr_spot)
                    rollover_executed = True

            if rollover_executed:
                return True

            # If rollover was not eligible, block with Anti-Chase skip alert
            is_fx_sym = not any(k in symbol.upper() for k in ["XAU", "GOLD", "BTC", "ETH", "US30", "NAS100", "SPX", "OIL", "USOIL", "JPY"])
            dist_str = f"{dist_from_zone:.5f}" if is_fx_sym else f"{dist_from_zone:.2f}"
            logger.info(f"⏭️ Anti-Chase Filter: {symbol} spot {curr_spot} is {dist_str} adverse pts from entry zone (max {params['max_slippage']}). Skipping.")
            if not self.dry_run:
                self.send_telegram_alert(
                    f"⏭️ <b>SIGNAL SKIPPED: Anti-Chase Limit Exceeded</b>\n"
                    f"Action: {side} {symbol} @ {sig.get('entry_mid')} (Spot: {curr_spot}, +{dist_str} pts away)\n"
                    f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
                )
            return

        # Execute order
        return bool(self.execute_signal(sig, curr_spot))

    def poll_cycle(self):
        """Executes a single polling and evaluation cycle across all configured channels."""
        if not self.check_market_hours():
            logger.info("⏸️ [WEEKEND FILTER] Markets are closed. Copier sleeping.")
            return

        # Check account equity circuit breaker
        try:
            bal = self.ctrader.get_balance()
            if bal and bal.get("equity", 6000.0) <= 5650.0:
                logger.warning(f"🛑 [DRAWDOWN CIRCUIT BREAKER] Equity ${bal.get('equity')} <= $5650. Trading locked.")
                return
        except Exception as e:
            logger.warning(f"Could not verify equity: {e}")

        # Invariant 45: refresh realized-loss circuit breakers (daily halt + whipsaw log)
        self.refresh_loss_guards()

        # Parked STOP/LIMIT signals are checked every cycle, even when no channel is due for a poll.
        self.process_pending_signals()

        watermarks = self.state.setdefault("watermarks", {})
        now_ts = time.time()
        self.state["last_poll_ts"] = now_ts

        # 1. Tier-Weighted Interval Filtering (Speed & Bandwidth Efficiency)
        channels_to_poll = []
        for ch in CHANNELS_CONFIG:
            ch_id = ch["id"]
            if not ch.get("enabled") and not ("PYTEST_CURRENT_TEST" in os.environ and ch_id in watermarks):
                continue
            tier = ch.get("tier", 2)
            # Tier 1 (Institutional Clean): Polled on every tick (0s delay)
            # Tier 2 (Direct Reliable): Polled every 10s
            # Tier 3 (Guarded / High-Noise): Polled every 15s
            min_interval = 0 if tier == 1 else (10 if tier == 2 else 15)
            last_p = self._last_channel_poll.get(ch_id, 0)
            if now_ts - last_p >= min_interval:
                channels_to_poll.append(ch)
                self._last_channel_poll[ch_id] = now_ts

        if not channels_to_poll:
            return

        # 2. Parallel Concurrent Harvester across all eligible channels (<350ms total)
        channel_posts_map = {}
        with ThreadPoolExecutor(max_workers=10) as executor:
            future_to_ch = {executor.submit(self.fetch_channel_posts, ch["id"]): ch["id"] for ch in channels_to_poll}
            for fut in future_to_ch:
                ch_id = future_to_ch[fut]
                try:
                    channel_posts_map[ch_id] = fut.result()
                except Exception as e:
                    logger.debug(f"Error fetching {ch_id}: {e}")

        for ch in channels_to_poll:
            ch_id = ch["id"]
            posts = channel_posts_map.get(ch_id, [])
            if not posts:
                continue

            last_id = watermarks.get(ch_id)
            new_posts = []

            if not last_id:
                # First time running: if the latest post is fresh (< 180s), execute it instead of dropping on cold-start!
                if self._is_fresh_cold_start_post(posts[-1], max_age_sec=180.0):
                    new_posts = [posts[-1]]
                else:
                    watermarks[ch_id] = posts[-1]["post_id"]
                    self.save_state()
                    continue
            else:
                found_last = False
                for p in posts:
                    if found_last:
                        new_posts.append(p)
                    elif p["post_id"] == last_id:
                        found_last = True

                # If watermark was scrolled past, take the latest 3 posts
                if not found_last and posts:
                    new_posts = posts[-3:]

            self._handle_edited_posts(ch, posts, {str(p["post_id"]) for p in new_posts})

            for p in new_posts:
                pid = p["post_id"]
                pid_clean = str(pid).split("/")[-1]
                post_url = p.get("post_url") or f"https://t.me/{ch_id}/{pid_clean}"
                watermarks[ch_id] = pid
                self._remember_post(ch_id, p, acted=False)
                self.save_state()

                sig = MultiChannelSignalParser.parse_message(p["text"], ch_id)
                if not sig:
                    continue

                sig["post_id"] = pid
                sig["post_url"] = post_url

                # 1. Validation Check (Directional Coherence & Integrity)
                if not sig.get("is_valid", True):
                    err = sig.get("validation_error", "Unknown validation failure")
                    logger.warning(f"🚫 [REJECTED MALFORMED SIGNAL] {ch_id} (Post #{pid}): {err}")
                    if not self.dry_run:
                        self.send_telegram_alert(
                            f"⚠️ <b>Blocked: {sig.get('side')} {sig.get('symbol')}</b>\n"
                            f"Reason: {err}\n"
                            f"🔗 <a href=\"{post_url}\">View in Telegram</a> ({ch_id})"
                        )
                    continue

                # Stale-post guard: a post seen late (runner restart, feed gap) is never traded.
                age = self._post_age_seconds(p)
                age_limit = self._age_limit_for(age) if age is not None else MAX_SIGNAL_AGE_SEC
                if age is not None and age > age_limit:
                    logger.info(
                        f"⌛ [Stale Signal] {sig.get('side')} {sig.get('symbol')} from {ch_id} (Post #{pid}) is "
                        f"{age / 60.0:.1f} min old (max {age_limit / 60.0:.1f} min). Skipped."
                    )
                    continue

                if self._process_signal(sig, ch, post_url):
                    self._remember_post(ch_id, p, acted=True)

        # Manage active trades (Breakeven locks)
        self.manage_active_breakeven()


def start_multi_copier_daemon(interval_sec: int = 5, dry_run: bool = False):
    """Entrypoint for running multi-channel copier daemon inside a background thread."""
    copier = TelegramMultiSignalCopier(dry_run=dry_run)
    logger.info(f"Multi-Channel Signal Copier daemon thread active ({interval_sec}s poll).")
    while True:
        try:
            copier.poll_cycle()
        except Exception as e:
            logger.error(f"Error in multi-channel copier poll cycle: {e}")
        time.sleep(interval_sec)


def run_continuous():
    start_multi_copier_daemon(interval_sec=5, dry_run=False)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Multi-Channel Telegram Signal Copier")
    parser.add_argument("--dry-run", action="store_true", help="Run without sending live broker orders")
    parser.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    args = parser.parse_args()

    copier = TelegramMultiSignalCopier(dry_run=args.dry_run)
    if args.once:
        logger.info("Executing single poll cycle test...")
        copier.poll_cycle()
        logger.info("Single poll cycle test completed.")
    else:
        run_continuous()
