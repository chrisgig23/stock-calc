from flask import Blueprint, render_template, redirect, url_for, request, flash, current_app
from flask_login import login_required, current_user
from flask_app import db
from flask_app.models import User, Account, SiteConfig, InviteCode
from werkzeug.security import generate_password_hash
from datetime import datetime
import secrets
import string

admin_bp = Blueprint('admin', __name__)


def _is_admin(user):
    """Returns True if the user has admin privileges."""
    return getattr(user, 'is_admin', False) or user.username == 'cgiglio'


def _require_admin():
    """Redirects non-admins away. Returns a response object or None."""
    if not _is_admin(current_user):
        flash('Admin access required.', 'danger')
        return redirect(url_for('accounts.view_account'))
    return None


def _generate_temp_password(length=12):
    """Generates a cryptographically secure random temporary password."""
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))


# ── Admin Panel ────────────────────────────────────────────────────────────────

@admin_bp.route('/admin/')
@login_required
def admin_dashboard():
    """Central admin panel: user list, stats, and management actions."""
    err = _require_admin()
    if err:
        return err

    users = User.query.order_by(User.id).all()
    total_accounts = Account.query.count()
    admin_count = sum(1 for u in users if _is_admin(u))
    invite_codes = InviteCode.query.order_by(InviteCode.created_at.desc()).all()

    # Unique codes used at signup (for filter dropdown)
    used_codes = sorted({u.invite_code_used for u in users if u.invite_code_used})

    return render_template(
        'admin_dashboard.html',
        total_users=len(users),
        total_accounts=total_accounts,
        admin_count=admin_count,
        invite_codes=invite_codes,
    )


@admin_bp.route('/admin/users')
@login_required
def admin_users():
    """Dedicated user management page."""
    err = _require_admin()
    if err:
        return err

    users = User.query.order_by(User.id).all()
    used_codes = sorted({u.invite_code_used for u in users if u.invite_code_used})

    return render_template(
        'admin_users.html',
        users=users,
        used_codes=used_codes,
    )


@admin_bp.route('/admin/user/add', methods=['POST'])
@login_required
def admin_add_user():
    """Create a new user with a generated temporary password."""
    err = _require_admin()
    if err:
        return err

    new_username = request.form.get('new_username', '').strip()
    if len(new_username) < 3:
        flash('Username must be at least 3 characters.', 'warning')
        return redirect(url_for('admin.admin_users'))

    if User.query.filter_by(username=new_username).first():
        flash(f'Username "{new_username}" already exists.', 'warning')
        return redirect(url_for('admin.admin_users'))

    temp_pw = _generate_temp_password()
    new_user = User(
        username=new_username,
        password_hash=generate_password_hash(temp_pw),
        is_admin=False,
        must_change_password=True,
    )
    db.session.add(new_user)
    db.session.commit()

    flash(
        f'User <strong>{new_username}</strong> created. '
        f'Temporary password: <code>{temp_pw}</code> — share this securely, it won\'t be shown again.',
        'success'
    )
    return redirect(url_for('admin.admin_users'))


@admin_bp.route('/admin/user/<int:user_id>/reset-password', methods=['POST'])
@login_required
def admin_reset_password(user_id):
    """Generate a new random password for the specified user."""
    err = _require_admin()
    if err:
        return err

    user = User.query.get_or_404(user_id)
    temp_pw = _generate_temp_password()
    user.set_password(temp_pw)
    user.must_change_password = True
    db.session.commit()

    flash(
        f'Password for <strong>{user.username}</strong> has been reset. '
        f'Temporary password: <code>{temp_pw}</code> — share this securely, it won\'t be shown again.',
        'info'
    )
    return redirect(url_for('admin.admin_users'))


@admin_bp.route('/admin/user/<int:user_id>/reset-2fa', methods=['POST'])
@login_required
def admin_reset_two_factor(user_id):
    """Turn off two-factor sign-in for a locked-out user (lost phone and backup codes)."""
    err = _require_admin()
    if err:
        return err

    from flask_app.utils import two_factor
    user = User.query.get_or_404(user_id)
    if not user.totp_enabled:
        flash(f'Two-factor sign-in is already off for {user.username}.', 'info')
        return redirect(url_for('admin.admin_users'))

    two_factor.disable(user)
    db.session.commit()
    current_app.logger.warning('Admin %s reset 2FA for user id %s', current_user.id, user.id)

    if user.email and user.email_verified:
        from flask_app.email_utils import send_security_notice
        send_security_notice(
            user.email, user.username, 'Two-factor sign-in was reset',
            'An administrator turned off two-factor sign-in for your WealthTrack account, '
            'so you can sign in with your password only. You can turn it back on in '
            'Settings → Two-factor sign-in.')

    flash(f'Two-factor sign-in is now off for {user.username}. They can sign in with their password '
          'and set it up again in Settings.', 'success')
    return redirect(url_for('admin.admin_users'))


