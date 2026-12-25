"""Command line: python -m nse_ranker <command>"""
import argparse
import json
import sys
import textwrap
from collections import Counter
from datetime import date, timedelta

from . import results as reported_eps
from . import backtest, export, insights, llm, news, opinion, prices, ranking, review, serve, site, store, supabase
from .sources import financials
from .watchlist import load_watchlist, rankable

STALE_AFTER_DAYS = 4   # warn if the newest price is older than this


def show_watchlist():
    """Print how many stocks have each status, then one line per stock."""
    stocks = load_watchlist()
    counts = Counter(stock["status"] for stock in stocks)
    print(f"{len(stocks)} instruments: {counts['rank']} rank, {counts['watch']} watch, {counts['out']} out")
    print(f"rankable() returned {len(rankable(stocks))} stocks (should be {counts['rank']})")
    print()
    for stock in stocks:
        z = (stock.get("ziidi") or {}).get("availability", "unknown")
        print(f"{stock['ticker']:<8} {stock['status']:<6} {stock['currency']}  "
              f"ziidi:{z:<13} {stock['sector']:<28} {stock['name']}")


def show_prices_status(db):
    rows, tickers, first, last = store.summary(db)
    print(f"{rows:,} price rows for {tickers} tickers, {first} to {last}")
    print()
    print("Last 12 months, per watchlist stock (excluding 'out'):")
    print(f"{'ticker':<8} {'days':>5} {'traded':>7}  last date")
    for item in prices.coverage(db):
        print(f"{item['ticker']:<8} {item['days']:>5} {item['traded_days']:>7}  {item['last'] or '-'}")


def _cell(score):
    return f"{score:4.0f}" if score is not None else "   -"


def full_ranking(db, use_ai, today):
    """Formula ranking plus, with use_ai, Gemini Hydrogen tagging/results and Gemini Neon (High) review."""
    ai_problem = None
    models = llm.model_summary()
    if use_ai:
        try:
            print(f"{models['extraction']} is reading new articles...")
            read, kept = insights.tag_pending(db, load_watchlist(), today=today, progress=lambda m: print(m))
            if not read:
                print("  no new articles")
            reported_eps.read_results(
                db, load_watchlist(), (today - timedelta(days=400)).isoformat(),
                today=today, progress=lambda m: print(m),
            )
        except llm.AIError as error:
            ai_problem = str(error)
    results_list, tags_by_ticker, readings = ranking.rank(db, today)
    ranked = [r for r in results_list if r["score"] is not None]
    verdicts = {}
    if use_ai and not ai_problem:
        try:
            verdicts = review.review(db, ranked, tags_by_ticker, readings)
        except llm.AIError as error:
            ai_problem = str(error)
    formula_position = {r["ticker"]: i for i, r in enumerate(ranked, 1)}
    ranked = review.final_order(ranked, verdicts) if verdicts else ranked
    return {"results": results_list, "ranked": ranked, "verdicts": verdicts, "formula_position": formula_position,
            "tags_by_ticker": tags_by_ticker, "readings": readings, "ai_problem": ai_problem}


