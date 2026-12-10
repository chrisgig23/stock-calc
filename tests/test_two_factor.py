"""Tests for optional two-factor sign-in (TOTP + backup codes), admin reset, and the OAuth connector flow."""
import base64, hashlib, os, secrets, time
from urllib.parse import urlsplit, parse_qs

os.environ['FLASK_ENV'] = 'development'
os.environ.setdefault('SECRET_KEY', 'test')

import pyotp
import pytest
from flask_app import app, db, limiter
from flask_app.models import User
from flask_app.utils import two_factor


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    sent = []
    monkeypatch.setattr('flask_app.email_utils.send_security_notice', lambda *a: sent.append(a) or True)
    app.config['SENT'] = sent
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, RATELIMIT_ENABLED=False,
                      SESSION_COOKIE_SECURE=False, SESSION_COOKIE_NAME='session')
    limiter.enabled = False
    with app.app_context():
        db.drop_all(); db.create_all()
        u = User(username='chris', email='c@example.com', email_verified=True); u.set_password('pw')
        a = User(username='admin1', email='a@example.com', email_verified=True, is_admin=True); a.set_password('pw')
        db.session.add_all([u, a]); db.session.commit()
    yield
    limiter.enabled = True
    with app.app_context():
        db.session.remove(); db.drop_all()


def code_for(secret, offset=0):
    return pyotp.TOTP(secret).at(time.time() + offset)


def turn_on(client):
    """Sign in as chris, run the Settings setup, return (secret, backup codes)."""
    client.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    r = client.get('/settings/two-factor')
    assert r.status_code == 200 and b'<svg' in r.data and r.headers['Cache-Control'] == 'no-store'
    with client.session_transaction() as s:
        secret = s['totp_setup_secret']
    r = client.post('/settings/two-factor/enable', data={'code': code_for(secret)})
    assert r.status_code == 200 and b'Two-factor sign-in is on' in r.data
    codes = [line.split('>')[1].split('<')[0] for line in r.data.decode().split('\n')
             if '<div>' in line and '-' in line and len(line.strip()) == 22]
    flat = r.data.decode()
    import re
    codes = re.findall(r'<div>([a-z0-9]{5}-[a-z0-9]{5})</div>', flat)
    assert len(codes) == 10
    client.get('/logout')
    return secret, codes


def chris():
    return User.query.filter_by(username='chris').first()


# ── unit ────────────────────────────────────────────────────────────────────

def test_matching_step_window_and_format():
    s = two_factor.new_secret()
    assert two_factor.matching_step(s, code_for(s)) is not None
    assert two_factor.matching_step(s, code_for(s, -30)) is not None      # one step late is OK
    assert two_factor.matching_step(s, code_for(s, -120)) is None         # too old
    assert two_factor.matching_step(s, ' ' + code_for(s)[:3] + ' ' + code_for(s)[3:]) is not None
    assert two_factor.matching_step(s, 'abcdef') is None
    assert two_factor.matching_step(None, '123456') is None


# ── setup ───────────────────────────────────────────────────────────────────

def test_setup_requires_correct_code_before_enabling():
    c = app.test_client()
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    c.get('/settings/two-factor')
    r = c.post('/settings/two-factor/enable', data={'code': '000000'})
    assert b"didn&#39;t match" in r.data or b"didn't match" in r.data
    with app.app_context():
        assert not chris().totp_enabled and chris().totp_secret is None


def test_settings_card_shows_recommended_then_on():
    c = app.test_client()
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    with app.app_context():
        uid = chris().id
    r = c.get(f'/manage_user/{uid}')
    assert b'Recommended' in r.data and b'Set up two-factor sign-in' in r.data
    c.get('/logout')
    secret, _ = turn_on(c)
    with app.app_context():
        u = chris()
        assert u.totp_enabled and u.totp_secret == secret
        assert two_factor.backup_codes_left(u) == 10
        assert secret not in (u.totp_backup_codes or '')


# ── login ───────────────────────────────────────────────────────────────────

