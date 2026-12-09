"""
rebalance.py — turn allocation drift into an exact list of whole-share trades.

Two modes:
  cash_only  Buy underweight holdings with new cash. Nothing is sold, so there
             is no tax hit. Good for taxable accounts and monthly contributions.
  full       Also sell overweight holdings so the account lands as close to its
             targets as whole shares allow. Best in IRAs, where sales aren't taxed.

How it works:
  1. Target value per ticker = target % x (current holdings value + new cash).
  2. Full mode only: sell whole shares of each overweight ticker, as many as
     brings it closest to target (never more than the whole shares held).
  3. Spend the cash (new cash + sale proceeds) one share at a time, always on
     the ticker furthest below its target in dollars, while a share still fits
     in the remaining cash and buying it moves that ticker closer to target.

Only holdings marked "included" with a target take part; the caller passes them
in. Nothing is recorded: this is a plan for the user to carry out at the broker.
"""
import math

MODES = {
    'cash_only': 'Cash only (buy, no selling)',
    'full': 'Full rebalance (buy and sell)',
}

_MAX_STEPS = 200_000


class RebalanceError(Exception):
    """A problem the user should see (targets not 100%, missing price, bad input)."""


def plan_rebalance(positions, targets, prices, cash=0.0, mode='cash_only'):
    """
    positions: {ticker: shares held} for included holdings
    targets:   {ticker: target %} for the same tickers (must total 100)
    prices:    {ticker: current price}
    cash:      new cash to invest (>= 0)
    mode:      'cash_only' or 'full'
    Returns a JSON-ready dict with rows and totals.
    """
    if mode not in MODES:
        raise RebalanceError(f'mode must be one of: {", ".join(MODES)}')
    try:
        cash = float(cash or 0)
    except (TypeError, ValueError):
        raise RebalanceError('New cash must be a number.')
    if cash < 0 or not math.isfinite(cash):
        raise RebalanceError('New cash cannot be negative.')
    if not positions:
        raise RebalanceError('This account has no holdings included in allocation.')

    tickers = sorted(positions)
    tgt = {t: float(targets.get(t, 0) or 0) for t in tickers}
    total_target = sum(tgt.values())
    if abs(total_target - 100) > 0.01:
        raise RebalanceError(f'Allocation targets for included holdings total {total_target:.2f}%, '
                             'not 100%. Set targets that add up to 100% first.')
    unpriced = [t for t in tickers if not prices.get(t) or prices[t] <= 0]
    if unpriced:
        raise RebalanceError('Could not get a current price for: ' + ', '.join(unpriced) +
                             '. Try again in a few minutes.')

    px = {t: float(prices[t]) for t in tickers}
    held = {t: float(positions[t] or 0) for t in tickers}
    value_now = {t: held[t] * px[t] for t in tickers}
    invested_now = sum(value_now.values())
    total = invested_now + cash
    if total <= 0:
        raise RebalanceError('Nothing to rebalance: the account is empty and no new cash was given.')
    target_value = {t: tgt[t] / 100 * total for t in tickers}

    delta = {t: 0 for t in tickers}
    available = cash
    proceeds = 0.0

    if mode == 'full':
        for t in tickers:
            excess = value_now[t] - target_value[t]
            if excess > px[t] / 2:
                n = min(int(round(excess / px[t])), int(math.floor(held[t] + 1e-9)))
                if n > 0:
                    delta[t] -= n
                    proceeds += n * px[t]
        available += proceeds

    def deficit(t):
        return target_value[t] - (held[t] + delta[t]) * px[t]

    spent = 0.0
    steps = 0
    while steps < _MAX_STEPS:
        steps += 1
        best, best_def = None, 0.0
        for t in tickers:
            d = deficit(t)
            if px[t] <= available - spent + 1e-9 and d > px[t] / 2 and d > best_def:
                best, best_def = t, d
        if best is None:
            break
        # buy as many as clearly still fit the gap, at least one
        n = max(1, int((best_def - px[best] / 2) // px[best]))
        n = min(n, int((available - spent + 1e-9) // px[best]))
        # don't let one ticker take the whole budget past where another is further behind
        others = [deficit(t) for t in tickers if t != best]
        if others:
            runner_up = max(others)
            if runner_up > 0:
                n = max(1, min(n, int((best_def - runner_up) // px[best]) + 1))
        delta[best] += n
        spent += n * px[best]

    after_value = {t: (held[t] + delta[t]) * px[t] for t in tickers}
    invested_after = sum(after_value.values())
    rows = []
    for t in tickers:
        cur_pct = value_now[t] / invested_now * 100 if invested_now > 0 else 0.0
        aft_pct = after_value[t] / invested_after * 100 if invested_after > 0 else 0.0
        n = delta[t]
        rows.append({
            'ticker': t,
            'price': round(px[t], 2),
            'shares_now': round(held[t], 6),
            'value_now': round(value_now[t], 2),
            'pct_now': round(cur_pct, 2),
            'target_pct': round(tgt[t], 2),
            'drift_now_pct': round(cur_pct - tgt[t], 2),
            'action': 'buy' if n > 0 else 'sell' if n < 0 else 'hold',
            'shares': abs(n),
            'amount': round(abs(n) * px[t], 2),
            'shares_after': round(held[t] + n, 6),
            'value_after': round(after_value[t], 2),
            'pct_after': round(aft_pct, 2),
            'drift_after_pct': round(aft_pct - tgt[t], 2),
        })
    order = {'sell': 0, 'buy': 1, 'hold': 2}
    rows.sort(key=lambda r: (order[r['action']], -r['amount'], r['ticker']))

    leftover = cash + proceeds - spent
    return {
        'mode': mode,
        'mode_label': MODES[mode],
        'new_cash': round(cash, 2),
        'sell_proceeds': round(proceeds, 2),
        'buy_cost': round(spent, 2),
        'leftover_cash': round(leftover, 2),
        'value_now': round(invested_now, 2),
        'value_after': round(invested_after, 2),
        'max_drift_now_pct': round(max(abs(r['drift_now_pct']) for r in rows), 2),
        'max_drift_after_pct': round(max(abs(r['drift_after_pct']) for r in rows), 2),
        'trades': [r for r in rows if r['action'] != 'hold'],
        'rows': rows,
    }


def plan_for_account(account, cash=0.0, mode='cash_only', price_fn=None):
    """Gather an account's included holdings, targets and live prices, then plan."""
    if price_fn is None:
        from flask_app.utils.price_cache import get_prices as price_fn
    included = [h for h in account.holdings if h.isincluded]
    positions = {}
    for h in included:
        positions[h.ticker] = positions.get(h.ticker, 0.0) + (h.quantity or 0.0)
    targets = {a.name: a.target for a in account.allocations if a.name in positions}
    prices = price_fn(list(positions)) if positions else {}
    plan = plan_rebalance(positions, targets, prices, cash, mode)
    unheld = sorted(a.name for a in account.allocations if a.name not in positions and a.target)
    if unheld:
        plan['note'] = ('Targets for tickers not held (or not included) are ignored: '
                        + ', '.join(unheld) + '.')
    return plan