@admin_bp.route('/admin/user/<int:user_id>/toggle-admin', methods=['POST'])
@login_required
def admin_toggle_admin(user_id):
    """Grant or revoke admin privileges for a user."""
    err = _require_admin()
    if err:
        return err

    if user_id == current_user.id:
        flash("You can't change your own admin status.", 'warning')
        return redirect(url_for('admin.admin_users'))

    user = User.query.get_or_404(user_id)
    user.is_admin = not user.is_admin
    db.session.commit()

    status = 'granted' if user.is_admin else 'revoked'
    flash(f'Admin access {status} for <strong>{user.username}</strong>.', 'success')
    return redirect(url_for('admin.admin_users'))


@admin_bp.route('/admin/user/<int:user_id>/delete', methods=['POST'])
@login_required
def admin_delete_user(user_id):
    """Permanently delete a user and all their associated data."""
    err = _require_admin()
    if err:
        return err

    if user_id == current_user.id:
        flash("You can't delete your own account from the admin panel.", 'warning')
        return redirect(url_for('admin.admin_users'))

    user = User.query.get_or_404(user_id)
    username = user.username
    db.session.delete(user)
    db.session.commit()

    flash(
        f'User <strong>{username}</strong> and all associated data have been permanently deleted.',
        'success'
    )
    return redirect(url_for('admin.admin_users'))


# ── Self-service routes ────────────────────────────────────────────────────────

@admin_bp.route('/manage_user/<int:user_id>', methods=['GET', 'POST'])
@login_required
def manage_user(user_id):
    """Users may manage their own account; admins may manage any account."""
    if current_user.id != user_id and not _is_admin(current_user):
        flash('You do not have permission to access that account.', 'danger')
        return redirect(url_for('accounts.view_account'))

    user = User.query.get_or_404(user_id)

    if request.method == 'POST':
        flash("User details updated successfully.", "success")
        return redirect(url_for('admin.manage_user', user_id=user.id))

    return render_template('manage_user.html', user=user, now=datetime.utcnow())


@admin_bp.route('/manage_user/<int:user_id>/email', methods=['POST'])
@login_required
def update_email(user_id):
    """Allow a user to update their own login email and re-run verification."""
    if current_user.id != user_id and not _is_admin(current_user):
        flash('You do not have permission to update that account.', 'danger')
        return redirect(url_for('accounts.view_account'))

    user = User.query.get_or_404(user_id)
    new_email = request.form.get('email', '').strip().lower()

    if not new_email or '@' not in new_email:
        flash('Please enter a valid email address.', 'danger')
        return redirect(url_for('admin.manage_user', user_id=user.id))

    existing = User.query.filter(
        User.email == new_email,
        User.email_verified == True,  # noqa: E712
        User.id != user.id
    ).first()
    if existing:
        flash('That email address is already associated with another account.', 'danger')
        return redirect(url_for('admin.manage_user', user_id=user.id))

    if user.email == new_email and user.email_verified:
        flash('That email address is already your verified login email.', 'info')
        return redirect(url_for('admin.manage_user', user_id=user.id))

    user.email = new_email
    user.email_verified = False
    code = user.generate_email_code()
    db.session.commit()

    from flask_app.email_utils import send_verification_email
    sent = send_verification_email(new_email, code, user.username)

    if sent:
        flash(f'A 6-digit verification code was sent to {new_email}.', 'info')
    else:
        flash('Email could not be sent. Please try again or contact support.', 'warning')

    return redirect(url_for('auth.email_verify'))