def test_login_without_2fa_unchanged():
    c = app.test_client()
    r = c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    assert r.status_code == 302 and r.location.endswith('/dashboard')


def test_login_asks_for_code_and_password_alone_is_not_enough():
    c = app.test_client()
    secret, _ = turn_on(c)
    r = c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    assert r.status_code == 302 and r.location.endswith('/login/verify')
    r = c.get('/dashboard')
    assert r.status_code == 302 and '/home' in r.location            # not signed in yet
    r = c.get('/login/verify')
    assert r.status_code == 200 and b'Enter your sign-in code' in r.data
    r = c.post('/login/verify', data={'code': code_for(secret, 30)})
    assert r.status_code == 302 and r.location.endswith('/dashboard')
    r = c.get('/dashboard')
    assert '/home' not in (r.location or '')                         # signed in (no accounts -> add account)


def test_code_cannot_be_replayed():
    c = app.test_client()
    secret, _ = turn_on(c)          # setup used the current step
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    r = c.post('/login/verify', data={'code': code_for(secret)})
    assert r.status_code == 200 and b"didn" in r.data                # same step as setup: rejected
    with app.app_context():
        u = chris(); u.totp_last_step -= 5; db.session.commit()       # pretend time moved on
    r = c.post('/login/verify', data={'code': code_for(secret)})
    assert r.status_code == 302 and r.location.endswith('/dashboard')
    c.get('/logout')
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    r = c.post('/login/verify', data={'code': code_for(secret)})
    assert r.status_code == 200                                      # used again: rejected


def test_backup_code_works_once():
    c = app.test_client()
    _, codes = turn_on(c)
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    r = c.post('/login/verify', data={'code': codes[0].upper()})
    assert r.status_code == 302 and r.location.endswith('/dashboard')
    with app.app_context():
        assert two_factor.backup_codes_left(chris()) == 9
    c.get('/logout')
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    r = c.post('/login/verify', data={'code': codes[0]})
    assert r.status_code == 200


def test_too_many_wrong_codes_sends_back_to_password():
    c = app.test_client()
    turn_on(c)
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    for _ in range(4):
        assert c.post('/login/verify', data={'code': '000000'}).status_code == 200
    r = c.post('/login/verify', data={'code': '000000'})
    assert r.status_code == 302 and '/home' in r.location
    assert c.get('/login/verify').status_code == 302


def test_pending_step_expires():
    c = app.test_client()
    secret, _ = turn_on(c)
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    with c.session_transaction() as s:
        s['2fa_started'] = time.time() - 600
    r = c.post('/login/verify', data={'code': code_for(secret, 30)})
    assert r.status_code == 302 and '/home' in r.location


def test_verify_page_without_password_step_redirects():
    c = app.test_client()
    r = c.get('/login/verify')
    assert r.status_code == 302 and '/home' in r.location


# ── manage / disable ────────────────────────────────────────────────────────

def test_regenerate_and_disable():
    c = app.test_client()
    secret, old = turn_on(c)
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    c.post('/login/verify', data={'code': old[0]})
    r = c.get('/settings/two-factor')
    assert b'Backup codes left: <strong>9</strong>' in r.data
    r = c.post('/settings/two-factor/backup-codes', data={'code': code_for(secret, 30)})
    assert r.status_code == 200 and b'Your old backup codes no longer work' in r.data
    with app.app_context():
        assert two_factor.backup_codes_left(chris()) == 10
        assert not two_factor.use_backup_code(chris(), old[1])
    # wrong password: still on
    c.post('/settings/two-factor/disable', data={'password': 'nope', 'code': code_for(secret, 60)})
    with app.app_context():
        assert chris().totp_enabled
    import re
    new = re.findall(r'<div>([a-z0-9]{5}-[a-z0-9]{5})</div>', r.data.decode())
    c.post('/settings/two-factor/disable', data={'password': 'pw', 'code': new[0]})
    with app.app_context():
        u = chris()
        assert not u.totp_enabled and u.totp_secret is None and u.totp_backup_codes is None
    c.get('/logout')
    r = c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    assert r.location.endswith('/dashboard')


