"""
ORCHESTRATOR — runs the three agents in order, once a week.

    Gatherer  ->  Analyst  ->  Trader  ->  Analyst (report)  ->  save files

Run it with:  python -m sim.run_weekly
GitHub runs this automatically every Saturday (see .github/workflows/weekly.yml).
"""
import json
import math
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from . import config as C
from . import agent_analyst as analyst
from . import agent_trader as trader
from .agent_gather import YahooProvider

DATA = Path("data")
DOCS = Path("docs")
STATE_FILE = DATA / "state.json"
HISTORY_FILE = DATA / "history.csv"
TRADES_FILE = DATA / "trades.csv"
BENCH_TICKERS = sorted({t for b in C.BENCHMARKS for t in b["weights"]})


def _ccy(ticker):
    return "CAD" if ticker.endswith(".TO") else "USD"


def load_state():
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else None


def run(provider=None, today=None):
    provider = provider or YahooProvider()
    today = pd.Timestamp(today or date.today()).normalize()
    state = load_state()
    DATA.mkdir(exist_ok=True)
    (DATA / "rankings").mkdir(exist_ok=True)
    DOCS.mkdir(exist_ok=True)

    # --- 1. GATHER ---
    universe = provider.get_universe()
    held = set()
    if state:
        for p in state["portfolios"]:
            held |= set(p["positions"])
    tickers = sorted(set(universe["ticker"]) | held | set(BENCH_TICKERS) | {C.FX_TICKER})
    since = (pd.Timestamp(state["last_date"]) - timedelta(days=5)) if state else today - timedelta(days=21)
    closes, divs = provider.get_prices(tickers, since.date(), (today + timedelta(days=1)).date())
    splits = provider.get_splits() if hasattr(provider, "get_splits") else pd.DataFrame()

    # The "as of" date is the latest day with an FX rate and both benchmark prices.
    needed = [c for c in [C.FX_TICKER] + BENCH_TICKERS if c in closes]
    valid = closes[needed].dropna()
    if valid.empty:
        raise RuntimeError("No usable prices returned — data source may be down.")
    as_of = valid.index.max()
    as_of_s = as_of.strftime("%Y-%m-%d")

    # Only end-of-week closes count (Friday, or Thursday when Friday is a holiday).
    # A manual run on a Tuesday therefore does nothing instead of adding a fake week.
    if as_of.weekday() < 3:
        print(f"[run] Latest close is {as_of_s} (mid-week) — waiting for the Friday close.")
        return state

    if state:
        week = round((as_of - pd.Timestamp(state["start_date"])).days / 7)
        if week <= state["last_week"]:
            print(f"[run] Week of {as_of_s} already processed — nothing to do.")
            return state
    else:
        week = 0

    fx = float(closes.loc[as_of, C.FX_TICKER])
    last = closes.loc[:as_of].ffill().iloc[-1]
    prices = {t: float(v) for t, v in last.items() if pd.notna(v) and v > 0}
    if state:                                            # holdings with no fresh price keep their last one
        for t, v in state.get("last_price", {}).items():
            prices.setdefault(t, v)

    fundamentals = provider.get_fundamentals(list(universe["ticker"]))

    # --- 2. ANALYZE (rank) ---
    ranking = analyst.rank(fundamentals, universe, pd.Series(prices), fx)
    n_ca = int((ranking["market"] == "CA").sum()) if len(ranking) else 0
    if len(ranking) < C.MIN_ELIGIBLE_TOTAL or n_ca < C.MIN_ELIGIBLE_CA:
        raise RuntimeError(f"Only {len(ranking)} stocks ({n_ca} Canadian) had usable analyst data — "
                           "data source looks broken this week. Stopping without trading.")
    ranking.to_csv(DATA / "rankings" / f"{as_of_s}.csv", index=False)
    names = dict(state.get("names", {})) if state else {}
    names.update(dict(zip(fundamentals["ticker"], fundamentals["name"])))
    names.setdefault("SPY", "SPDR S&P 500 ETF")
    names.setdefault("XIC.TO", "iShares Core S&P/TSX Capped Composite ETF")
    names.setdefault("XEQT.TO", "iShares Core Equity ETF Portfolio")
    ccys = {t: _ccy(t) for t in prices}
    print(f"[analyst] {len(ranking)} stocks passed the filters "
          f"({(ranking['market'] == 'CA').sum()} Canadian)")

    # Insider buying (only fetched if some portfolio uses it). None = data unusable this week.
    insider = None
    if any(s.get("signal") == "insider" for s in C.STRATEGIES) and hasattr(provider, "get_insider"):
        raw, coverage = provider.get_insider(list(universe["ticker"]))
        if coverage >= C.INSIDER_MIN_COVERAGE:
            buys = analyst.filter_insider_buys(raw, as_of)
            (DATA / "insider").mkdir(exist_ok=True)
            buys.to_csv(DATA / "insider" / f"{as_of_s}.csv", index=False)
            insider = {w: analyst.insider_picks(buys, universe, prices, w, fx) for w in ("mix", "ca")}
            print(f"[analyst] insider buying: {len(insider['mix'])} companies "
                  f"({len(insider['ca'])} Canadian) from {len(buys)} qualifying purchases")
        else:
            print(f"[analyst] insider data answered for only {coverage:.0%} of stocks — "
                  "insider portfolios will not trade this week")

    # --- 3. TRADE ---
    log = []
    if state is None:
        state = {"start_date": as_of_s, "portfolios": []}
    else:
        apply_split_corrections(state, log)
        # Stock splits since last week: same value, more shares (e.g. 8-for-1 -> shares x 8).
        if len(splits):
            sw = splits.loc[(splits.index > pd.Timestamp(state["last_date"])) & (splits.index <= as_of)]
            for t in sw.columns:
                ratios = [float(v) for v in sw[t] if pd.notna(v) and v > 0]
                if ratios:
                    ratio = math.prod(ratios)
                    print(f"[trader] stock split {t} {ratio:g}:1 — adjusting share counts")
                    for p in state["portfolios"]:
                        trader.apply_split(p, t, ratio, as_of_s, log)
        div_window = divs.loc[(divs.index > pd.Timestamp(state["last_date"])) & (divs.index <= as_of)]
        per_share = div_window.sum().to_dict() if len(div_window) else {}
        for p in state["portfolios"]:
            trader.credit_dividends(p, per_share, as_of_s, log)

    # Portfolios added to config.py later start today with their own $100,000.
    existing = {p["id"] for p in state["portfolios"]}
    for s in C.STRATEGIES:
        if s["id"] not in existing:
            state["portfolios"].append(trader.new_strategy(s, week, as_of_s))
    for b in C.BENCHMARKS:
        if b["id"] not in existing:
            state["portfolios"].append(trader.new_benchmark(b, week, as_of_s))
    for p in state["portfolios"]:                     # older state files lack these fields
        p.setdefault("start_week", 0)
        p.setdefault("start_date", state["start_date"])
        p["fees"].setdefault("spread", 0.0)

    for p in state["portfolios"]:
        if p["kind"] == "strategy":
            if (week - p["start_week"]) % p["every_weeks"] != 0:
                continue
            if p.get("signal") == "insider":
                if insider is None:
                    print(f"[trader] {p['id']}: no usable insider data, holding as is")
                    continue
                w = analyst.insider_weights(insider[p["universe"]], p["fill"])
                w = {t: v for t, v in w.items() if t in prices}
                tot = sum(w.values())
                w = {t: v / tot for t, v in w.items()}
                trader.rebalance(p, list(w), prices, ccys, fx, as_of_s, log, weights=w)
            else:
                targets = [t for t in analyst.targets_for(ranking, p["universe"], p.get("sector_cap"))
                           if t in prices]
                trader.rebalance(p, targets, prices, ccys, fx, as_of_s, log)
        elif not p["positions"]:
            trader.setup_benchmark(p, prices, ccys, fx, as_of_s, log)
        else:
            trader.reinvest_benchmark_cash(p, prices, ccys, fx, as_of_s, log)

    # --- 4. REPORT ---
    state.update(last_date=as_of_s, last_week=week, fx=fx, names=names,
                 last_price={t: prices[t] for p in state["portfolios"] for t in p["positions"]})
    rows = []
    for p in state["portfolios"]:
        total, _ = analyst.portfolio_report(p, prices, fx, ranking, names)
        rows.append({"date": as_of_s, "week": week, "portfolio": p["id"], "value_cad": round(total, 2),
                     "cash_cad": round(p["cash"]["CAD"] + p["cash"]["USD"] * fx, 2),
                     "fx_fees_cad": round(p["fees"]["fx"], 2),
                     "spread_fees_cad": round(p["fees"]["spread"], 2), "n_trades": p["n_trades"],
                     "n_positions": len(p["positions"])})
    _append_csv(HISTORY_FILE, rows)
    _append_csv(TRADES_FILE, log)
    STATE_FILE.write_text(json.dumps(state, indent=1))
    write_dashboard_data(state, prices, fx, ranking, names, week, insider)
    print(f"[run] Week {week} ({as_of_s}) done — {len(log)} transactions logged.")
    return state


