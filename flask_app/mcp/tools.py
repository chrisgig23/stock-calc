"""
MCP tools for WealthTrack.

Every tool takes the authenticated User as its first argument and reaches
accounts ONLY through user.get_accounts(), by account_id. Prices and P&L are
computed live from holdings (15-min price cache); nothing derived is stored.

Each tool returns a plain dict that is JSON-serialisable. Raise ToolError for a
problem the caller should see (bad account_id, bad input).
"""
from datetime import datetime, date as date_type

from flask_app import db
from flask_app.models import (
    Holding, Transaction, Allocation, PortfolioSnapshot,
    ACTION_BUY, ACTION_SELL, ACTION_DIVIDEND, ACTION_REINVEST_DIVIDEND,
    ACTION_REINVEST_SHARES, ACTION_TRANSFER_IN, ACTION_TRANSFER_OUT,
    ACTION_INTEREST, ACTION_FEE, ACTION_OTHER,
)
from flask_app.utils.price_cache import get_prices


class ToolError(Exception):
    """An error message that is returned to the model as a tool error."""


ACTION_TYPES = [
    ACTION_BUY, ACTION_SELL, ACTION_DIVIDEND, ACTION_REINVEST_DIVIDEND,
    ACTION_REINVEST_SHARES, ACTION_TRANSFER_IN, ACTION_TRANSFER_OUT,
    ACTION_INTEREST, ACTION_FEE, ACTION_OTHER,
]

# Cash-flow direction for action types whose sign is unambiguous.
_CREDIT = {ACTION_SELL, ACTION_DIVIDEND, ACTION_INTEREST, ACTION_TRANSFER_IN}
_DEBIT = {ACTION_BUY, ACTION_FEE, ACTION_TRANSFER_OUT}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _r(x, n=2):
    return None if x is None else round(float(x), n)


def _get_account(user, account_id):
    try:
        account_id = int(account_id)
    except (TypeError, ValueError):
        raise ToolError('account_id must be an integer. Call list_accounts to see your account ids.')
    for acct in user.get_accounts():
        if acct.id == account_id:
            return acct
    raise ToolError(f'No account with id {account_id} for this user. Call list_accounts to see your account ids.')


def _parse_date(value, field):
    if value in (None, ''):
        return None
    try:
        return datetime.strptime(str(value), '%Y-%m-%d').date()
    except ValueError:
        raise ToolError(f'{field} must be a date in YYYY-MM-DD format.')


def _num(value, field, required=False):
    if value in (None, ''):
        if required:
            raise ToolError(f'{field} is required.')
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ToolError(f'{field} must be a number.')


def _position_rows(holdings, prices):
    """Per-holding rows plus totals. Weight is share of the account's market value."""
    rows = []
    for h in holdings:
        price = prices.get(h.ticker, 0.0) or 0.0
        mv = h.quantity * price
        cb = h.cost_basis
        rows.append({
            'ticker': h.ticker,
            'quantity': _r(h.quantity, 6),
            'price': _r(price, 4),
            'market_value': _r(mv),
            'cost_basis': _r(cb),
            'avg_cost_per_share': _r(cb / h.quantity, 4) if cb and h.quantity else None,
            'unrealized_gain': _r(mv - cb) if cb is not None else None,
            'unrealized_gain_pct': _r((mv - cb) / cb * 100) if cb else None,
            'included_in_allocation': bool(h.isincluded),
            'last_updated': h.last_updated.isoformat() if h.last_updated else None,
            '_mv': mv,
        })
    total_mv = sum(r['_mv'] for r in rows)
    for r in rows:
        r['weight_pct'] = _r(r['_mv'] / total_mv * 100) if total_mv > 0 else None
        del r['_mv']
    rows.sort(key=lambda r: -(r['market_value'] or 0))
    cb_total = sum(h.cost_basis for h in holdings if h.cost_basis is not None)
    totals = {
        'market_value': _r(total_mv),
        'cost_basis': _r(cb_total) if cb_total else None,
        'unrealized_gain': _r(total_mv - cb_total) if cb_total else None,
        'unrealized_gain_pct': _r((total_mv - cb_total) / cb_total * 100) if cb_total else None,
    }
    return rows, totals


def _txn_dict(t):
    return {
        'id': t.id,
        'date': t.date.isoformat(),
        'action_type': t.action_type,
        'ticker': t.ticker,
        'quantity': t.quantity,
        'price': t.price,
        'fees': t.fees,
        'amount': t.amount,
        'description': t.description,
        'source': t.import_source,
    }


