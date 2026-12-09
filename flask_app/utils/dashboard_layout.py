"""
dashboard_layout.py — the widgets a user can show, hide and reorder on the Dashboard.

Each user's choice is saved in users.dashboard_layout as a JSON list of widget
ids in display order. NULL means "use the default layout". Unknown ids are
dropped when reading, so removing a widget later never breaks a saved layout.
"""
import json

# (id, title, description, on by default)
WIDGETS = [
    ('summary',     'Summary',               'Total value, cost basis and unrealized gain or loss.', True),
    ('allocation',  'Allocation by ticker',  'Donut chart of how your money is spread across tickers.', True),
    ('growth',      'Portfolio growth',      'Total value over time, from daily snapshots.', True),
    ('performers',  'Top performers',        'Tickers ranked by unrealized % gain.', True),
    ('benchmark',   'Benchmark comparison',  'Your return vs the S&P 500 and a 60/40 portfolio.', True),
    ('drift',       'Allocation drift',      'How far each account is from its targets, with a link to rebalance.', False),
    ('accounts',    'Accounts',              'A card for each account with value and gain or loss.', True),
]
WIDGET_IDS = [w[0] for w in WIDGETS]
DEFAULT_LAYOUT = [w[0] for w in WIDGETS if w[3]]


def get_layout(user):
    """Visible widget ids for this user, in order."""
    raw = getattr(user, 'dashboard_layout', None)
    if not raw:
        return list(DEFAULT_LAYOUT)
    try:
        ids = json.loads(raw)
    except (TypeError, ValueError):
        return list(DEFAULT_LAYOUT)
    if not isinstance(ids, list):
        return list(DEFAULT_LAYOUT)
    seen, out = set(), []
    for i in ids:
        if i in WIDGET_IDS and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def clean_layout(ids):
    """Validate a list posted by the browser. Raises ValueError if it isn't usable."""
    if not isinstance(ids, list):
        raise ValueError('widgets must be a list')
    seen, out = set(), []
    for i in ids:
        if not isinstance(i, str) or i not in WIDGET_IDS:
            raise ValueError(f'unknown widget: {i!r}')
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def widget_menu(layout):
    """All widgets for the Customize panel: visible ones in order, then hidden ones."""
    info = {w[0]: w for w in WIDGETS}
    rows = [{'id': i, 'title': info[i][1], 'desc': info[i][2], 'visible': True} for i in layout]
    rows += [{'id': w[0], 'title': w[1], 'desc': w[2], 'visible': False}
             for w in WIDGETS if w[0] not in layout]
    return rows
