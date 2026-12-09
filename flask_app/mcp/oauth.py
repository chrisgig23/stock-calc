"""
OAuth 2.1 authorization server for the MCP connector.

Just enough of the spec for Claude and ChatGPT custom connectors:
  - RFC 9728 protected resource metadata   /.well-known/oauth-protected-resource[/mcp]
  - RFC 8414 authorization server metadata  /.well-known/oauth-authorization-server
  - RFC 7591 dynamic client registration    POST /oauth/register
  - Authorization code + PKCE (S256 only)   GET/POST /oauth/authorize
  - Token endpoint (code, refresh w/ rotation) POST /oauth/token
  - Revocation (RFC 7009)                   POST /oauth/revoke
  - "Connected apps" settings page          /settings/connected-apps

The user signs in with their normal WealthTrack login and approves on a consent
page. Codes and tokens are random 256-bit strings; only their SHA-256 hashes are
stored.
"""
import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from flask import (Blueprint, jsonify, request, redirect, render_template, session,
                   url_for, flash, abort)
from flask_login import current_user, login_required

from flask_app import db, csrf, limiter
from flask_app.models import OAuthClient, OAuthCode, OAuthToken, User

oauth_bp = Blueprint('oauth', __name__)

SCOPE = 'wealthtrack'
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=60)
CODE_TTL = timedelta(minutes=10)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def sha256(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def base_url() -> str:
    """Public origin, e.g. https://www.wealthtrackapp.com (ProxyFix supplies scheme/host)."""
    return request.url_root.rstrip('/')


def resource_url() -> str:
    return base_url() + '/mcp'


def resource_metadata_url() -> str:
    return base_url() + '/.well-known/oauth-protected-resource/mcp'


def _oauth_error(error, description=None, status=400):
    body = {'error': error}
    if description:
        body['error_description'] = description
    resp = jsonify(body)
    resp.status_code = status
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _is_loopback(uri: str) -> bool:
    p = urlsplit(uri)
    return p.scheme == 'http' and p.hostname in ('localhost', '127.0.0.1', '::1')


def _valid_redirect_uri(uri: str) -> bool:
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    p = urlsplit(uri)
    if p.fragment:
        return False
    return (p.scheme == 'https' and bool(p.hostname)) or _is_loopback(uri)


def _redirect_uri_matches(registered: list, given: str) -> bool:
    if given in registered:
        return True
    # RFC 8252: loopback redirects match on everything but the port.
    if _is_loopback(given):
        g = urlsplit(given)
        for r in registered:
            if _is_loopback(r):
                rp = urlsplit(r)
                if (rp.scheme, rp.hostname, rp.path) == (g.scheme, g.hostname, g.path):
                    return True
    return False


def _with_params(uri: str, params: dict) -> str:
    p = urlsplit(uri)
    q = parse_qsl(p.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ''))


def _client_authenticated(client: OAuthClient) -> bool:
    """Public clients need nothing; confidential clients must send their secret."""
    if not client.client_secret_hash:
        return True
    secret = request.form.get('client_secret')
    auth = request.authorization
    if auth and auth.type == 'basic' and auth.username == client.client_id:
        secret = auth.password
    return bool(secret) and secrets.compare_digest(sha256(secret), client.client_secret_hash)


def _issue_tokens(client_id: str, user_id: int, scope: str):
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = datetime.utcnow()
    db.session.add(OAuthToken(
        client_id=client_id, user_id=user_id, scope=scope,
        access_token_hash=sha256(access), refresh_token_hash=sha256(refresh),
        access_expires_at=now + ACCESS_TTL, refresh_expires_at=now + REFRESH_TTL,
    ))
    db.session.commit()
    resp = jsonify({
        'access_token': access,
        'token_type': 'Bearer',
        'expires_in': int(ACCESS_TTL.total_seconds()),
        'refresh_token': refresh,
        'scope': scope,
    })
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Pragma'] = 'no-cache'
    return resp


def user_for_bearer(token: str):
    """Return the User for a valid, unexpired access token, else None."""
    if not token:
        return None
    row = OAuthToken.query.filter_by(access_token_hash=sha256(token), revoked=False).first()
    if not row or row.access_expires_at < datetime.utcnow():
        return None
    now = datetime.utcnow()
    if not row.last_used_at or (now - row.last_used_at).total_seconds() > 300:
        row.last_used_at = now
        db.session.commit()
    return db.session.get(User, row.user_id)


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

@oauth_bp.route('/.well-known/oauth-protected-resource')
@oauth_bp.route('/.well-known/oauth-protected-resource/mcp')
def protected_resource_metadata():
    return jsonify({
        'resource': resource_url(),
        'authorization_servers': [base_url()],
        'scopes_supported': [SCOPE],
        'bearer_methods_supported': ['header'],
        'resource_name': 'WealthTrack',
    })