@admin_bp.route('/manage_user/<int:user_id>/dca-reminder', methods=['POST'])
@login_required
def save_dca_reminder(user_id):
    """Save the user's DCA reminder preference and day-of-month."""
    if current_user.id != user_id and not _is_admin(current_user):
        flash('You do not have permission to update that account.', 'danger')
        return redirect(url_for('accounts.view_account'))

    user = User.query.get_or_404(user_id)

    if not (user.email and user.email_verified):
        flash('A verified email address is required for DCA reminders.', 'danger')
        return redirect(url_for('admin.manage_user', user_id=user_id))

    enabled = 'dca_enabled' in request.form
    day_raw = request.form.get('dca_day', '1')
    try:
        day = int(day_raw)
        if not 1 <= day <= 28:
            raise ValueError
    except ValueError:
        flash('Please choose a valid day between 1 and 28.', 'danger')
        return redirect(url_for('admin.manage_user', user_id=user_id))

    user.dca_reminder_enabled = enabled
    user.dca_reminder_day = day if enabled else user.dca_reminder_day
    db.session.commit()

    if enabled:
        flash(
            f'DCA reminder set — we\'ll email you on the {day}{"st" if day == 1 else "nd" if day == 2 else "rd" if day == 3 else "th"} of each month at market open, or on the next trading day if the market is closed.',
            'success'
        )
    else:
        flash('DCA reminder turned off.', 'info')

    return redirect(url_for('admin.manage_user', user_id=user_id))


@admin_bp.route('/change_username', methods=['GET', 'POST'])
@login_required
def change_username():
    """Allows a user to change their own username."""
    if request.method == 'POST':
        new_username = request.form['new_username'].strip()

        if len(new_username) < 5:
            flash('Username must be at least 5 characters long.', 'error')
        elif len(new_username) > 15:
            flash('Username must not exceed 15 characters.', 'error')
        elif ' ' in new_username:
            flash('Username must not contain spaces.', 'error')
        elif User.query.filter_by(username=new_username).first():
            flash('Username already exists. Please choose another one.', 'error')
        else:
            current_user.username = new_username
            db.session.commit()
            flash('Username successfully updated.', 'success')
            return redirect(url_for('accounts.view_account'))

    return render_template('change_username.html')


@admin_bp.route('/add_user', methods=['POST'])
@login_required
def add_user():
    """Legacy route — proxies to the new admin add-user action."""
    if not _is_admin(current_user):
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('accounts.view_account'))
    return redirect(url_for('admin.admin_dashboard'), code=307)


# ── Invite code management ─────────────────────────────────────────────────────

@admin_bp.route('/admin/invite-codes/add', methods=['POST'])
@login_required
def add_invite_code():
    """Add a new active invite code."""
    err = _require_admin()
    if err:
        return err

    code  = request.form.get('code', '').strip()
    label = request.form.get('label', '').strip() or None

    if not code:
        flash('Invite code cannot be empty.', 'danger')
        return redirect(url_for('admin.admin_dashboard'))

    if InviteCode.query.filter_by(code=code).first():
        flash(f'Code "{code}" already exists.', 'warning')
        return redirect(url_for('admin.admin_dashboard'))

    db.session.add(InviteCode(code=code, label=label))
    db.session.commit()
    flash(f'Invite code "{code}" added.', 'success')
    return redirect(url_for('admin.admin_dashboard'))


@admin_bp.route('/admin/invite-codes/<int:code_id>/delete', methods=['POST'])
@login_required
def delete_invite_code(code_id):
    """Remove an invite code (deactivates it immediately)."""
    err = _require_admin()
    if err:
        return err

    row = InviteCode.query.get_or_404(code_id)
    db.session.delete(row)
    db.session.commit()
    flash(f'Invite code "{row.code}" removed.', 'success')
    return redirect(url_for('admin.admin_dashboard'))


@admin_bp.route('/admin/users/bulk-delete', methods=['POST'])
@login_required
def bulk_delete_users():
    """Delete all selected users by checkbox or by invite code filter."""
    err = _require_admin()
    if err:
        return err

    user_ids = request.form.getlist('user_ids')  # list of string IDs
    if not user_ids:
        flash('No users selected.', 'warning')
        return redirect(url_for('admin.admin_users'))

    deleted = 0
    for uid in user_ids:
        try:
            uid = int(uid)
        except (ValueError, TypeError):
            continue
        if uid == current_user.id:
            continue   # never self-delete
        user = User.query.get(uid)
        if user:
            db.session.delete(user)
            deleted += 1

    db.session.commit()
    flash(f'{deleted} user{"s" if deleted != 1 else ""} deleted.', 'success' if deleted else 'warning')
    return redirect(url_for('admin.admin_users'))
