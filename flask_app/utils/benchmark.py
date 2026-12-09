"""
benchmark.py — compare a portfolio's return with a benchmark over the same period.

Portfolio return is time-weighted, built from the daily PortfolioSnapshot rows,
so new contributions do not count as gains:

    daily return = (value_today - money_added_today) / value_yesterday - 1

"Money added" is the change in total cost basis between two snapshots (a buy
adds its cost, a sale removes the basis of the shares sold). A sale's realized
gain is subtracted from that flow, estimated from the holding's average cost,
so a profitable sale doesn't show up as a loss.

Benchmarks use daily adjusted closes from Yahoo Finance (dividends included):
    sp500 = SPY
    6040  = 60% SPY + 40% AGG, rebalanced daily

Nothing here is stored; prices are cached in-process for 6 hours.
"""
from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta

BENCHMARKS = {
    'sp500': {'label': 'S&P 500 (SPY)', 'weights': {'SPY': 1.0}},
    '6040':  {'label': '60/40 stocks/bonds (SPY/AGG)', 'weights': {'SPY': 0.6, 'AGG': 0.4}},
}

PERIODS = {
    '1m':  ('1 month', 30),
    '3m':  ('3 months', 91),
    '6m':  ('6 months', 182),
    'ytd': ('Year to date', None),
    '1y':  ('1 year', 365),
    'all': ('All time', None),
}
DEFAULT_PERIOD = '1y'

# A diversified portfolio essentially never moves this much in one day; a move
# this large means a price failed to load when the snapshot was taken.
MAX_DAILY_MOVE = 0.25

_CACHE_TTL = 6 * 3600
_close_cache = {}   # {(ticker, start_iso): (fetched_at, [(date, close), ...])}


class BenchmarkError(Exception):
    """A problem the user should see (no data, bad period)."""


# ---------------------------------------------------------------------------
# Price history
# ---------------------------------------------------------------------------

def fetch_closes(ticker, start):
    """Daily adjusted closes from `start` to today as a sorted [(date, close)] list."""
    key = (ticker, start.isoformat())
    hit = _close_cache.get(key)
    now = datetime.utcnow()
    if hit and (now - hit[0]).total_seconds() < _CACHE_TTL:
        return hit[1]
    import yfinance as yf
    try:
        hist = yf.Ticker(ticker).history(start=start.isoformat(),
                                          end=(date.today() + timedelta(days=1)).isoformat(),
                                          auto_adjust=True)
        rows = [(idx.date(), float(c)) for idx, c in hist['Close'].items() if c == c and c > 0]
    except Exception:
        rows = []
    rows.sort()
    if rows:
        _close_cache[key] = (now, rows)
    return rows


def _value_on(series_dates, series_values, d):
    """Last value on or before d (None if d is before the series starts)."""
    i = bisect_right(series_dates, d) - 1
    return series_values[i] if i >= 0 else None


def benchmark_index(key, start, closes_fn):
    """Growth index for a benchmark: sorted dates and values (1.0 at the first day)."""
    weights = BENCHMARKS[key]['weights']
    series = {t: closes_fn(t, start - timedelta(days=7)) for t in weights}
    if any(not s for s in series.values()):
        return [], []
    # Trading days common to every component.
    day_sets = [set(d for d, _ in s) for s in series.values()]
    days = sorted(set.intersection(*day_sets))
    if len(days) < 2:
        return [], []
    px = {t: dict(s) for t, s in series.items()}
    idx, values = 1.0, [1.0]
    for prev, cur in zip(days, days[1:]):
        r = sum(w * (px[t][cur] / px[t][prev] - 1) for t, w in weights.items())
        idx *= 1 + r
        values.append(idx)
    return days, values


# ---------------------------------------------------------------------------
# Portfolio (time-weighted) from snapshots
# ---------------------------------------------------------------------------

def combine_snapshots(snapshots):
    """Sum snapshots across accounts per date, carrying each account's last
    value forward on dates where it has no row. Returns sorted
    [(date, market_value, cost_basis_or_None)]."""
    by_acct = defaultdict(dict)
    for s in snapshots:
        by_acct[s.account_id][s.snapshot_date] = (s.total_market_value or 0.0, s.total_cost_basis)
    all_dates = sorted({d for rows in by_acct.values() for d in rows})
    out = []
    last = {}
    for d in all_dates:
        mv_sum, cb_sum, cb_known = 0.0, 0.0, True
        for acct, rows in by_acct.items():
            if d in rows:
                last[acct] = rows[d]
            if acct in last:
                mv, cb = last[acct]
                mv_sum += mv
                if cb is None:
                    cb_known = False
                else:
                    cb_sum += cb
        out.append((d, mv_sum, cb_sum if cb_known else None))
    return out


def time_weighted_index(points, realized_by_date=None):
    """points: sorted [(date, market_value, cost_basis_or_None)].
    realized_by_date: {date: estimated realized gain from sales on that date}.
    Returns (dates, index_values starting at 1.0, skipped_days)."""
    realized_by_date = realized_by_date or {}
    realized_dates = sorted(realized_by_date)
    dates, values, skipped = [], [], 0
    idx = 1.0
    prev = None
    for d, mv, cb in points:
        if prev is None:
            if mv > 0:
                prev = (d, mv, cb)
                dates.append(d); values.append(idx)
            continue
        pd_, pmv, pcb = prev
        flow = (cb - pcb) if (cb is not None and pcb is not None) else 0.0
        # realized gains from sales after the previous snapshot, up to today
        gain = sum(realized_by_date[x] for x in realized_dates if pd_ < x <= d)
        flow -= gain
        r = (mv - flow) / pmv - 1 if pmv > 0 else 0.0
        if abs(r) > MAX_DAILY_MOVE:
            r = 0.0
            skipped += 1
        idx *= 1 + r
        dates.append(d); values.append(idx)
        if mv > 0:
            prev = (d, mv, cb)
    return dates, values, skipped