@oauth_bp.route('/.well-known/oauth-authorization-server')
@oauth_bp.route('/.well-known/oauth-authorization-server/mcp')
@oauth_bp.route('/.well-known/openid-configuration')
def authorization_server_metadata():
    b = base_url()
    return jsonify({
        'issuer': b,
        'authorization_endpoint': b + '/oauth/authorize',
        'token_endpoint': b + '/oauth/token',
        'registration_endpoint': b + '/oauth/register',
        'revocation_endpoint': b + '/oauth/revoke',
        'scopes_supported': [SCOPE],
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code', 'refresh_token'],
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': ['none', 'client_secret_post', 'client_secret_basic'],
        'revocation_endpoint_auth_methods_supported': ['none', 'client_secret_post', 'client_secret_basic'],
    })


# ---------------------------------------------------------------------------
# dynamic client registration
# ---------------------------------------------------------------------------

@oauth_bp.route('/oauth/register', methods=['POST'])
@csrf.exempt
@limiter.limit('20 per hour')
def register():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _oauth_error('invalid_client_metadata', 'Body must be a JSON object.')
    uris = data.get('redirect_uris')
    if not isinstance(uris, list) or not uris or len(uris) > 10 or not all(_valid_redirect_uri(u) for u in uris):
        return _oauth_error('invalid_redirect_uri', 'redirect_uris must be https (or loopback http) URLs.')
    grant_types = data.get('grant_types') or ['authorization_code', 'refresh_token']
    if 'authorization_code' not in grant_types:
        return _oauth_error('invalid_client_metadata', 'authorization_code grant is required.')

    method = data.get('token_endpoint_auth_method') or 'none'
    if method not in ('none', 'client_secret_post', 'client_secret_basic'):
        return _oauth_error('invalid_client_metadata', f'Unsupported token_endpoint_auth_method {method}.')

    name = str(data.get('client_name') or 'MCP client')[:200]
    client_id = secrets.token_urlsafe(24)
    secret = secrets.token_urlsafe(32) if method != 'none' else None
    client = OAuthClient(client_id=client_id, client_name=name, redirect_uris=json.dumps(uris),
                         client_secret_hash=sha256(secret) if secret else None)
    db.session.add(client)
    db.session.commit()

    body = {
        'client_id': client_id,
        'client_id_issued_at': int(client.created_at.timestamp()),
        'client_name': name,
        'redirect_uris': uris,
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'token_endpoint_auth_method': method,
        'scope': SCOPE,
    }
    if secret:
        body['client_secret'] = secret
        body['client_secret_expires_at'] = 0
    resp = jsonify(body)
    resp.status_code = 201
    resp.headers['Cache-Control'] = 'no-store'
    return resp


# ---------------------------------------------------------------------------
# authorize (login + consent)
# ---------------------------------------------------------------------------

def _authorize_params():
    src = request.form if request.method == 'POST' else request.args
    return {k: src.get(k) for k in ('response_type', 'client_id', 'redirect_uri', 'state',
                                     'code_challenge', 'code_challenge_method', 'scope', 'resource')}


@oauth_bp.route('/oauth/authorize', methods=['GET', 'POST'])
def authorize():
    p = _authorize_params()
    client = OAuthClient.query.filter_by(client_id=p['client_id'] or '').first()
    # Errors before the redirect URI is trusted are shown to the user, never redirected.
    if not client:
        return render_template('oauth_error.html', message='Unknown app. Remove the connector and add it again.'), 400
    registered = json.loads(client.redirect_uris)
    if not p['redirect_uri'] or not _redirect_uri_matches(registered, p['redirect_uri']):
        return render_template('oauth_error.html', message='This app sent a redirect address it did not register.'), 400

    def back(**params):
        return redirect(_with_params(p['redirect_uri'], {**params, 'state': p['state']}))

    if p['response_type'] != 'code':
        return back(error='unsupported_response_type')
    if not p['code_challenge'] or p['code_challenge_method'] != 'S256':
        return back(error='invalid_request', error_description='PKCE with S256 is required.')
    if p['resource'] and p['resource'].rstrip('/') != resource_url():
        return back(error='invalid_target', error_description='Unknown resource.')

    if not current_user.is_authenticated:
        # Come back here after the normal login page.
        session['post_login_next'] = request.full_path
        # Keep the login page's idle-timeout check from wiping post_login_next.
        session['last_activity'] = datetime.now(timezone.utc).isoformat()
        flash(f'Sign in to connect {client.client_name} to WealthTrack.', 'info')
        return redirect(url_for('auth.login'))

    if request.method == 'GET':
        return render_template('oauth_consent.html', client=client, params=p,
                               redirect_host=urlsplit(p['redirect_uri']).hostname)

    if request.form.get('decision') != 'allow':
        return back(error='access_denied')

    code = secrets.token_urlsafe(32)
    db.session.add(OAuthCode(
        code_hash=sha256(code), client_id=client.client_id, user_id=current_user.id,
        redirect_uri=p['redirect_uri'], code_challenge=p['code_challenge'], scope=SCOPE,
        resource=p['resource'], expires_at=datetime.utcnow() + CODE_TTL,
    ))
    db.session.commit()
    return back(code=code)