# ---------------------------------------------------------------------------
# read tools
# ---------------------------------------------------------------------------

def list_accounts(user):
    accounts = user.get_accounts()
    tickers = list({h.ticker for a in accounts for h in a.holdings})
    prices = get_prices(tickers)
    out = []
    for a in accounts:
        _, totals = _position_rows(a.holdings, prices)
        out.append({
            'account_id': a.id,
            'name': a.account_name,
            'brokerage': a.brokerage,
            'holdings_count': len(a.holdings),
            **totals,
        })
    return {'accounts': out,
            'note': 'Refer to accounts by account_id; names are not guaranteed unique.'}


def get_portfolio_summary(user, account_id=None):
    accounts = [_get_account(user, account_id)] if account_id is not None else user.get_accounts()
    holdings = [h for a in accounts for h in a.holdings]
    prices = get_prices(list({h.ticker for h in holdings}))

    per_account = []
    for a in accounts:
        _, totals = _position_rows(a.holdings, prices)
        per_account.append({'account_id': a.id, 'name': a.account_name, **totals})

    # Aggregate the same ticker across accounts.
    agg = {}
    for h in holdings:
        d = agg.setdefault(h.ticker, {'quantity': 0.0, 'market_value': 0.0, 'cost_basis': 0.0, 'has_cb': False})
        d['quantity'] += h.quantity
        d['market_value'] += h.quantity * (prices.get(h.ticker, 0.0) or 0.0)
        if h.cost_basis is not None:
            d['cost_basis'] += h.cost_basis
            d['has_cb'] = True
    total_mv = sum(d['market_value'] for d in agg.values())
    by_ticker = []
    for t, d in agg.items():
        cb = d['cost_basis'] if d['has_cb'] else None
        by_ticker.append({
            'ticker': t,
            'quantity': _r(d['quantity'], 6),
            'market_value': _r(d['market_value']),
            'cost_basis': _r(cb),
            'unrealized_gain': _r(d['market_value'] - cb) if cb else None,
            'unrealized_gain_pct': _r((d['market_value'] - cb) / cb * 100) if cb else None,
            'weight_pct': _r(d['market_value'] / total_mv * 100) if total_mv > 0 else None,
        })
    by_ticker.sort(key=lambda r: -(r['market_value'] or 0))

    _, totals = _position_rows(holdings, prices)
    return {
        'scope': 'all accounts' if account_id is None else f'account {accounts[0].id}',
        'as_of': datetime.utcnow().isoformat(timespec='seconds') + 'Z',
        'totals': totals,
        'accounts': per_account,
        'by_ticker': by_ticker,
        'note': 'Prices are cached for up to 15 minutes. Unrealized P&L uses stored cost basis.',
    }


def get_positions(user, account_id):
    acct = _get_account(user, account_id)
    prices = get_prices([h.ticker for h in acct.holdings])
    rows, totals = _position_rows(acct.holdings, prices)
    return {'account_id': acct.id, 'name': acct.account_name, 'totals': totals, 'positions': rows}


def get_transactions(user, account_id, ticker=None, action_type=None,
                     start_date=None, end_date=None, limit=50):
    acct = _get_account(user, account_id)
    q = Transaction.query.filter_by(account_id=acct.id)
    if ticker:
        q = q.filter(Transaction.ticker == str(ticker).strip().upper())
    if action_type:
        if action_type not in ACTION_TYPES:
            raise ToolError(f'action_type must be one of: {", ".join(ACTION_TYPES)}')
        q = q.filter(Transaction.action_type == action_type)
    sd, ed = _parse_date(start_date, 'start_date'), _parse_date(end_date, 'end_date')
    if sd:
        q = q.filter(Transaction.date >= sd)
    if ed:
        q = q.filter(Transaction.date <= ed)
    try:
        limit = max(1, min(int(limit or 50), 500))
    except (TypeError, ValueError):
        raise ToolError('limit must be an integer.')
    total = q.count()
    txns = q.order_by(Transaction.date.desc(), Transaction.id.desc()).limit(limit).all()

    # Totals by type over the whole filtered set, not just the returned page.
    sums = (db.session.query(Transaction.action_type, db.func.count(), db.func.sum(Transaction.amount))
            .filter(Transaction.id.in_(q.with_entities(Transaction.id)))
            .group_by(Transaction.action_type).all())
    return {
        'account_id': acct.id,
        'name': acct.account_name,
        'matching_count': total,
        'returned': len(txns),
        'totals_by_type': {a: {'count': c, 'net_amount': _r(s)} for a, c, s in sums},
        'transactions': [_txn_dict(t) for t in txns],
        'note': 'amount is net cash: positive = credit to the account, negative = debit.',
    }


