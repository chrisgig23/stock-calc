"""Tests for the MCP connector: OAuth flow end to end, then every tool."""
import base64, hashlib, json, os, secrets
from urllib.parse import urlsplit, parse_qs

os.environ['FLASK_ENV'] = 'development'
os.environ.setdefault('SECRET_KEY', 'test')

import pytest
from flask_app import app, db
from flask_app.models import User, Account, Holding, Allocation, Transaction, PortfolioSnapshot, OAuthToken
import flask_app.utils.price_cache as pc

PRICES = {'VTI': 300.0, 'VXUS': 60.0, 'BND': 70.0, 'AAPL': 200.0}


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(pc, 'get_price', lambda t: PRICES.get(t, 0.0))
    monkeypatch.setattr('flask_app.mcp.tools.get_prices', lambda ts: {t: PRICES.get(t, 0.0) for t in ts})
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, RATELIMIT_ENABLED=False,
                      SESSION_COOKIE_SECURE=False, SESSION_COOKIE_NAME='session')
    with app.app_context():
        db.drop_all(); db.create_all()
        u = User(username='chris', email='c@example.com', email_verified=True); u.set_password('pw')
        o = User(username='other', email='o@example.com', email_verified=True); o.set_password('pw')
        db.session.add_all([u, o]); db.session.commit()
        a1 = Account(account_name='Roth', user_id=u.id, position=0)
        a2 = Account(account_name='Roth', user_id=u.id, position=1)   # duplicate name on purpose
        ao = Account(account_name='Theirs', user_id=o.id, position=0)
        db.session.add_all([a1, a2, ao]); db.session.commit()
        db.session.add_all([
            Holding('VTI', 10, a1.id, cost_basis=2500), Holding('VXUS', 20, a1.id, cost_basis=1300),
            Holding('BND', 10, a1.id, cost_basis=750), Holding('AAPL', 5, a2.id, cost_basis=500),
            Holding('VTI', 100, ao.id, cost_basis=1),
            Allocation(name='VTI', target=60, account_id=a1.id), Allocation(name='VXUS', target=30, account_id=a1.id),
            Allocation(name='BND', target=10, account_id=a1.id),
        ])
        from datetime import date
        db.session.add_all([
            PortfolioSnapshot(account_id=a1.id, snapshot_date=date(2026, 12, 1), total_market_value=5000, total_cost_basis=4500),
            PortfolioSnapshot(account_id=a1.id, snapshot_date=date(2026, 12, 2), total_market_value=4500, total_cost_basis=4500),
            PortfolioSnapshot(account_id=a1.id, snapshot_date=date(2026, 12, 3), total_market_value=5200, total_cost_basis=4500),
            Transaction(account_id=a1.id, date=date(2026, 11, 1), action_type='buy', ticker='VTI', quantity=10, price=250, amount=-2500),
            Transaction(account_id=ao.id, date=date(2026, 11, 1), action_type='buy', ticker='VTI', quantity=1, price=1, amount=-1),
        ])
        db.session.commit()
        app.config['IDS'] = (a1.id, a2.id, ao.id)
    yield
    with app.app_context():
        db.session.remove(); db.drop_all()


def pkce():
    v = secrets.token_urlsafe(40)
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b'=').decode()
    return v, c


def get_token(client, redirect='https://claude.ai/api/mcp/auth_callback'):
    r = client.post('/oauth/register', json={'client_name': 'Claude', 'redirect_uris': [redirect],
                                             'token_endpoint_auth_method': 'none'})
    assert r.status_code == 201, r.data
    cid = r.json['client_id']
    v, c = pkce()
    q = dict(response_type='code', client_id=cid, redirect_uri=redirect, state='xyz',
             code_challenge=c, code_challenge_method='S256', scope='wealthtrack',
             resource='http://localhost/mcp')
    r = client.get('/oauth/authorize', query_string=q)
    assert r.status_code == 302 and '/home' in r.location           # sent to login
    r = client.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    assert r.status_code == 302 and r.location.startswith('/oauth/authorize?'), r.location
    r = client.get(r.location)
    assert r.status_code == 200 and b'Connect Claude' in r.data      # consent page
    r = client.post('/oauth/authorize', data={**q, 'decision': 'allow'})
    assert r.status_code == 302
    loc = urlsplit(r.location); qs = parse_qs(loc.query)
    assert loc.netloc == 'claude.ai' and qs['state'] == ['xyz']
    code = qs['code'][0]
    r = client.post('/oauth/token', data=dict(grant_type='authorization_code', code=code, client_id=cid,
                                              redirect_uri=redirect, code_verifier=v))
    assert r.status_code == 200, r.data
    return cid, r.json, (code, v)