# ---------------------------------------------------------------------------
# token
# ---------------------------------------------------------------------------

@oauth_bp.route('/oauth/token', methods=['POST'])
@csrf.exempt
@limiter.limit('60 per minute')
def token():
    f = request.form
    grant = f.get('grant_type')
    client_id = f.get('client_id')
    if not client_id and request.authorization and request.authorization.type == 'basic':
        client_id = request.authorization.username
    client = OAuthClient.query.filter_by(client_id=client_id or '').first()
    if not client or not _client_authenticated(client):
        return _oauth_error('invalid_client', status=401)

    if grant == 'authorization_code':
        row = OAuthCode.query.filter_by(code_hash=sha256(f.get('code', ''))).first()
        if not row or row.client_id != client.client_id:
            return _oauth_error('invalid_grant', 'Unknown code.')
        if row.used:
            # Code replay: revoke anything issued from it (RFC 6749 4.1.2).
            OAuthToken.query.filter_by(client_id=client.client_id, user_id=row.user_id).update({'revoked': True})
            db.session.commit()
            return _oauth_error('invalid_grant', 'Code already used.')
        row.used = True
        db.session.commit()
        if row.expires_at < datetime.utcnow():
            return _oauth_error('invalid_grant', 'Code expired.')
        if f.get('redirect_uri') and f.get('redirect_uri') != row.redirect_uri:
            return _oauth_error('invalid_grant', 'redirect_uri mismatch.')
        verifier = f.get('code_verifier') or ''
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        if not verifier or not secrets.compare_digest(expected, row.code_challenge):
            return _oauth_error('invalid_grant', 'PKCE verification failed.')
        return _issue_tokens(client.client_id, row.user_id, row.scope or SCOPE)

    if grant == 'refresh_token':
        row = OAuthToken.query.filter_by(refresh_token_hash=sha256(f.get('refresh_token', ''))).first()
        if (not row or row.revoked or row.client_id != client.client_id
                or (row.refresh_expires_at and row.refresh_expires_at < datetime.utcnow())):
            return _oauth_error('invalid_grant', 'Refresh token is invalid or expired.')
        # Rotate: the old grant row is retired, a new one is issued.
        row.revoked = True
        row.refresh_token_hash = None
        db.session.commit()
        return _issue_tokens(client.client_id, row.user_id, row.scope or SCOPE)

    return _oauth_error('unsupported_grant_type')


@oauth_bp.route('/oauth/revoke', methods=['POST'])
@csrf.exempt
@limiter.limit('60 per minute')
def revoke():
    tok = request.form.get('token', '')
    h = sha256(tok)
    row = (OAuthToken.query.filter_by(access_token_hash=h).first()
           or OAuthToken.query.filter_by(refresh_token_hash=h).first())
    if row:
        row.revoked = True
        db.session.commit()
    return ('', 200)


# ---------------------------------------------------------------------------
# settings: connected apps
# ---------------------------------------------------------------------------

@oauth_bp.route('/settings/connected-apps')
@login_required
def connected_apps():
    now = datetime.utcnow()
    rows = (db.session.query(OAuthToken, OAuthClient)
            .join(OAuthClient, OAuthClient.client_id == OAuthToken.client_id)
            .filter(OAuthToken.user_id == current_user.id, OAuthToken.revoked == False,  # noqa: E712
                    OAuthToken.refresh_expires_at > now)
            .order_by(OAuthToken.created_at.desc()).all())
    # One line per app (client); a client may hold several live grants.
    apps = {}
    for tok, client in rows:
        a = apps.setdefault(client.client_id, {'client_id': client.client_id, 'name': client.client_name,
                                               'connected': tok.created_at, 'last_used': tok.last_used_at})
        a['connected'] = min(a['connected'], tok.created_at)
        if tok.last_used_at and (not a['last_used'] or tok.last_used_at > a['last_used']):
            a['last_used'] = tok.last_used_at
    return render_template('connected_apps.html', apps=list(apps.values()),
                           mcp_url=resource_url())


@oauth_bp.route('/settings/connected-apps/<client_id>/disconnect', methods=['POST'])
@login_required
def disconnect_app(client_id):
    n = (OAuthToken.query.filter_by(user_id=current_user.id, client_id=client_id, revoked=False)
         .update({'revoked': True}))
    db.session.commit()
    if not n:
        abort(404)
    flash('App disconnected. It can no longer reach your WealthTrack data.', 'success')
    return redirect(url_for('oauth.connected_apps'))