def get_allocation(user, account_id):
    acct = _get_account(user, account_id)
    included = [h for h in acct.holdings if h.isincluded]
    prices = get_prices([h.ticker for h in included])
    targets = {a.name: a.target for a in acct.allocations}
    total_mv = sum(h.quantity * (prices.get(h.ticker, 0.0) or 0.0) for h in included)
    rows = []
    for h in included:
        mv = h.quantity * (prices.get(h.ticker, 0.0) or 0.0)
        cur = mv / total_mv * 100 if total_mv > 0 else 0.0
        tgt = targets.get(h.ticker, 0.0)
        rows.append({
            'ticker': h.ticker,
            'market_value': _r(mv),
            'current_pct': _r(cur),
            'target_pct': _r(tgt),
            'drift_pct': _r(cur - tgt),
            'dollars_to_target': _r(tgt / 100 * total_mv - mv),
        })
    rows.sort(key=lambda r: r['drift_pct'])
    included_tickers = {h.ticker for h in included}
    return {
        'account_id': acct.id,
        'name': acct.account_name,
        'included_market_value': _r(total_mv),
        'target_total_pct': _r(sum(t for n, t in targets.items() if n in included_tickers)),
        'allocation': rows,
        'targets_without_holding': {n: t for n, t in targets.items() if n not in included_tickers},
        'note': 'Only holdings marked included count toward allocation. drift_pct = current - target.',
    }


def get_performance_history(user, account_id=None, start_date=None, end_date=None, max_points=400):
    accounts = [_get_account(user, account_id)] if account_id is not None else user.get_accounts()
    ids = [a.id for a in accounts]
    q = PortfolioSnapshot.query.filter(PortfolioSnapshot.account_id.in_(ids))
    sd, ed = _parse_date(start_date, 'start_date'), _parse_date(end_date, 'end_date')
    if sd:
        q = q.filter(PortfolioSnapshot.snapshot_date >= sd)
    if ed:
        q = q.filter(PortfolioSnapshot.snapshot_date <= ed)

    by_date = {}
    for s in q.order_by(PortfolioSnapshot.snapshot_date.asc()).all():
        d = by_date.setdefault(s.snapshot_date, {'market_value': 0.0, 'cost_basis': 0.0})
        d['market_value'] += s.total_market_value or 0.0
        d['cost_basis'] += s.total_cost_basis or 0.0
    dates = sorted(by_date)
    points = [{'date': d.isoformat(),
               'market_value': _r(by_date[d]['market_value']),
               'cost_basis': _r(by_date[d]['cost_basis']) or None} for d in dates]

    summary = None
    if len(points) >= 2:
        first, last = points[0], points[-1]
        values = [p['market_value'] for p in points]
        peak, max_dd = values[0], 0.0
        for v in values:
            peak = max(peak, v)
            if peak > 0:
                max_dd = min(max_dd, (v - peak) / peak * 100)
        summary = {
            'start': first, 'end': last,
            'change': _r(last['market_value'] - first['market_value']),
            'change_pct': _r((last['market_value'] - first['market_value']) / first['market_value'] * 100)
                          if first['market_value'] else None,
            'max_drawdown_pct': _r(max_dd),
            'note': 'change includes new contributions; it is not a time-weighted return.',
        }

    try:
        max_points = max(2, min(int(max_points or 400), 2000))
    except (TypeError, ValueError):
        raise ToolError('max_points must be an integer.')
    if len(points) > max_points:
        step = len(points) / max_points
        sampled = [points[int(i * step)] for i in range(max_points - 1)] + [points[-1]]
        points = sampled
    return {
        'scope': 'all accounts' if account_id is None else f'account {accounts[0].id}',
        'summary': summary,
        'points': points,
        'note': 'One snapshot per account per trading day, taken after the close.',
    }