def show_ranking(db, top, save, use_ai):
    """Print the ranked list with factor scores, data coverage, Gemini Neon review, and exclusions."""
    today = date.today()
    run = full_ranking(db, use_ai, today)
    results_list, ranked, verdicts = run["results"], run["ranked"], run["verdicts"]
    formula_position, tags_by_ticker, readings = run["formula_position"], run["tags_by_ticker"], run["readings"]
    ai_problem = run["ai_problem"]
    before = ranking.previous_positions(db, today.isoformat())
    if save:
        ranking.save_run(db, ranked + [r for r in results_list if r["score"] is None], today.isoformat())

    newest = max(r["price_date"] for r in results_list) if results_list else "-"
    print()
    print(f"NSE ranking, {today:%d %b %Y}  (prices up to {newest})")
    print("A research tool, not financial advice.")
    if newest != "-" and (today - date.fromisoformat(newest)).days > STALE_AFTER_DAYS:
        print(f"! Prices are more than {STALE_AFTER_DAYS} days old: run `prices update` after 15:30.")
    if ai_problem:
        print(f"! Gemini review skipped: {ai_problem}")
    elif not use_ai:
        print("Formula order only (--no-ai).")
    print()
    print(f"{'#':>3}  {'Ticker':<6} {'Score':>5} {'Cov':>4}  {'Mom':>4} {'Val':>4} {'Div':>4} {'Qua':>4} {'Risk':>4}"
          f" {'News':>4} {'Opin':>4}  {'Price':>9}  {'Formula':>7}  {'vs last':>7}  Hold")
    for position, r in enumerate(ranked[:top], 1):
        f = r["factors"]
        cov = f"{round(r.get('coverage', 1.0) * 100):>3}%"
        since_last = "new" if r["ticker"] not in before else f"{before[r['ticker']] - position:+d}"
        print(f"{position:>3}  {r['ticker']:<6} {r['score']:5.1f} {cov}  {_cell(f['momentum'])} {_cell(f['value'])} "
              f"{_cell(f['dividend'])} {_cell(f['quality'])} {_cell(f['risk'])} {_cell(f['news'])} "
              f"{_cell(f['opinion'])}  {r['price']:>9,.2f}  {'#' + str(formula_position[r['ticker']]):>7}"
              f"  {since_last:>7}  {r['hold'] or '-'}")
        print(f"{'':6}{r['name']}. Formula: " + ("; ".join(r["reasons"]) or "no standout factor"))
        verdict = verdicts.get(r["ticker"])
        if verdict:
            actual_move = formula_position[r["ticker"]] - position
            moved = (f" Gemini review shifted rank {abs(actual_move)} place{'s' if abs(actual_move) > 1 else ''} "
                     f"{'up' if actual_move > 0 else 'down'}." if actual_move else "")
            text = f"Does it make sense to buy? {verdict['case'].capitalize()} case.{moved} {verdict['explanation']}"
            print(textwrap.fill(text, width=110, initial_indent=" " * 6, subsequent_indent=" " * 6))
            news_ids = [e for e in verdict["evidence"] if e.startswith("N")]
            for tag in tags_by_ticker.get(r["ticker"], []):
                if f"N{tag['id']}" in news_ids:
                    print(f"{'':8}N{tag['id']} {tag['published'][:10]} {tag['title'][:70]}  {tag['url']}")
        print()
    if len(ranked) > top:
        print(f"... and {len(ranked) - top} more (use --top {len(ranked)} to see all).")
        print()
    print("Hold: a guide from what drives each score (momentum, earnings growth and calm prices 6-12 months,")
    print("cheapness and dividends 12+ months). Under Ziidi Trader (~3.0-3.7% round-trip), holds under 6 months")
    print("lose their edge to fees; use a rank buffer (keep holdings while in the top half) to cut turnover.")
    print("Formula: neutral-shrunk score (missing factors pull toward 50). Gemini Neon (High) can shift a stock")
    print("at most 5 places only when verified news (or at most 1 place for online opinion) justifies it.")
    if not readings:
        print("Online opinion: none yet. Run `opinion fetch` once Reddit and/or X are set up.")

    left_out = [r for r in results_list if r["score"] is None]
    if left_out:
        print()
        print("Not ranked (too thinly traded or short history):")
        for r in left_out:
            print(f"  {r['ticker']:<6} {r['excluded']}")
    no_eps = [r["ticker"] for r in ranked if r["factors"]["value"] is None]
    if no_eps:
        print()
        print(f"No EPS data yet for {len(no_eps)} stocks (value/dividend shrunk to neutral 50): "
              + ", ".join(no_eps))
    watch = [s["ticker"] for s in load_watchlist() if s["status"] == "watch"]
    print()
    print("On the watch list, not ranked: " + ", ".join(watch))


