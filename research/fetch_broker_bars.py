"""
Research only: downloads 1-minute bid bars from the cTrader broker for the given symbols and date range,
plus the broker's symbol list, for the Telegram channel study. Places no orders and reads no account data.

Usage: python research/fetch_broker_bars.py --symbols XAUUSD:M_1,EURUSD:M_5 --days 90 --out research_out
Bars are written as gzipped CSV (utc_minute,open,high,low,close) per symbol, named <SYMBOL>_<PERIOD>.csv.gz.
"""
import argparse
import csv
import gzip
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.integrations.ctrader_mcp_client import CTraderMCPClient  # noqa: E402

DIV = 100000.0
CHUNK_MIN = 100  # the broker returns at most ~100 bars per get_trendbars request
# Signal names -> this broker's symbol names
BROKER_NAME = {"US30": "US 30", "NAS100": "US TECH 100", "SPX500": "US 500", "UK100": "UK 100",
               "GER40": "GERMANY 40", "USOIL": "XTIUSD", "UKOIL": "XBRUSD"}


MINUTES = {"M_1": 1, "M_5": 5, "M_15": 15}


def fetch_chunk(client, sym_id, start_ms, end_ms, period="M_1"):
    raw = client.call_tool("get_trendbars", {"symbolId": sym_id, "period": period,
                                             "fromTimestamp": str(start_ms), "toTimestamp": str(end_ms)})
    data = client._parse_content_json(raw)
    if not isinstance(data, dict):
        return None
    return data.get("trendbars") or []


def bar_row(b):
    minute = b.get("utcTimestampInMinutes")
    if minute is None and b.get("timestamp"):
        minute = int(b["timestamp"]) // 60000
    if minute is None:
        return None
    low = float(b.get("low") or 0)
    if "open" in b and "high" in b and "close" in b:
        o, h, c = float(b["open"]), float(b["high"]), float(b["close"])
    else:
        o = low + float(b.get("deltaOpen") or 0)
        h = low + float(b.get("deltaHigh") or 0)
        c = low + float(b.get("deltaClose") or 0)
    return int(minute), o / DIV, h / DIV, low / DIV, c / DIV


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", required=True)
    ap.add_argument("--days", type=float, default=90)
    ap.add_argument("--out", default="research_out")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    client = CTraderMCPClient()
    symbols = client.get_symbols()
    (out / "broker_symbols.json").write_text(json.dumps(symbols, indent=1), encoding="utf-8")
    s_map = {s["symbolName"].upper(): s["symbolId"] for s in symbols if "symbolName" in s}
    print(f"broker lists {len(s_map)} symbols", flush=True)

    end_ms = int(time.time() // 60 * 60 * 1000)
    start_ms = end_ms - int(args.days * 86400 * 1000)
    report = {}
    for item in [s.strip().upper() for s in args.symbols.split(",") if s.strip()]:
        sym, _, period = item.partition(":")
        period = period if period in MINUTES else "M_1"
        step = CHUNK_MIN * MINUTES[period]
        sym_id = s_map.get(BROKER_NAME.get(sym, sym))
        if not sym_id:
            report[sym] = "not offered by broker"
            print(f"{sym}: not offered by broker", flush=True)
            continue
        rows = {}
        t, failures = start_ms, 0
        while t < end_ms:
            t_end = min(end_ms, t + step * 60000)
            bars = None
            for attempt in range(4):
                bars = fetch_chunk(client, sym_id, t, t_end, period)
                if bars is not None:
                    break
                time.sleep(2 * (attempt + 1))
            if bars is None:
                failures += 1
            else:
                for b in bars:
                    r = bar_row(b)
                    if r:
                        rows[r[0]] = r
            t = t_end
            time.sleep(0.05)
        with gzip.open(out / f"{sym}_{period.replace('_', '')}.csv.gz", "wt", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["utc_minute", "open", "high", "low", "close"])
            for k in sorted(rows):
                w.writerow(rows[k])
        report[sym] = f"{len(rows)} {period} bars, {failures} failed request(s)"
        print(f"{sym}: {report[sym]}", flush=True)
    (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
