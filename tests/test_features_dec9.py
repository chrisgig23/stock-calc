"""Benchmark comparison, Rebalance Planner, customizable dashboard (Dec 2026)."""
import json, os
from datetime import date, timedelta
from types import SimpleNamespace

os.environ['FLASK_ENV'] = 'development'
os.environ.setdefault('SECRET_KEY', 'test')

import pytest
from flask_app import app, db
from flask_app.models import User, Account, Holding, Allocation, PortfolioSnapshot, Transaction
import flask_app.utils.price_cache as pc
import flask_app.utils.benchmark as bm
from flask_app.utils.rebalance import plan_rebalance, RebalanceError
from flask_app.utils.dashboard_layout import get_layout, DEFAULT_LAYOUT

PRICES = {'VTI': 300.0, 'VXUS': 60.0, 'BND': 70.0, 'AAPL': 200.0}
START = date(2026, 11, 2)


def fake_closes(ticker, start):
    # SPY +1%/day for 10 days, AGG flat
    out, px = [], 100.0
    for i in range(12):
        d = START + timedelta(days=i)
        out.append((d, px))
        if ticker == 'SPY':
            px *= 1.01
    return out


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(pc, 'get_price', lambda t: PRICES.get(t, 0.0))
    monkeypatch.setattr(pc, 'get_prices', lambda ts: {t: PRICES.get(t, 0.0) for t in ts})
    monkeypatch.setattr('flask_app.routes.main.get_prices', lambda ts: {t: PRICES.get(t, 0.0) for t in ts})
    monkeypatch.setattr('flask_app.mcp.tools.get_prices', lambda ts: {t: PRICES.get(t, 0.0) for t in ts})
    monkeypatch.setattr(bm, 'fetch_closes', fake_closes)
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, RATELIMIT_ENABLED=False,
                      SESSION_COOKIE_SECURE=False, SESSION_COOKIE_NAME='session')
    with app.app_context():
        db.drop_all(); db.create_all()
        u = User(username='chris', email='c@example.com', email_verified=True); u.set_password('pw')
        o = User(username='other', email='o@example.com', email_verified=True); o.set_password('pw')
        db.session.add_all([u, o]); db.session.commit()
        a1 = Account(account_name='Roth', user_id=u.id, position=0)
        ao = Account(account_name='Theirs', user_id=o.id, position=0)
        db.session.add_all([a1, ao]); db.session.commit()
        db.session.add_all([
            Holding('VTI', 10, a1.id, cost_basis=2500), Holding('VXUS', 20, a1.id, cost_basis=1300),
            Holding('BND', 10, a1.id, cost_basis=750),
            Allocation(name='VTI', target=60, account_id=a1.id), Allocation(name='VXUS', target=30, account_id=a1.id),
            Allocation(name='BND', target=10, account_id=a1.id),
            Holding('VTI', 5, ao.id, cost_basis=1),
        ])
        # 10 days: value grows 0.5%/day; on day 5 the user adds $1000 (cost basis jumps)
        v, cb = 4000.0, 4000.0
        for i in range(10):
            d = START + timedelta(days=i)
            if i == 5:
                v += 1000; cb += 1000
            db.session.add(PortfolioSnapshot(account_id=a1.id, snapshot_date=d,
                                             total_market_value=round(v, 2), total_cost_basis=cb))
            v *= 1.005
        db.session.commit()
        app.config['IDS'] = (a1.id, ao.id)
    yield
    with app.app_context():
        db.session.remove(); db.drop_all()


def login(client):
    r = client.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    assert r.status_code in (302, 303)


# ── Rebalance math ────────────────────────────────────────────────────────

POS = {'VTI': 10, 'VXUS': 20, 'BND': 10}
TGT = {'VTI': 60, 'VXUS': 30, 'BND': 10}


def test_cash_only_buys_only_and_stays_in_budget():
    p = plan_rebalance(POS, TGT, PRICES, cash=500, mode='cash_only')
    assert all(t['action'] == 'buy' for t in p['trades'])
    assert p['buy_cost'] <= 500 and p['leftover_cash'] >= 0
    assert p['max_drift_after_pct'] < p['max_drift_now_pct']