def show_backtest(db, first_year):
    """Run the leak-free monthly backtest, print the summary + hysteresis results and save reports/backtest.json."""
    print("Running leak-free NSE backtest (weekend-cleaned, frozen ranks, next-day volume-gated entry)...")
    result = backtest.run(db, first=date(first_year, 1, 1))
    out = export.OUT_DIR.parent / "backtest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, default=str), encoding="utf-8")
    pct = lambda x: f"{x:+.1%}"
    print(f"\n{'Hold':>9}  {'Months':>6}  {'Top 1/5':>8}  {'All':>7}  {'Edge':>7}  {'Top>All':>7}  "
          f"{'IC':>5}  {'NW-t':>5}  {'Top-Ziidi':>9}  {'Fill':>5}")
    for months, s in result["summary"].items():
        print(f"{months:>7} mo  {s['periods']:>6}  {pct(s['top']):>8}  {pct(s['all']):>7}  {pct(s['edge']):>7}  "
              f"{s['top_beat_all']:>7.0%}  {s['ic']:>5.2f}  {s['nw_t']:>5.2f}  "
              f"{pct(s['top_after_costs']):>9}  {s['fill_rate']:>5.0%}")
    hyst = result.get("hysteresis", {})
    if hyst.get("buffered_ziidi"):
        nb = hyst["no_buffer_ziidi"]
        bf = hyst["buffered_ziidi"]
        ev = hyst.get("buffered_eval_2017_2026") or {}
        print("\nRealistic Top-5 portfolio under Ziidi Trader stepped fees (~1.48% + KES 2/10k per side):")
        print(f"  No buffer (replace monthly): CAGR {nb['cagr']:+.2%}  turnover {nb['annual_turnover']:.1f}x/yr")
        print(f"  45% rank buffer (2008-2026): CAGR {bf['cagr']:+.2%}  vs equal-wt {bf['bench_cagr']:+.2%}  "
              f"alpha {bf['net_alpha']:+.2%}  Sharpe {bf['sharpe']:.2f}  MDD {bf['max_drawdown']:+.0%}  "
              f"turnover {bf['annual_turnover']:.1f}x/yr")
        if ev:
            print(f"  45% rank buffer (2017-2026): CAGR {ev['cagr']:+.2%}  vs equal-wt {ev['bench_cagr']:+.2%}  "
                  f"alpha {ev['net_alpha']:+.2%}  Sharpe {ev['sharpe']:.2f}")
    print(f"\nPrice returns only (dividends omitted). Saved monthly details to {out}")