def get_quotes(user, tickers):
    if isinstance(tickers, str):
        tickers = [t for t in tickers.replace(',', ' ').split() if t]
    if not tickers:
        raise ToolError('tickers must be a non-empty list of symbols.')
    tickers = [str(t).strip().upper() for t in tickers][:25]
    prices = get_prices(tickers)
    return {'quotes': [{'ticker': t, 'price': _r(prices.get(t), 4) if prices.get(t) else None}
                       for t in tickers],
            'note': 'Price 0/None means the symbol could not be priced. Cached up to 15 minutes.'}


def suggest_purchases(user, account_id, cash_amount):
    from flask_app.routes.portfolio import _get_suggested_purchases
    acct = _get_account(user, account_id)
    cash = _num(cash_amount, 'cash_amount', required=True)
    if cash <= 0:
        raise ToolError('cash_amount must be positive.')
    included = [h for h in acct.holdings if h.isincluded]
    tickers = {h.ticker for h in included}
    total_target = sum(a.target for a in acct.allocations if a.name in tickers)
    if abs(total_target - 100) > 0.01:
        raise ToolError(f'Allocation targets for included holdings total {total_target:.2f}%, not 100%. '
                        'Set targets with set_allocation_targets first.')
    rows, spent = _get_suggested_purchases(acct, included, cash)
    return {
        'account_id': acct.id,
        'cash_amount': _r(cash),
        'suggested_total_cost': spent,
        'leftover_cash': _r(cash - spent),
        'suggestions': [r for r in rows if r['suggested_quantity'] > 0],
        'all_holdings': rows,
        'note': 'Whole shares only, most under-allocated first. Nothing is recorded; '
                'use record_transaction after the trades are actually placed.',
    }


def compare_to_benchmark(user, account_id=None, period='1y', max_points=120):
    """Time-weighted return vs S&P 500 (SPY) and 60/40 (SPY/AGG)."""
    from flask_app.utils.benchmark import compare_for_accounts, BenchmarkError
    accounts = [_get_account(user, account_id)] if account_id is not None else user.get_accounts()
    try:
        max_points = max(2, min(int(max_points or 120), 1000))
    except (TypeError, ValueError):
        raise ToolError('max_points must be an integer.')
    try:
        data = compare_for_accounts(accounts, period=period or '1y', max_points=max_points)
    except BenchmarkError as e:
        raise ToolError(str(e))
    data['scope'] = 'all accounts' if account_id is None else f'account {accounts[0].id}'
    # points as rows are easier for a model to read than parallel arrays
    keys = list(data['series'])
    data['points'] = [dict(date=d, **{k: data['series'][k][i] for k in keys})
                      for i, d in enumerate(data.pop('labels'))]
    data.pop('series')
    data['units'] = 'cumulative return in percent since start_date'
    return data


def rebalance_plan(user, account_id, cash_amount=0, mode='cash_only'):
    """Exact whole-share trades to bring an account back to its targets."""
    from flask_app.utils.rebalance import plan_for_account, RebalanceError
    acct = _get_account(user, account_id)
    cash = _num(cash_amount, 'cash_amount') or 0.0
    try:
        plan = plan_for_account(acct, cash=cash, mode=mode or 'cash_only', price_fn=get_prices)
    except RebalanceError as e:
        raise ToolError(str(e))
    plan['account_id'] = acct.id
    plan['account_name'] = acct.account_name
    plan['instructions'] = ('Nothing was recorded. Prices are live estimates. After the user places '
                            'the trades at their broker, record each with record_transaction '
                            '(after confirming the actual fill prices with the user).')
    return plan


# ---------------------------------------------------------------------------
# write tools
# ---------------------------------------------------------------------------