def apply_split_corrections(state, log):
    """One-time repair for splits that happened before split handling existed
    (config.SPLIT_CORRECTIONS). Runs before anything else in the week, while
    state still holds the previous week's prices and exchange rate.
      - still held: the pre-split share count is multiplied by the ratio;
      - already sold: it was sold at the post-split price but with the
        pre-split share count, so the missing proceeds are credited to cash.
    The history row(s) from the split date on are corrected by the same amount."""
    done = set(state.setdefault("corrections_applied", []))
    todo = [c for c in getattr(C, "SPLIT_CORRECTIONS", []) if f"{c['ticker']}@{c['date']}" not in done]
    if not todo:
        return
    trades = pd.read_csv(TRADES_FILE) if TRADES_FILE.exists() else pd.DataFrame(
        columns=["date", "portfolio", "action", "ticker", "shares", "price", "currency"])
    hist = pd.read_csv(HISTORY_FILE) if HISTORY_FILE.exists() else None
    fx = state.get("fx", 1.0)
    for c in todo:
        t, r, d = c["ticker"], float(c["ratio"]), c["date"]
        for p in state["portfolios"]:
            rows = trades[(trades["portfolio"] == p["id"]) & (trades["ticker"] == t) & (trades["date"] >= d)]
            delta_cad = 0.0
            pos = p["positions"].get(t)
            if pos:
                pre = pos["shares"] - rows.loc[rows["action"] == "BUY", "shares"].sum()
                if pre > 1e-9:
                    pos["shares"] += pre * (r - 1)
                    k = fx if pos["ccy"] == "USD" else 1.0
                    delta_cad += pre * (r - 1) * state.get("last_price", {}).get(t, 0.0) * k
            for _, s in rows[rows["action"] == "SELL"].iterrows():
                k = fx if s["currency"] == "USD" else 1.0
                gross = s["shares"] * (r - 1) * s["price"]
                cost = gross * C.SPREAD_COST
                p["cash"][s["currency"]] += gross - cost
                p["fees"]["spread"] = p["fees"].get("spread", 0.0) + cost * k
                delta_cad += (gross - cost) * k
            if delta_cad:
                trader._log(log, d, p, f"SPLIT FIX {r:g}:1", t, 0.0, 0.0, pos["ccy"] if pos else "USD", delta_cad)
                if hist is not None:
                    m = (hist["portfolio"] == p["id"]) & (hist["date"] >= d)
                    hist.loc[m, "value_cad"] = (hist.loc[m, "value_cad"] + delta_cad).round(2)
                print(f"[trader] {p['id']}: corrected {t} split of {d}, +${delta_cad:,.0f} CAD")
        done.add(f"{t}@{d}")
    state["corrections_applied"] = sorted(done)
    if hist is not None:
        hist.to_csv(HISTORY_FILE, index=False)