def show_news(db, ticker, days):
    """One stock's news (direct mentions, then sector topics), or a count per stock."""
    if not ticker:
        counts = news.summary(db, days)
        print(f"Stocks named in the news, last {days} days:")
        for name, count in counts.items():
            print(f"  {name:<6} {count}")
        if not counts:
            print("  none yet: run `news fetch`")
        return
    stock = next((s for s in load_watchlist() if s["ticker"] == ticker.upper()), None)
    if not stock:
        print(f"{ticker} isn't on the watchlist.")
        return
    direct, sector = news.for_stock(db, stock, days)
    print(f"{stock['ticker']} ({stock['name']}), last {days} days")
    print(f"\nNamed in {len(direct)} articles:")
    for a in direct:
        print(f"  {a['published'][:10]}  {a['title']}  [{a['source']}]\n               {a['url']}")
    print(f"\n{stock['sector']} topics in {len(sector)} articles:")
    for a in sector[:10]:
        print(f"  {a['published'][:10]}  {a['title']}  ({', '.join(a['topics'])})")
    if len(sector) > 10:
        print(f"  ... and {len(sector) - 10} more")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="nse_ranker", description="Rank my NSE watchlist (powered by Gemini).")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("watchlist", help="list the stocks, Ziidi availability, and status")

    price_cmd = commands.add_parser("prices", help="fill or check the price store")
    price_actions = price_cmd.add_subparsers(dest="action", required=True)
    history = price_actions.add_parser("history", help="load 2007-2026 H1 history from Mendeley")
    history.add_argument("--from", dest="first_year", type=int, default=2007)
    gap = price_actions.add_parser("eodhd", help="fill missing days from EODHD (1 API call per stock)")
    gap.add_argument("--from", dest="start", default="2026-01-01")
    gap.add_argument("--to", dest="end", default=date.today().isoformat())
    gap.add_argument("tickers", nargs="*", help="default: every stock that isn't 'out'")
    price_actions.add_parser("update", help="store today's closes from afx (after 15:30)")
    recent = price_actions.add_parser("recent", help="store the last ~2 weeks from afx (1 stock a minute)")
    recent.add_argument("tickers", nargs="*", help="default: every stock that isn't 'out'")
    price_actions.add_parser("status", help="show what's stored")

    fund_cmd = commands.add_parser("fundamentals", help="fetch official NSE issuer EPS, DPS, and results highlights")
    fund_actions = fund_cmd.add_subparsers(dest="action", required=True)
    fund_fetch = fund_actions.add_parser("fetch", help="extract verified FY EPS/DPS & YoY growth from AfricanFinancials")
    fund_fetch.add_argument("tickers", nargs="*", help="default: all rankable stocks")

    news_cmd = commands.add_parser("news", help="fetch or read Kenyan news")
    news_actions = news_cmd.add_subparsers(dest="action", required=True)
    fetch = news_actions.add_parser("fetch", help="read every source in news.toml and store new articles")
    fetch.add_argument("--backfill", action="store_true", help="also read older pages, back --days days")
    fetch.add_argument("--days", type=int, default=30)
    show = news_actions.add_parser("show", help="news for one stock, or counts for all")
    show.add_argument("ticker", nargs="?")
    show.add_argument("--days", type=int, default=14)

    news_actions.add_parser("tag", help="have Gemini Hydrogen read and tag new matched articles")
    results_cmd = news_actions.add_parser(
        "results", help="backfill results stories and extract EPS/PAT/ROE via Gemini Hydrogen")
    results_cmd.add_argument("--days", type=int, default=400, help="how far back (default 400)")
    results_cmd.add_argument("--lists", type=int, default=4,
                             help="newest sitemap post lists to search (default 4)")

    opinion_cmd = commands.add_parser("opinion", help="online opinion from Reddit and X")
    opinion_actions = opinion_cmd.add_subparsers(dest="action", required=True)
    opinion_fetch = opinion_actions.add_parser("fetch", help="search Reddit and X; Gemini Hydrogen summarises")
    opinion_fetch.add_argument("--refresh", action="store_true", help="fetch again even if done today")

    rank_cmd = commands.add_parser("rank", help="rank the watchlist from stored data")
    rank_cmd.add_argument("--top", type=int, default=20, help="how many to show (default 20)")
    rank_cmd.add_argument("--no-save", action="store_true", help="don't record this run")
    rank_cmd.add_argument("--no-ai", action="store_true", help="formula order only, no Gemini review")

    backtest_cmd = commands.add_parser("backtest", help="run leak-free historical NSE backtest")
    backtest_cmd.add_argument("--from", dest="first_year", type=int, default=2008)

    serve_cmd = commands.add_parser("serve", help="run the dashboard on localhost from the exported data")
    serve_cmd.add_argument("--port", type=int, default=8000)

    site_cmd = commands.add_parser("site", help="build the dashboard as a static site in site/")
    site_cmd.add_argument("--deploy", action="store_true", help="also deploy it to Netlify")

    export_cmd = commands.add_parser("export", help="write ranking, calculation traces & backtest JSON for the dashboard")
    export_cmd.add_argument("--no-ai", action="store_true", help="formula order only, no Gemini review")
    export_cmd.add_argument("--push", action="store_true", help="also push the tables to Supabase")

    args = parser.parse_args()

    if args.command == "watchlist":
        show_watchlist()
    elif args.command == "fundamentals":
        db = store.connect()
        all_rank = [s for s in load_watchlist() if s["status"] == "rank"]
        chosen = [s for s in all_rank if s["ticker"] in {t.upper() for t in args.tickers}] if args.tickers else all_rank
        print(f"Fetching official issuer highlights from AfricanFinancials for {len(chosen)} stocks...")
        updated, growth = financials.fetch_all(db, chosen, progress=print)
        print(f"Updated fundamentals for {updated} stocks and stored {growth} verified growth records.")
    elif args.command == "news":
        db = store.connect()
        if args.action == "fetch":
            for source, (items, new) in news.fetch_all(db, backfill=args.backfill, days=args.days).items():
                print(f"  {source}: {items} items, {new} new")
        elif args.action == "tag":
            read, kept = insights.tag_pending(db, load_watchlist())
            print(f"Gemini Hydrogen read {read} articles and kept {kept} tags.")
        elif args.action == "results":
            since = (date.today() - timedelta(days=args.days)).isoformat()
            print(f"Looking for results stories since {since}...")
            for source, count in news.fetch_results(db, since, newest_lists=args.lists,
                                                    progress=print).items():
                print(f"  {source}: {count} results stories in range")
            read, kept = reported_eps.read_results(db, load_watchlist(), since, progress=print)
            print(f"Gemini Hydrogen read {read} results articles and kept {kept} verified figures; "
                  f"{len(reported_eps.latest_growth(db))} stocks now have earnings growth.")
        else:
            show_news(db, args.ticker, args.days)
    elif args.command == "opinion":
        db = store.connect()
        ranked = [s for s in load_watchlist() if s["status"] == "rank"]
        problems = opinion.collect(db, ranked, refresh=args.refresh)
        for problem in problems:
            print(f"! {problem}")
        print(f"Opinion stored for {len(opinion.latest(db))} stocks.")
    elif args.command == "rank":
        show_ranking(store.connect(), args.top, save=not args.no_save, use_ai=not args.no_ai)
    elif args.command == "backtest":
        show_backtest(store.connect(), args.first_year)
    elif args.command == "site":
        files = site.build()
        print(f"Built {len(files)} files in {site.SITE_DIR}")
        if args.deploy:
            print("Deploying to Netlify...")
            print(f"Live at {site.deploy()}")
    elif args.command == "serve":
        serve.run(args.port)
    elif args.command == "export":
        db = store.connect()
        run = full_ranking(db, not args.no_ai, date.today())
        if run["ai_problem"]:
            print(f"! Gemini review skipped: {run['ai_problem']}")
        for name, (path, rows) in export.write_all(db, run).items():
            print(f"  {name}: {rows} rows -> {path}")
        if args.push:
            print("Pushing to Supabase...")
            supabase.push(export.build_all(db, run, include_backtest=False))
    elif args.command == "prices":
        db = store.connect()
        if args.action == "history":
            print(f"Loading Mendeley history from {args.first_year}...")
            print(f"Stored {prices.load_history(db, args.first_year):,} rows.")
        elif args.action == "eodhd":
            tickers = args.tickers or [s["ticker"] for s in load_watchlist() if s["status"] != "out"]
            print(f"Filling {args.start} to {args.end} from EODHD: {len(tickers)} API calls...")
            print(f"Stored {prices.fill_from_eodhd(db, tickers, args.start, args.end):,} rows.")
        elif args.action == "update":
            count = prices.update_latest(db)
            print(f"Stored {count} closes." if count else "Market not closed yet (after 15:30 Nairobi time).")
        elif args.action == "recent":
            tickers = args.tickers or [s["ticker"] for s in load_watchlist() if s["status"] != "out"]
            print(f"Fetching {len(tickers)} stock pages, about {len(tickers)} minutes...")
            print(f"Stored {prices.load_recent(db, tickers):,} rows.")
        elif args.action == "status":
            show_prices_status(db)


if __name__ == "__main__":
    main()