def test_cash_only_without_cash_does_nothing():
    p = plan_rebalance(POS, TGT, PRICES, cash=0, mode='cash_only')
    assert p['trades'] == []


def test_full_sells_overweight_and_improves_drift():
    p = plan_rebalance(POS, TGT, PRICES, cash=0, mode='full')
    sells = {t['ticker'] for t in p['trades'] if t['action'] == 'sell'}
    assert sells == {'BND'}                      # BND is 14% vs 10% target
    assert p['buy_cost'] <= p['sell_proceeds'] + 1e-6
    assert p['max_drift_after_pct'] < 2


def test_full_never_sells_more_than_held():
    p = plan_rebalance({'A': 2.5, 'B': 0}, {'A': 0, 'B': 100}, {'A': 10, 'B': 10}, mode='full')
    sell = next(t for t in p['trades'] if t['ticker'] == 'A')
    assert sell['shares'] == 2


def test_large_cash_lands_near_target():
    p = plan_rebalance(POS, TGT, PRICES, cash=100000, mode='cash_only')
    assert p['max_drift_after_pct'] < 0.5 and p['leftover_cash'] < 300


@pytest.mark.parametrize('kwargs,msg', [
    (dict(targets={'VTI': 50, 'VXUS': 30, 'BND': 10}), 'not 100%'),
    (dict(prices={'VTI': 300, 'VXUS': 0, 'BND': 70}), 'price'),
    (dict(cash=-5), 'negative'),
    (dict(mode='yolo'), 'mode'),
])
def test_rebalance_errors(kwargs, msg):
    args = dict(positions=POS, targets=TGT, prices=PRICES, cash=0, mode='cash_only')
    args.update(kwargs)
    with pytest.raises(RebalanceError, match=msg):
        plan_rebalance(**args)


# ── Benchmark math ────────────────────────────────────────────────────────

def snap(d, mv, cb, acct=1):
    return SimpleNamespace(account_id=acct, snapshot_date=d, total_market_value=mv, total_cost_basis=cb)


def test_contributions_are_not_counted_as_returns():
    snaps = [snap(START, 1000, 1000), snap(START + timedelta(1), 1000, 1000),
             snap(START + timedelta(2), 2000, 2000)]          # $1000 deposit, no market move
    out = bm.compare(snaps, period='all', closes_fn=fake_closes, today=START + timedelta(3))
    assert out['summary']['portfolio']['return_pct'] == 0.0
    # SPY +1%/day over 2 days
    assert out['summary']['sp500']['return_pct'] == pytest.approx(2.01, abs=0.01)
    assert out['summary']['6040']['return_pct'] == pytest.approx(1.206, abs=0.01)


def test_price_glitch_day_is_ignored():
    snaps = [snap(START, 1000, 1000), snap(START + timedelta(1), 100, 1000),
             snap(START + timedelta(2), 1000, 1000)]
    out = bm.compare(snaps, period='all', closes_fn=fake_closes, today=START + timedelta(3))
    assert out['summary']['portfolio']['return_pct'] == 0.0
    assert any('glitch' in n for n in out['notes'])


def test_accounts_are_combined_with_carry_forward():
    snaps = [snap(START, 1000, 1000, 1), snap(START, 500, 500, 2),
             snap(START + timedelta(1), 1100, 1000, 1)]       # account 2 has no row on day 2
    pts = bm.combine_snapshots(snaps)
    assert pts[-1] == (START + timedelta(1), 1600, 1500)


def test_not_enough_history():
    with pytest.raises(bm.BenchmarkError):
        bm.compare([snap(START, 1000, 1000)], period='all', closes_fn=fake_closes)


# ── Routes ────────────────────────────────────────────────────────────────

def test_benchmark_endpoint_scoped_to_user():
    c = app.test_client(); login(c)
    a1, ao = app.config['IDS']
    r = c.get(f'/benchmark/data?account_id={a1}&period=all')
    d = r.json
    assert r.status_code == 200 and 'error' not in d, d
    # 0.5%/day for 9 days; the $1000 deposit must not count
    assert d['summary']['portfolio']['return_pct'] == pytest.approx((1.005 ** 9 - 1) * 100, abs=0.05)
    assert c.get(f'/benchmark/data?account_id={ao}').status_code == 404
    assert c.get('/benchmark/data?period=bogus').json['error']


