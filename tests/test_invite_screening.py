"""Bot screening on the "Request an invite code" form."""
import os, re, time

os.environ['FLASK_ENV'] = 'development'
os.environ.setdefault('SECRET_KEY', 'test')

import pytest
from flask_app import app, db
import flask_app.email_utils as eu
from flask_app import invite_screening as scr
from flask_app.models import InviteCode

SENT = []
ORIG_SEND = eu.send_invite_request_notification


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    SENT.clear()
    monkeypatch.setattr(eu, 'send_invite_request_notification',
                        lambda *a, **k: SENT.append((a, k)) or True)
    monkeypatch.delenv('TURNSTILE_SITE_KEY', raising=False)
    monkeypatch.delenv('TURNSTILE_SECRET_KEY', raising=False)
    from flask_app import limiter; limiter.enabled = False
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, RATELIMIT_ENABLED=False,
                      SESSION_COOKIE_SECURE=False, SESSION_COOKIE_NAME='session')
    with app.app_context():
        db.drop_all(); db.create_all()
        db.session.add(InviteCode(code='WELCOME')); db.session.commit()
    yield


def _token(age):
    with app.test_request_context():
        return scr._serializer().dumps({'t': time.time() - age}, salt='invite-request-form')


def _post(client, **over):
    data = {'requester_name': 'Jane Smith', 'requester_email': 'jane.smith@gmail.com',
            'requester_note': '', 'heard_about': 'search', 'form_token': _token(30), 'website': ''}
    data.update(over)
    return client.post('/signup/request-code', data=data, follow_redirects=True)


def test_form_renders_new_fields():
    html = app.test_client().get('/signup').get_data(as_text=True)
    assert 'How did you hear about us?' in html
    assert 'name="website"' in html and 'name="form_token"' in html
    assert 'cf-turnstile' not in html            # off without keys


def test_clean_request_reaches_admin():
    r = _post(app.test_client())
    assert b'Request sent' in r.data
    assert len(SENT) == 1
    s = SENT[0][1]['screening']
    assert s['heard'] == 'Google or another search engine' and s['signals'] == []


@pytest.mark.parametrize('over', [
    {'website': 'http://spam.example'},          # honeypot
    {'form_token': ''},                          # no token
    {'form_token': 'forged.token.value'},        # bad signature
    {'form_token': None},                        # set below: too fast
])
def test_bots_dropped_silently(over):
    if over.get('form_token', 1) is None:
        over = {'form_token': _token(0.5)}
    r = _post(app.test_client(), **over)
    assert b'Request sent' in r.data             # bot can't tell
    assert SENT == []


def test_expired_token_dropped():
    _post(app.test_client(), form_token=_token(2 * 86400))
    assert SENT == []


def test_soft_signals_flagged_not_blocked():
    _post(app.test_client(), requester_name='Xkqvbrt Zzplm', requester_email='qwrtzxp88213@mailinator.com',
          requester_note='great site check www.cheap-pills.ru', heard_about='', form_token=_token(5))
    assert len(SENT) == 1
    sig = ' | '.join(SENT[0][1]['screening']['signals'])
    for part in ['Throwaway', 'Name looks random', 'Email address looks random', 'link', 'skipped', 'fast']:
        assert part in sig, part


@pytest.mark.parametrize('name,email', [
    ('Chris Giglio', 'chrisgig23@gmail.com'), ('Mary-Kate O\'Brien', 'mk.obrien@outlook.com'),
    ('DeShawn McDonald', 'dmcdonald@yahoo.com'), ('Christopher Schwartz', 'cschwartz1984@icloud.com'),
])
def test_real_names_not_flagged(name, email):
    assert scr.soft_signals(name, email, 'A friend told me', 'friend', 40) == []


def test_turnstile_failure_asks_again(monkeypatch):
    monkeypatch.setenv('TURNSTILE_SITE_KEY', 'site'); monkeypatch.setenv('TURNSTILE_SECRET_KEY', 'sec')
    monkeypatch.setattr(scr, 'verify_turnstile', lambda *a: False)
    c = app.test_client()
    assert 'cf-turnstile' in c.get('/signup').get_data(as_text=True)
    r = _post(c)
    assert b'verify you are human' in r.data and SENT == []
    monkeypatch.setattr(scr, 'verify_turnstile', lambda *a: None)   # Cloudflare unreachable: let it through
    _post(c)
    assert len(SENT) == 1


def test_email_shows_screening(monkeypatch):
    captured = {}
    monkeypatch.setenv('NOTIFY_EMAIL', 'admin@example.com')
    monkeypatch.setattr(eu, '_get_client', lambda: True)
    monkeypatch.setattr(eu.resend.Emails, 'send', lambda p: captured.update(p))
    ORIG_SEND('Bob', 'bob@yopmail.com', '', deny_url='https://x/deny',
              approve_options=[('WELCOME', 'https://x/ok')],
              screening={'heard': 'Other (tell us below)', 'signals': ['Throwaway email provider (yopmail.com)'],
                         'fill_seconds': 12.0})
    assert captured['subject'].startswith('[Possible spam]')
    assert 'Throwaway email provider' in captured['html'] and 'Other (tell us below)' in captured['html']
    assert '12 seconds' in captured['text']
    captured.clear()
    ORIG_SEND('Jane', 'jane@gmail.com', '', deny_url='https://x/deny',
              approve_options=[('WELCOME', 'https://x/ok')],
              screening={'heard': 'Google or another search engine', 'signals': [], 'fill_seconds': 40.0})
    assert not captured['subject'].startswith('[Possible spam]')
    assert 'looks OK' in captured['html']