def record_transaction(user, account_id, action_type, date=None, ticker=None, quantity=None,
                       price=None, amount=None, fees=None, description=None):
    """Record a transaction and, for buys/sells, update the holding the same way the web form does."""
    acct = _get_account(user, account_id)
    if action_type not in ACTION_TYPES:
        raise ToolError(f'action_type must be one of: {", ".join(ACTION_TYPES)}')
    txn_date = _parse_date(date, 'date') or date_type.today()
    ticker = str(ticker).strip().upper() if ticker else None
    if ticker and len(ticker) > 10:
        raise ToolError('ticker is too long.')
    quantity = _num(quantity, 'quantity')
    price = _num(price, 'price')
    fees = _num(fees, 'fees')
    amount = _num(amount, 'amount')

    if action_type in (ACTION_BUY, ACTION_SELL):
        if not ticker:
            raise ToolError(f'ticker is required for a {action_type}.')
        if not quantity or quantity <= 0:
            raise ToolError(f'quantity must be positive for a {action_type}.')
        if amount is None:
            if price is None or price <= 0:
                raise ToolError('Give either amount (total cash) or price (per share).')
            gross = quantity * price
            amount = gross + (fees or 0) if action_type == ACTION_BUY else gross - (fees or 0)
        if price is None:
            price = abs(amount) / quantity
    if amount is None:
        raise ToolError('amount is required.')

    # Normalise sign: + credit, - debit.
    if action_type in _CREDIT:
        amount = abs(amount)
    elif action_type in _DEBIT:
        amount = -abs(amount)

    now = datetime.utcnow()
    holding_after = None
    if action_type == ACTION_SELL:
        h = Holding.query.filter_by(account_id=acct.id, ticker=ticker).first()
        if not h:
            raise ToolError(f'No holding for {ticker} in account {acct.id}.')
        if h.quantity < quantity - 1e-9:
            raise ToolError(f'Cannot sell {quantity} shares of {ticker}; only {h.quantity} held.')
        if h.cost_basis and h.quantity > 0:
            h.cost_basis = round(h.cost_basis - h.cost_basis / h.quantity * quantity, 4)
        h.quantity = round(h.quantity - quantity, 8)
        h.last_updated = now
        holding_after = h
    elif action_type == ACTION_BUY:
        h = Holding.query.filter_by(account_id=acct.id, ticker=ticker).first()
        cost = abs(amount)
        if h:
            h.quantity += quantity
            h.cost_basis = (h.cost_basis or 0) + cost
            h.last_updated = now
        else:
            h = Holding(ticker=ticker, quantity=quantity, account_id=acct.id,
                        cost_basis=cost, isincluded=True, last_updated=now)
            db.session.add(h)
        holding_after = h

    txn = Transaction(
        account_id=acct.id, date=txn_date, action_type=action_type,
        raw_action=action_type.replace('_', ' ').title(), ticker=ticker,
        description=(str(description)[:200] if description else None),
        quantity=quantity, price=price, fees=fees, amount=round(amount, 2),
        import_source='mcp',
    )
    db.session.add(txn)
    db.session.commit()

    out = {'recorded': _txn_dict(txn), 'account_id': acct.id, 'account_name': acct.account_name}
    if holding_after is not None:
        out['holding_after'] = {
            'ticker': holding_after.ticker,
            'quantity': _r(holding_after.quantity, 6),
            'cost_basis': _r(holding_after.cost_basis),
        }
    return out


def set_allocation_targets(user, account_id, targets, remove_unlisted=False):
    acct = _get_account(user, account_id)
    if not isinstance(targets, dict) or not targets:
        raise ToolError('targets must be an object like {"VTI": 60, "VXUS": 30, "BND": 10}.')
    clean = {}
    for name, pct in targets.items():
        t = str(name).strip().upper()
        if not t or len(t) > 64:
            raise ToolError(f'Bad ticker: {name!r}')
        v = _num(pct, f'target for {t}', required=True)
        if v < 0 or v > 100:
            raise ToolError(f'target for {t} must be between 0 and 100.')
        clean[t] = v

    existing = {a.name: a for a in acct.allocations}
    for t, v in clean.items():
        if t in existing:
            existing[t].target = v
        else:
            db.session.add(Allocation(name=t, target=v, account_id=acct.id))
    removed = []
    if remove_unlisted:
        for name, a in existing.items():
            if name not in clean:
                db.session.delete(a)
                removed.append(name)
    db.session.commit()
    db.session.refresh(acct)

    included = {h.ticker for h in acct.holdings if h.isincluded}
    final = {a.name: a.target for a in acct.allocations}
    total = sum(v for n, v in final.items() if n in included)
    out = {'account_id': acct.id, 'targets': final, 'removed': removed,
           'included_target_total_pct': _r(total)}
    if abs(total - 100) > 0.01:
        out['warning'] = (f'Targets for included holdings total {total:.2f}%, not 100%. '
                          'The purchase planner needs exactly 100%.')
    no_holding = [n for n in clean if n not in included]
    if no_holding:
        out['note'] = f'No included holding yet for: {", ".join(no_holding)}.'
    return out