# ── admin reset ─────────────────────────────────────────────────────────────

def test_admin_reset_2fa():
    c = app.test_client()
    turn_on(c)
    with app.app_context():
        uid = chris().id
    # a normal user can't reset anyone
    with app.app_context():
        other = User(username='bob99', email='b@example.com', email_verified=True); other.set_password('pw')
        db.session.add(other); db.session.commit()
    c.post('/home', data={'login_id': 'bob99', 'password': 'pw'})
    c.post(f'/admin/user/{uid}/reset-2fa')
    with app.app_context():
        assert chris().totp_enabled
    c.get('/logout')
    # admin sees the badge + button, and can reset
    c.post('/home', data={'login_id': 'admin1', 'password': 'pw'})
    r = c.get('/admin/users')
    assert b'Reset 2FA' in r.data and f'f-admin_reset_two_factor-{uid}'.encode() in r.data
    r = c.post(f'/admin/user/{uid}/reset-2fa')
    assert r.status_code == 302
    with app.app_context():
        assert not chris().totp_enabled
    c.get('/logout')
    r = c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    assert r.location.endswith('/dashboard')


def test_admin_row_forms_are_not_nested_in_bulk_form():
    c = app.test_client()
    c.post('/home', data={'login_id': 'admin1', 'password': 'pw'})
    html = c.get('/admin/users').data.decode()
    bulk = html[html.index('id="bulk-form"'):]
    bulk = bulk[:bulk.index('</form>')]
    assert '<form' not in bulk


def test_cli_reset():
    c = app.test_client()
    turn_on(c)
    r = app.test_cli_runner().invoke(args=['reset-2fa', 'chris'])
    assert 'now off' in r.output
    with app.app_context():
        assert not chris().totp_enabled


# ── Claude / ChatGPT connector (OAuth) ──────────────────────────────────────

def test_oauth_connect_requires_code_then_returns_to_consent():
    c = app.test_client()
    secret, _ = turn_on(c)
    redirect = 'https://claude.ai/api/mcp/auth_callback'
    r = c.post('/oauth/register', json={'client_name': 'Claude', 'redirect_uris': [redirect],
                                        'token_endpoint_auth_method': 'none'})
    cid = r.json['client_id']
    v = secrets.token_urlsafe(40)
    ch = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b'=').decode()
    q = dict(response_type='code', client_id=cid, redirect_uri=redirect, state='xyz',
             code_challenge=ch, code_challenge_method='S256', scope='wealthtrack',
             resource='http://localhost/mcp')
    r = c.get('/oauth/authorize', query_string=q)
    assert '/home' in r.location
    r = c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    assert r.location.endswith('/login/verify')
    # password alone: authorize still sends to login, no consent, no code
    r = c.get('/oauth/authorize', query_string=q)
    assert r.status_code == 302 and '/home' in r.location
    c.post('/home', data={'login_id': 'chris', 'password': 'pw'})
    r = c.get('/login/verify')
    assert b'connecting your app' in r.data
    r = c.post('/login/verify', data={'code': code_for(secret, 30)})
    assert r.status_code == 302 and r.location.startswith('/oauth/authorize?')
    r = c.get(r.location)
    assert r.status_code == 200 and b'Connect Claude' in r.data
    r = c.post('/oauth/authorize', data={**q, 'decision': 'allow'})
    code = parse_qs(urlsplit(r.location).query)['code'][0]
    r = c.post('/oauth/token', data=dict(grant_type='authorization_code', code=code, client_id=cid,
                                         redirect_uri=redirect, code_verifier=v))
    assert r.status_code == 200 and r.json['refresh_token']
    # refresh keeps the app connected without another sign-in
    r = app.test_client().post('/oauth/token', data=dict(grant_type='refresh_token',
                                                         refresh_token=r.json['refresh_token'], client_id=cid))
    assert r.status_code == 200 and r.json['access_token']