def test_rebalance_page():
    c = app.test_client(); login(c)
    a1, ao = app.config['IDS']
    r = c.get(f'/rebalance/{a1}')
    assert r.status_code == 200 and b'Rebalance Planner' in r.data and b'Plan trades' in r.data
    r = c.get(f'/rebalance/{a1}?cash=%24500&mode=cash_only')
    assert r.status_code == 200 and b'Trades to place' in r.data and b'VXUS' in r.data
    r = c.get(f'/rebalance/{a1}?cash=abc&mode=full')
    assert b'must be a number' in r.data
    assert c.get(f'/rebalance/{ao}').status_code == 404


def test_account_menu_links_to_rebalance():
    c = app.test_client(); login(c)
    a1, _ = app.config['IDS']
    r = c.get(f'/view_account/{a1}')
    assert r.status_code == 200 and b'Rebalance Planner' in r.data
    assert b'Rebalance Planner' in c.get(f'/view_allocation/{a1}').data


def test_dashboard_default_and_custom_layout():
    c = app.test_client(); login(c)
    r = c.get('/dashboard')
    assert r.status_code == 200
    assert b'Customize' in r.data and b'Benchmark Comparison' in r.data
    assert b'Allocation Drift</div>' not in r.data           # off by default

    r = c.post('/dashboard/layout', json={'widgets': ['drift', 'summary']})
    assert r.status_code == 200 and r.json['widgets'] == ['drift', 'summary']
    html = c.get('/dashboard').data
    assert b'Allocation Drift</div>' in html and b'Benchmark Comparison' not in html
    assert html.index(b'Allocation Drift</div>') < html.index(b'Total Portfolio Value')
    assert b'Roth' in html and b'pts' in html                 # drift row for the Roth

    assert c.post('/dashboard/layout', json={'widgets': ['nope']}).status_code == 400
    r = c.post('/dashboard/layout', json={'reset': True})
    assert r.json['widgets'] == DEFAULT_LAYOUT
    with app.app_context():
        assert User.query.filter_by(username='chris').one().dashboard_layout is None


def test_layout_survives_bad_saved_value():
    assert get_layout(SimpleNamespace(dashboard_layout='not json')) == DEFAULT_LAYOUT
    assert get_layout(SimpleNamespace(dashboard_layout='["accounts","gone","accounts"]')) == ['accounts']


def test_help_documents_new_features():
    c = app.test_client(); login(c)
    html = c.get('/help').data
    for s in (b'help-benchmark', b'help-rebalance', b'Customize'):
        assert s in html


# ── MCP tools ─────────────────────────────────────────────────────────────

def test_mcp_tools():
    from flask_app.mcp import tools as T
    from flask_app.mcp.server import TOOLS
    names = {t['name'] for t in TOOLS}
    assert {'compare_to_benchmark', 'rebalance_plan'} <= names
    with app.app_context():
        u = User.query.filter_by(username='chris').one()
        a1, ao = app.config['IDS']
        out = T.rebalance_plan(u, a1, cash_amount=500)
        assert out['trades'] and out['account_id'] == a1 and 'Nothing was recorded' in out['instructions']
        assert T.rebalance_plan(u, a1, mode='full')['trades'][0]['action'] == 'sell'
        with pytest.raises(T.ToolError):
            T.rebalance_plan(u, ao)
        with pytest.raises(T.ToolError):
            T.rebalance_plan(u, a1, mode='bad')
        cmp = T.compare_to_benchmark(u, a1, period='all')
        assert cmp['points'][0]['date'] == START.isoformat() and 'sp500' in cmp['points'][-1]
        assert T.compare_to_benchmark(u, period='all')['scope'] == 'all accounts'
        with pytest.raises(T.ToolError):
            T.compare_to_benchmark(u, a1, period='5y')