def rpc(client, token, method, params=None, id_=1):
    r = client.post('/mcp', json={'jsonrpc': '2.0', 'id': id_, 'method': method, 'params': params or {}},
                    headers={'Authorization': f'Bearer {token}'})
    return r


def call(client, token, name, **args):
    r = rpc(client, token, 'tools/call', {'name': name, 'arguments': args})
    assert r.status_code == 200, r.data
    return r.json['result']


def test_discovery_and_401():
    c = app.test_client()
    r = c.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
    assert r.status_code == 401
    assert 'resource_metadata="http://localhost/.well-known/oauth-protected-resource/mcp"' in r.headers['WWW-Authenticate']
    m = c.get('/.well-known/oauth-protected-resource/mcp').json
    assert m['resource'] == 'http://localhost/mcp' and m['authorization_servers'] == ['http://localhost']
    a = c.get('/.well-known/oauth-authorization-server').json
    assert a['code_challenge_methods_supported'] == ['S256'] and a['registration_endpoint'].endswith('/oauth/register')
    assert c.post('/mcp', json={}, headers={'Authorization': 'Bearer nope'}).status_code == 401


def test_bad_registration_and_redirects():
    c = app.test_client()
    assert c.post('/oauth/register', json={'redirect_uris': ['http://evil.com/cb']}).status_code == 400
    assert c.post('/oauth/register', json={'redirect_uris': ['http://127.0.0.1:5000/callback']}).status_code == 201
    cid = c.post('/oauth/register', json={'redirect_uris': ['https://good.com/cb']}).json['client_id']
    r = c.get('/oauth/authorize', query_string=dict(client_id=cid, redirect_uri='https://evil.com/cb',
              response_type='code', code_challenge='x', code_challenge_method='S256'))
    assert r.status_code == 400   # never redirect to an unregistered URI


def test_loopback_any_port():
    c = app.test_client()
    cid = c.post('/oauth/register', json={'redirect_uris': ['http://localhost/callback']}).json['client_id']
    _, ch = pkce()
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    r = c.get('/oauth/authorize', query_string=dict(client_id=cid, redirect_uri='http://localhost:51234/callback',
              response_type='code', code_challenge=ch, code_challenge_method='S256'))
    assert r.status_code == 200


