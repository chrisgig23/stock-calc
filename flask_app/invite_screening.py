"""Bot screening for "Request an invite code" submissions.

Two kinds of checks:

* Hard checks stop a request before it reaches the admin. Only bots trip them:
  a hidden honeypot field was filled in, or the signed form timestamp is
  missing, forged, older than a day, or the form was sent less than
  MIN_FILL_SECONDS after the page loaded.
* Soft signals never block. They are listed in the admin's notification email
  so a request can be judged at a glance (throwaway email domain, random-looking
  name, link in the note, and so on).

Cloudflare Turnstile is optional: it turns on only when TURNSTILE_SITE_KEY and
TURNSTILE_SECRET_KEY are both set in the environment.
"""
import os
import re
import time

import requests
from flask import current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

# Field names used by the form in signup.html
HONEYPOT_FIELD = 'website'
TIMESTAMP_FIELD = 'form_token'
HEARD_FIELD = 'heard_about'

# value -> label shown in the dropdown and in the admin email
HEARD_OPTIONS = [
    ('search', 'Google or another search engine'),
    ('friend', 'A friend, family member or coworker'),
    ('social', 'Social media, Reddit or a forum'),
    ('ai', 'An AI assistant (Claude, ChatGPT...)'),
    ('other', 'Other (tell us below)'),
]
HEARD_LABELS = dict(HEARD_OPTIONS)

MIN_FILL_SECONDS = 3        # faster than this = bot, dropped
FAST_FILL_SECONDS = 8       # faster than this = flagged in the email
MAX_FORM_AGE = 24 * 3600    # form tokens expire after a day

TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'

# Common throwaway-email providers. Not exhaustive; it only adds a warning.
DISPOSABLE_DOMAINS = {
    '10minutemail.com', '20minutemail.com', 'anonaddy.me', 'burnermail.io',
    'dispostable.com', 'dropmail.me', 'emailondeck.com', 'fakeinbox.com',
    'getairmail.com', 'getnada.com', 'guerrillamail.com', 'guerrillamail.net',
    'guerrillamailblock.com', 'inboxkitten.com', 'mail.tm', 'mailcatch.com',
    'maildrop.cc', 'mailinator.com', 'mailnesia.com', 'mailpoof.com',
    'mintemail.com', 'moakt.com', 'mohmal.com', 'mytemp.email', 'sharklasers.com',
    'spam4.me', 'spamgourmet.com', 'temp-mail.io', 'temp-mail.org', 'tempail.com',
    'tempmail.com', 'tempmail.net', 'tempmailo.com', 'tempr.email',
    'throwawaymail.com', 'trashmail.com', 'yopmail.com', 'yopmail.net',
}

_VOWELS = set('aeiouy')
_LINK_RE = re.compile(r'(https?://|www\.|\b[a-z0-9-]+\.(com|net|org|io|ru|xyz|top|biz|info)\b)', re.I)


def _serializer():
    secret = current_app.config['SECRET_KEY']
    if isinstance(secret, bytes):
        secret = secret.decode('utf-8', 'replace')
    return URLSafeTimedSerializer(secret)


def make_form_token() -> str:
    """Signed timestamp embedded in the form when the page is rendered."""
    return _serializer().dumps({'t': time.time()}, salt='invite-request-form')


def _fill_seconds(token: str):
    """Seconds between page render and submit, or None if the token is bad."""
    if not token:
        return None
    try:
        data = _serializer().loads(token, salt='invite-request-form', max_age=MAX_FORM_AGE)
        secs = time.time() - float(data['t'])
        return max(0.0, secs) if secs <= MAX_FORM_AGE else None
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None


def turnstile_site_key():
    """Site key when Turnstile is fully configured, else None."""
    site, secret = os.getenv('TURNSTILE_SITE_KEY', ''), os.getenv('TURNSTILE_SECRET_KEY', '')
    return site if site and secret else None


def verify_turnstile(response_token: str, remote_ip: str):
    """True = passed, False = failed, None = Cloudflare could not be reached."""
    try:
        r = requests.post(TURNSTILE_VERIFY_URL, timeout=5, data={
            'secret': os.getenv('TURNSTILE_SECRET_KEY', ''),
            'response': response_token or '',
            'remoteip': remote_ip or '',
        })
        return bool(r.json().get('success'))
    except Exception as e:  # network trouble must not lock real people out
        print(f'[invite] Turnstile check failed to run: {e}')
        return None


def _looks_random(word: str, max_consonants: int = 4) -> bool:
    """Heuristic for keyboard-mash strings like 'xkqvbrt' or 'aB3kQ9zP'."""
    w = word.lower()
    letters = re.sub(r'[^a-z]', '', w)
    if len(letters) >= 4 and not (_VOWELS & set(letters)):
        return True
    if re.search(r'[^aeiouy\W\d_]{%d,}' % (max_consonants + 1), w):  # long consonant run
        return True
    if len(re.findall(r'[a-z][A-Z]', word)) >= 2:     # cAmEl noise inside one word
        return True
    return False


def soft_signals(name: str, email: str, note: str, heard: str, fill_seconds):
    """Warning signs to show the admin. An empty list means nothing stood out."""
    signals = []
    local, _, domain = email.partition('@')
    domain = domain.lower()

    if domain in DISPOSABLE_DOMAINS:
        signals.append(f'Throwaway email provider ({domain})')
    if any(_looks_random(part) for part in name.split()) or re.search(r'\d', name):
        signals.append('Name looks random or has numbers')
    # Emails often glue an initial to a surname (cschwartz), so allow a longer run.
    if _looks_random(re.sub(r'[\d._+-]', '', local) or local, max_consonants=5) or len(re.findall(r'\d', local)) >= 5:
        signals.append('Email address looks random')
    if note and _LINK_RE.search(note):
        signals.append('Note contains a link')
    if heard not in HEARD_LABELS:
        signals.append('"How did you hear about us?" was skipped')
    if fill_seconds is not None and fill_seconds < FAST_FILL_SECONDS:
        signals.append(f'Form filled in {fill_seconds:.0f} s (unusually fast)')
    return signals


def hard_block_reason(form) -> str:
    """Return why a request should be dropped silently, or '' if it may go through."""
    if form.get(HONEYPOT_FIELD, '').strip():
        return 'honeypot filled'
    secs = _fill_seconds(form.get(TIMESTAMP_FIELD, ''))
    if secs is None:
        return 'missing, forged or expired form token'
    if secs < MIN_FILL_SECONDS:
        return f'submitted {secs:.1f} s after page load'
    return ''


def fill_seconds(form):
    return _fill_seconds(form.get(TIMESTAMP_FIELD, ''))
