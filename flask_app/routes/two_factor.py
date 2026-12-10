"""
Settings → Two-factor sign-in: turn the authenticator-app step on or off,
and make a new set of backup codes. Optional for every user.
"""
from flask import Blueprint, render_template, redirect, url_for, request, flash, session, make_response
from flask_login import login_required, current_user

from flask_app import db, limiter
from flask_app.utils import two_factor

two_factor_bp = Blueprint('two_factor', __name__)

_SETUP_KEY = 'totp_setup_secret'


def _notify(subject, message):
    """Best-effort security email to the signed-in user (verified email only)."""
    if current_user.email and current_user.email_verified:
        from flask_app.email_utils import send_security_notice
        send_security_notice(current_user.email, current_user.username, subject, message)


def _setup_context():
    secret = session.get(_SETUP_KEY)
    if not secret:
        secret = two_factor.new_secret()
        session[_SETUP_KEY] = secret
    label = current_user.email if current_user.email_verified and current_user.email else current_user.username
    uri = two_factor.provisioning_uri(secret, label)
    return {'qr_svg': two_factor.qr_svg(uri), 'manual_key': two_factor.format_secret(secret)}


def _no_store(html):
    """Pages showing a setup key or backup codes must not be cached."""
    resp = make_response(html)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@two_factor_bp.route('/settings/two-factor')
@login_required
def settings():
    if current_user.totp_enabled:
        session.pop(_SETUP_KEY, None)
        return render_template('two_factor.html', state='on',
                               codes_left=two_factor.backup_codes_left(current_user))
    return _no_store(render_template('two_factor.html', state='setup', **_setup_context()))


@two_factor_bp.route('/settings/two-factor/enable', methods=['POST'])
@login_required
@limiter.limit("10 per minute")
def enable():
    if current_user.totp_enabled:
        return redirect(url_for('two_factor.settings'))
    secret = session.get(_SETUP_KEY)
    if not secret:
        flash('Your setup expired. Scan the new QR code and try again.', 'warning')
        return redirect(url_for('two_factor.settings'))

    step = two_factor.matching_step(secret, request.form.get('code', ''))
    if step is None:
        flash("That code didn't match. Make sure you scanned this page's QR code, then enter the newest code.", 'danger')
        return _no_store(render_template('two_factor.html', state='setup', **_setup_context()))

    codes = two_factor.enable(current_user, secret, step)
    db.session.commit()
    session.pop(_SETUP_KEY, None)
    _notify('Two-factor sign-in is on',
            'Two-factor sign-in was turned on for your WealthTrack account. From now on you will '
            'enter a code from your authenticator app after your password.')
    return _no_store(render_template('two_factor.html', state='codes', codes=codes, just_enabled=True))


@two_factor_bp.route('/settings/two-factor/backup-codes', methods=['POST'])
@login_required
@limiter.limit("10 per minute")
def regenerate_backup_codes():
    if not current_user.totp_enabled:
        return redirect(url_for('two_factor.settings'))
    if not two_factor.verify_totp(current_user, request.form.get('code', '')):
        flash("That code didn't work. Enter the current code from your authenticator app.", 'danger')
        return redirect(url_for('two_factor.settings'))
    codes = two_factor.new_backup_codes(current_user)
    db.session.commit()
    return _no_store(render_template('two_factor.html', state='codes', codes=codes, just_enabled=False))


@two_factor_bp.route('/settings/two-factor/disable', methods=['POST'])
@login_required
@limiter.limit("10 per minute")
def disable():
    if not current_user.totp_enabled:
        return redirect(url_for('two_factor.settings'))
    if not current_user.check_password(request.form.get('password', '')):
        flash('Your password was not correct.', 'danger')
        return redirect(url_for('two_factor.settings'))
    if not two_factor.verify_any(current_user, request.form.get('code', '')):
        flash("That code didn't work. Enter a code from your authenticator app or a backup code.", 'danger')
        return redirect(url_for('two_factor.settings'))
    two_factor.disable(current_user)
    db.session.commit()
    _notify('Two-factor sign-in is off',
            'Two-factor sign-in was turned off for your WealthTrack account. You now sign in with '
            'your password only. If you did not do this, change your password right away.')
    flash('Two-factor sign-in is off. You can turn it back on at any time.', 'info')
    return redirect(url_for('two_factor.settings'))