def _append_csv(path, rows):
    if not rows:
        return
    df = pd.DataFrame(rows)
    if path.exists():                      # rewrite in full so new columns line up with old rows
        df = pd.concat([pd.read_csv(path), df], ignore_index=True)
    df.to_csv(path, index=False)


def write_dashboard_data(state, prices, fx, ranking, names, week, insider=None):
    hist = pd.read_csv(HISTORY_FILE)
    trades = pd.read_csv(TRADES_FILE) if TRADES_FILE.exists() else pd.DataFrame()
    start = pd.Timestamp(state["start_date"])
    bench_hist = dict(zip(hist.loc[hist["portfolio"] == "BENCH", "date"],
                          hist.loc[hist["portfolio"] == "BENCH", "value_cad"]))
    bench_now = bench_hist.get(state["last_date"])
    out_p = []
    for p in state["portfolios"]:
        total, holdings = analyst.portfolio_report(p, prices, fx, ranking, names)
        h = hist[hist["portfolio"] == p["id"]]
        nxt = None
        if p["kind"] == "strategy":
            k = week + 1
            while (k - p["start_week"]) % p["every_weeks"]:
                k += 1
            nxt = (start + timedelta(days=7 * k)).strftime("%Y-%m-%d")
            if p.get("signal") == "insider":
                if insider is None:                      # no fresh data: nothing is flagged to sell
                    keep = {hd["ticker"] for hd in holdings}
                else:
                    picks = insider[p["universe"]]
                    keep = set(analyst.insider_weights(picks, p["fill"]))
                    irank = dict(zip(picks["ticker"], picks["rank"]))
                for hd in holdings:
                    hd["rank"] = None if insider is None else irank.get(hd["ticker"])
            else:
                keep = set(analyst.targets_for(ranking, p["universe"], p.get("sector_cap")))
            for hd in holdings:
                hd["in_target"] = hd["ticker"] in keep
        # The 50/50 benchmark's return over the same period as this portfolio,
        # so portfolios that started later are compared fairly.
        b0 = bench_hist.get(p["start_date"])
        bench_same = (bench_now / b0 - 1) if (b0 and bench_now) else None
        if p["start_date"] == state["start_date"] and bench_now:
            bench_same = bench_now / C.INITIAL_CASH_CAD - 1
        out_p.append({
            "id": p["id"], "name": p["name"], "kind": p["kind"],
            "universe": p.get("universe"), "every_weeks": p.get("every_weeks"),
            "sector_cap": p.get("sector_cap"), "signal": p.get("signal"),
            "reference": p.get("reference", False),
            "start_date": p["start_date"], "start_week": p["start_week"],
            "value": round(total, 2),
            "return_pct": round(total / C.INITIAL_CASH_CAD - 1, 5),
            "bench_same_period": round(bench_same, 5) if bench_same is not None else None,
            "cash_cad": round(p["cash"]["CAD"], 2), "cash_usd": round(p["cash"]["USD"], 2),
            "fx_fees": round(p["fees"]["fx"], 2), "spread_fees": round(p["fees"]["spread"], 2),
            "n_trades": p["n_trades"],
            "last_rebalance": p.get("last_rebalance"), "next_rebalance": nxt,
            "history": [[d, v] for d, v in zip(h["date"], h["value_cad"])],
            "holdings": holdings,
        })
    top = ranking.head(C.TOP_N)
    ca = ranking[ranking["market"] == "CA"].head(C.TOP_N)

    def rows(df):
        return [{"rank": int(r["rank"]), "ticker": r["ticker"], "name": r["name"], "market": r["market"],
                 "rec_mean": round(float(r["rec_mean"]), 2), "n_analysts": int(r["n_analysts"]),
                 "upside": round(float(r["upside"]), 4), "score": round(float(r["score"]), 4)}
                for _, r in df.iterrows()]

    data = {
        "as_of": state["last_date"], "start_date": state["start_date"], "week": week,
        "fx": round(fx, 4), "settings": {"fx_cost": C.FX_COST, "spread_cost": C.SPREAD_COST,
                                         "n_hold": C.N_HOLD, "initial": C.INITIAL_CASH_CAD},
        "portfolios": out_p, "top_mix": rows(top), "top_ca": rows(ca),
        "insider": None if insider is None else {
            w: [{"rank": int(r["rank"]), "ticker": r["ticker"], "name": names.get(r["ticker"], r["ticker"]),
                 "market": r["market"], "buyers": int(r["buyers"]), "n_buys": int(r["n_buys"]),
                 "value_cad": round(float(r["value_cad"]), 0), "last_buy": r["last_buy"]}
                for _, r in insider[w].head(C.N_HOLD).iterrows()]
            for w in ("mix", "ca")},
        "recent_trades": trades.tail(300).fillna("").to_dict("records") if len(trades) else [],
    }
    (DOCS / "data.json").write_text(json.dumps(_clean(data)))


def _clean(o):
    """JSON can't hold NaN — replace with null."""
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if hasattr(o, "item"):                               # numpy scalar -> python
        return _clean(o.item())
    return o


if __name__ == "__main__":
    run()