def estimate_realized(sell_transactions, avg_cost_by_ticker):
    """{date: realized gain} estimated as proceeds - shares * current average cost.
    Without a known average cost the gain is taken as 0 (flow = change in cost basis)."""
    out = defaultdict(float)
    for t in sell_transactions:
        avg = avg_cost_by_ticker.get(t.ticker)
        if avg is None or not t.quantity:
            continue
        out[t.date] += abs(t.amount or 0.0) - abs(t.quantity) * avg
    return dict(out)


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def period_start(period, first_date, today=None):
    today = today or date.today()
    if period not in PERIODS:
        raise BenchmarkError(f'period must be one of: {", ".join(PERIODS)}')
    if period == 'all':
        return first_date
    if period == 'ytd':
        start = date(today.year, 1, 1)
    else:
        start = today - timedelta(days=PERIODS[period][1])
    return max(start, first_date)


def _downsample(n, max_points):
    if n <= max_points:
        return list(range(n))
    step = (n - 1) / (max_points - 1)
    return sorted({round(i * step) for i in range(max_points)})


def compare(snapshots, sells=(), avg_cost_by_ticker=None, period=DEFAULT_PERIOD,
            benchmarks=('sp500', '6040'), max_points=400, closes_fn=None, today=None):
    """Build the comparison. Returns a JSON-ready dict:
        labels: ['YYYY-MM-DD', ...]
        series: {'portfolio': [% return], 'sp500': [...], '6040': [...]}
        summary: {key: {'label', 'return_pct'}}, plus 'excess_vs' per benchmark
    """
    closes_fn = closes_fn or fetch_closes
    for b in benchmarks:
        if b not in BENCHMARKS:
            raise BenchmarkError(f'benchmark must be one of: {", ".join(BENCHMARKS)}')
    points = combine_snapshots(snapshots)
    points = [p for p in points if p[1] > 0]
    if len(points) < 2:
        raise BenchmarkError('Not enough history yet. Benchmark comparison needs at least two '
                             'daily snapshots; they are saved automatically after each market close.')
    start = period_start(period, points[0][0], today)
    window = [p for p in points if p[0] >= start]
    # include the last snapshot on/before start as the base, if there is one
    before = [p for p in points if p[0] < start]
    if before:
        window = [before[-1]] + window
    if len(window) < 2:
        raise BenchmarkError('Not enough snapshots in this period. Try a longer period.')

    realized = estimate_realized(sells, avg_cost_by_ticker or {})
    p_dates, p_vals, skipped = time_weighted_index(window, realized)
    base_date = p_dates[0]

    series = {'portfolio': [(v / p_vals[0] - 1) * 100 for v in p_vals]}
    missing = []
    for b in benchmarks:
        b_dates, b_vals = benchmark_index(b, base_date, closes_fn)
        base = _value_on(b_dates, b_vals, base_date) if b_dates else None
        if not base:
            missing.append(BENCHMARKS[b]['label'])
            continue
        vals = []
        for d in p_dates:
            v = _value_on(b_dates, b_vals, d)
            vals.append(None if v is None else (v / base - 1) * 100)
        series[b] = vals

    keep = _downsample(len(p_dates), max(2, int(max_points)))
    labels = [p_dates[i].isoformat() for i in keep]
    out_series = {k: [None if v[i] is None else round(v[i], 2) for i in keep] for k, v in series.items()}

    summary = {'portfolio': {'label': 'Your portfolio', 'return_pct': out_series['portfolio'][-1]}}
    for b in benchmarks:
        if b in out_series:
            last = next((x for x in reversed(out_series[b]) if x is not None), None)
            summary[b] = {
                'label': BENCHMARKS[b]['label'],
                'return_pct': last,
                'difference_pct_points': (round(summary['portfolio']['return_pct'] - last, 2)
                                          if last is not None else None),
            }

    notes = ['Returns are time-weighted: money you add or withdraw is not counted as gain or loss.',
             'Benchmarks include reinvested dividends. Your return includes dividends only if they '
             'were reinvested into holdings.']
    if skipped:
        notes.append(f'{skipped} day(s) with a price glitch (a move over 25% in a day) were ignored.')
    if missing:
        notes.append('Could not load prices for: ' + ', '.join(missing) + '. Try again later.')
    return {
        'period': period,
        'period_label': PERIODS[period][0],
        'start_date': labels[0],
        'end_date': labels[-1],
        'labels': labels,
        'series': out_series,
        'summary': summary,
        'notes': notes,
    }


def compare_for_accounts(accounts, period=DEFAULT_PERIOD, benchmarks=('sp500', '6040'), max_points=400):
    """Load snapshots, sells and average costs for these accounts and run compare()."""
    from flask_app.models import PortfolioSnapshot, Transaction, ACTION_SELL
    ids = [a.id for a in accounts]
    if not ids:
        raise BenchmarkError('No accounts.')
    snaps = (PortfolioSnapshot.query.filter(PortfolioSnapshot.account_id.in_(ids))
             .order_by(PortfolioSnapshot.snapshot_date.asc()).all())
    sells = Transaction.query.filter(Transaction.account_id.in_(ids),
                                     Transaction.action_type == ACTION_SELL).all()
    avg = {}
    for a in accounts:
        for h in a.holdings:
            if h.cost_basis_per_share is not None:
                avg.setdefault(h.ticker, h.cost_basis_per_share)
    return compare(snaps, sells, avg, period, benchmarks, max_points)