def test_full_flow_and_tools():
    c = app.test_client()
    cid, tok, _ = get_token(c)
    at = tok['access_token']
    a1, a2, ao = app.config['IDS']

    r = rpc(c, at, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't'}})
    assert r.json['result']['protocolVersion'] == '2025-06-18'
    assert c.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                  headers={'Authorization': f'Bearer {at}'}).status_code == 202
    names = [t['name'] for t in rpc(c, at, 'tools/list').json['result']['tools']]
    assert len(names) == 12 and 'record_transaction' in names and 'rebalance_plan' in names

    accts = call(c, at, 'list_accounts')['structuredContent']['accounts']
    assert [a['account_id'] for a in accts] == [a1, a2]        # never the other user's
    assert accts[0]['market_value'] == 10*300 + 20*60 + 10*70

    s = call(c, at, 'get_portfolio_summary')['structuredContent']
    assert s['totals']['market_value'] == 5900 and len(s['by_ticker']) == 4

    p = call(c, at, 'get_positions', account_id=a1)['structuredContent']
    vti = next(x for x in p['positions'] if x['ticker'] == 'VTI')
    assert vti['unrealized_gain'] == 500 and vti['avg_cost_per_share'] == 250

    # Other user's account is invisible
    res = call(c, at, 'get_positions', account_id=ao)
    assert res['isError'] and 'No account' in res['content'][0]['text']
    assert call(c, at, 'get_transactions', account_id=ao)['isError']

    t = call(c, at, 'get_transactions', account_id=a1)['structuredContent']
    assert t['matching_count'] == 1 and t['totals_by_type']['buy']['net_amount'] == -2500

    al = call(c, at, 'get_allocation', account_id=a1)['structuredContent']
    assert al['target_total_pct'] == 100

    h = call(c, at, 'get_performance_history', account_id=a1)['structuredContent']
    assert h['summary']['change'] == 200 and h['summary']['max_drawdown_pct'] == -10

    q = call(c, at, 'get_quotes', tickers=['vti', 'ZZZZ'])['structuredContent']['quotes']
    assert q[0] == {'ticker': 'VTI', 'price': 300.0} and q[1]['price'] is None

    sp = call(c, at, 'suggest_purchases', account_id=a1, cash_amount=1000)['structuredContent']
    assert sp['suggested_total_cost'] <= 1000 and sp['suggestions']

    # Writes
    r = call(c, at, 'record_transaction', account_id=a1, action_type='buy', ticker='vti', quantity=2, price=300,
             date='2026-12-09')['structuredContent']
    assert r['recorded']['amount'] == -600 and r['holding_after'] == {'ticker': 'VTI', 'quantity': 12, 'cost_basis': 3100}
    r = call(c, at, 'record_transaction', account_id=a1, action_type='sell', ticker='VTI', quantity=6, amount=1900)['structuredContent']
    assert r['recorded']['amount'] == 1900 and r['holding_after']['quantity'] == 6 and r['holding_after']['cost_basis'] == 1550
    assert call(c, at, 'record_transaction', account_id=a1, action_type='sell', ticker='VTI', quantity=99, amount=1)['isError']
    r = call(c, at, 'record_transaction', account_id=a1, action_type='dividend', ticker='VTI', amount=-12.5)['structuredContent']
    assert r['recorded']['amount'] == 12.5 and r['recorded']['source'] == 'mcp'
    assert call(c, at, 'record_transaction', account_id=ao, action_type='fee', amount=1)['isError']

    r = call(c, at, 'set_allocation_targets', account_id=a1, targets={'VTI': 50, 'VXUS': 40})['structuredContent']
    assert r['included_target_total_pct'] == 100 and 'warning' not in r
    r = call(c, at, 'set_allocation_targets', account_id=a1, targets={'VTI': 70}, remove_unlisted=True)['structuredContent']
    assert r['removed'] and 'warning' in r

    assert rpc(c, at, 'nope').json['error']['code'] == -32601
    assert rpc(c, at, 'tools/call', {'name': 'nope'}).json['error']['code'] == -32602

    # Refresh rotates; old refresh token dies; old access token dies with it
    r = c.post('/oauth/token', data=dict(grant_type='refresh_token', refresh_token=tok['refresh_token'], client_id=cid))
    assert r.status_code == 200
    new = r.json
    assert c.post('/oauth/token', data=dict(grant_type='refresh_token', refresh_token=tok['refresh_token'],
                                            client_id=cid)).status_code == 400
    assert rpc(c, at, 'ping').status_code == 401
    assert rpc(c, new['access_token'], 'ping').status_code == 200

    # Connected apps page lists it; disconnect revokes
    page = c.get('/settings/connected-apps')
    assert page.status_code == 200 and b'Claude' in page.data
    assert c.post(f'/settings/connected-apps/{cid}/disconnect').status_code == 302
    assert rpc(c, new['access_token'], 'ping').status_code == 401


def test_pkce_wrong_verifier_and_deny():
    c = app.test_client()
    cid = c.post('/oauth/register', json={'redirect_uris': ['https://x.com/cb']}).json['client_id']
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    _, ch = pkce()
    q = dict(response_type='code', client_id=cid, redirect_uri='https://x.com/cb', state='s',
             code_challenge=ch, code_challenge_method='S256')
    r = c.post('/oauth/authorize', data={**q, 'decision': 'deny'})
    assert 'error=access_denied' in r.location
    r = c.post('/oauth/authorize', data={**q, 'decision': 'allow'})
    code = parse_qs(urlsplit(r.location).query)['code'][0]
    r = c.post('/oauth/token', data=dict(grant_type='authorization_code', code=code, client_id=cid,
                                         code_verifier='wrong'))
    assert r.status_code == 400 and r.json['error'] == 'invalid_grant'


def test_confidential_client():
    c = app.test_client()
    reg = c.post('/oauth/register', json={'redirect_uris': ['https://chatgpt.com/cb'],
                                          'token_endpoint_auth_method': 'client_secret_post'}).json
    assert reg['client_secret']
    r = c.post('/oauth/token', data=dict(grant_type='refresh_token', refresh_token='x', client_id=reg['client_id']))
    assert r.status_code == 401   # secret missing


def test_code_replay_revokes_tokens():
    c = app.test_client()
    cid, tok, (code, v) = get_token(c)
    assert rpc(c, tok['access_token'], 'ping').status_code == 200
    r = c.post('/oauth/token', data=dict(grant_type='authorization_code', code=code, client_id=cid, code_verifier=v))
    assert r.status_code == 400
    assert rpc(c, tok['access_token'], 'ping').status_code == 401
