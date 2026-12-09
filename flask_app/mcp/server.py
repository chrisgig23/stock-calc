"""
MCP server endpoint: Streamable HTTP transport, stateless, JSON responses.

POST /mcp with a JSON-RPC 2.0 message (or batch). Requires
`Authorization: Bearer <access token>` from the OAuth flow in oauth.py; without
one it answers 401 with a WWW-Authenticate pointer to the resource metadata,
which is what starts sign-in in Claude and ChatGPT.
"""
import json
import logging

from flask import Blueprint, Response, jsonify, request

from flask_app import csrf, db, limiter
from flask_app.mcp import tools as T
from flask_app.mcp.oauth import resource_metadata_url, user_for_bearer

log = logging.getLogger(__name__)

mcp_bp = Blueprint('mcp', __name__)

SUPPORTED_VERSIONS = ['2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05']
SERVER_INFO = {'name': 'wealthtrack', 'title': 'WealthTrack', 'version': '1.0.0'}
INSTRUCTIONS = (
    "WealthTrack is the user's personal stock portfolio tracker. Start with list_accounts to get "
    "account ids; always refer to accounts by account_id because names may repeat. Prices are live "
    "(cached up to 15 minutes) and P&L is computed on the fly from holdings. record_transaction and "
    "set_allocation_targets change the user's data: confirm the details with the user before calling them."
)

_ACCOUNT_ID = {'type': 'integer', 'description': 'Account id from list_accounts.'}
_DATE = {'type': 'string', 'description': 'Date as YYYY-MM-DD.'}
_RO = {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}

TOOLS = [
    {
        'name': 'list_accounts',
        'title': 'List accounts',
        'description': "List the user's WealthTrack accounts with id, name, brokerage and current "
                       'market value, cost basis and unrealized gain.',
        'inputSchema': {'type': 'object', 'properties': {}},
        'annotations': _RO, 'fn': T.list_accounts,
    },
    {
        'name': 'get_portfolio_summary',
        'title': 'Portfolio summary',
        'description': 'Totals, per-account breakdown and per-ticker holdings aggregated across accounts '
                       '(or one account if account_id is given).',
        'inputSchema': {'type': 'object', 'properties': {'account_id': _ACCOUNT_ID}},
        'annotations': _RO, 'fn': T.get_portfolio_summary,
    },
    {
        'name': 'get_positions',
        'title': 'Positions',
        'description': 'Current positions in one account: shares, live price, market value, cost basis, '
                       'average cost, unrealized gain ($ and %), and portfolio weight.',
        'inputSchema': {'type': 'object', 'properties': {'account_id': _ACCOUNT_ID}, 'required': ['account_id']},
        'annotations': _RO, 'fn': T.get_positions,
    },
    {
        'name': 'get_transactions',
        'title': 'Transactions',
        'description': 'Transaction history for one account, newest first, with optional filters, plus '
                       'count and net cash by type over all matches.',
        'inputSchema': {'type': 'object', 'properties': {
            'account_id': _ACCOUNT_ID,
            'ticker': {'type': 'string'},
            'action_type': {'type': 'string', 'enum': T.ACTION_TYPES},
            'start_date': _DATE, 'end_date': _DATE,
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'default': 50},
        }, 'required': ['account_id']},
        'annotations': _RO, 'fn': T.get_transactions,
    },
    {
        'name': 'get_allocation',
        'title': 'Allocation vs target',
        'description': 'Current vs target allocation for the holdings included in allocation in one '
                       'account, with drift and dollars needed to reach target.',
        'inputSchema': {'type': 'object', 'properties': {'account_id': _ACCOUNT_ID}, 'required': ['account_id']},
        'annotations': _RO, 'fn': T.get_allocation,
    },
    {
        'name': 'get_performance_history',
        'title': 'Performance history',
        'description': 'Daily portfolio value over time from end-of-day snapshots (all accounts summed, '
                       'or one account), with change and max drawdown for the period.',
        'inputSchema': {'type': 'object', 'properties': {
            'account_id': _ACCOUNT_ID, 'start_date': _DATE, 'end_date': _DATE,
            'max_points': {'type': 'integer', 'minimum': 2, 'maximum': 2000, 'default': 400},
        }},
        'annotations': _RO, 'fn': T.get_performance_history,
    },
    {
        'name': 'get_quotes',
        'title': 'Quotes',
        'description': 'Current prices for up to 25 ticker symbols.',
        'inputSchema': {'type': 'object', 'properties': {
            'tickers': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 25},
        }, 'required': ['tickers']},
        'annotations': {**_RO, 'idempotentHint': False, 'openWorldHint': True}, 'fn': T.get_quotes,
    },
    {
        'name': 'suggest_purchases',
        'title': 'Suggest purchases',
        'description': "Given cash to invest in an account, suggest whole-share buys that move it toward "
                       "its allocation targets (the app's Purchase Planner). Records nothing.",
        'inputSchema': {'type': 'object', 'properties': {
            'account_id': _ACCOUNT_ID,
            'cash_amount': {'type': 'number', 'exclusiveMinimum': 0},
        }, 'required': ['account_id', 'cash_amount']},
        'annotations': _RO, 'fn': T.suggest_purchases,
    },
    {
        'name': 'compare_to_benchmark',
        'title': 'Compare to benchmark',
        'description': 'Time-weighted return of one account (or all accounts) vs the S&P 500 (SPY) and a '
                       '60/40 portfolio (60% SPY, 40% AGG) over the same period, from daily snapshots. '
                       'Contributions are not counted as gains. Returns summary and daily points.',
        'inputSchema': {'type': 'object', 'properties': {
            'account_id': {**_ACCOUNT_ID, 'description': 'Account id from list_accounts. Omit for all accounts.'},
            'period': {'type': 'string', 'enum': ['1m', '3m', '6m', 'ytd', '1y', 'all'], 'default': '1y'},
            'max_points': {'type': 'integer', 'minimum': 2, 'maximum': 1000, 'default': 120},
        }},
        'annotations': {**_RO, 'idempotentHint': False, 'openWorldHint': True}, 'fn': T.compare_to_benchmark,
    },
    {
        'name': 'rebalance_plan',
        'title': 'Rebalance plan',
        'description': 'Exact whole-share trades that bring one account back to its allocation targets. '
                       'mode "cash_only" only buys underweight holdings with cash_amount (no sales, no tax); '
                       'mode "full" also sells overweight holdings (best for IRAs). Returns trades, '
                       'before/after % per holding and leftover cash. Records nothing.',
        'inputSchema': {'type': 'object', 'properties': {
            'account_id': _ACCOUNT_ID,
            'cash_amount': {'type': 'number', 'minimum': 0, 'default': 0,
                            'description': 'New cash to invest, in dollars.'},
            'mode': {'type': 'string', 'enum': ['cash_only', 'full'], 'default': 'cash_only'},
        }, 'required': ['account_id']},
        'annotations': _RO, 'fn': T.rebalance_plan,
    },
    {
        'name': 'record_transaction',
        'title': 'Record transaction',
        'description': 'Record a transaction in one account. A buy adds shares and cost basis to the '
                       'holding (creating it if needed); a sell removes shares and reduces cost basis '
                       'proportionally. For buy/sell give quantity plus price (per share) or amount '
                       '(total cash). Sign of amount is set from action_type where it is obvious. '
                       'Confirm with the user before calling.',
        'inputSchema': {'type': 'object', 'properties': {
            'account_id': _ACCOUNT_ID,
            'action_type': {'type': 'string', 'enum': T.ACTION_TYPES},
            'date': {**_DATE, 'description': 'Trade date YYYY-MM-DD (default today).'},
            'ticker': {'type': 'string'},
            'quantity': {'type': 'number', 'description': 'Shares.'},
            'price': {'type': 'number', 'description': 'Price per share.'},
            'amount': {'type': 'number', 'description': 'Total cash for the transaction.'},
            'fees': {'type': 'number'},
            'description': {'type': 'string'},
        }, 'required': ['account_id', 'action_type']},
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False,
                        'openWorldHint': False},
        'fn': T.record_transaction,
    },
    {
        'name': 'set_allocation_targets',
        'title': 'Set allocation targets',
        'description': 'Set target allocation percentages for tickers in one account, e.g. '
                       '{"VTI": 60, "VXUS": 30, "BND": 10}. Unlisted tickers keep their targets unless '
                       'remove_unlisted is true. Confirm with the user before calling.',
        'inputSchema': {'type': 'object', 'properties': {
            'account_id': _ACCOUNT_ID,
            'targets': {'type': 'object', 'additionalProperties': {'type': 'number', 'minimum': 0, 'maximum': 100}},
            'remove_unlisted': {'type': 'boolean', 'default': False},
        }, 'required': ['account_id', 'targets']},
        'annotations': {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': True,
                        'openWorldHint': False},
        'fn': T.set_allocation_targets,
    },
]
_BY_NAME = {t['name']: t for t in TOOLS}


def _public_tool(t):
    return {k: v for k, v in t.items() if k != 'fn'}


def _result(id_, result):
    return {'jsonrpc': '2.0', 'id': id_, 'result': result}


def _error(id_, code, message):
    return {'jsonrpc': '2.0', 'id': id_, 'error': {'code': code, 'message': message}}


def _call_tool(user, params):
    name = (params or {}).get('name')
    args = (params or {}).get('arguments') or {}
    tool = _BY_NAME.get(name)
    if not tool:
        return None, f'Unknown tool: {name}'
    if not isinstance(args, dict):
        return None, 'arguments must be an object'
    allowed = set(tool['inputSchema'].get('properties', {}))
    args = {k: v for k, v in args.items() if k in allowed}
    try:
        data = tool['fn'](user, **args)
        text = json.dumps(data, default=str)
        return {'content': [{'type': 'text', 'text': text}], 'structuredContent': data, 'isError': False}, None
    except T.ToolError as e:
        db.session.rollback()
        return {'content': [{'type': 'text', 'text': str(e)}], 'isError': True}, None
    except TypeError as e:
        db.session.rollback()
        return {'content': [{'type': 'text', 'text': f'Bad arguments: {e}'}], 'isError': True}, None
    except Exception:
        db.session.rollback()
        log.exception('MCP tool %s failed', name)
        return {'content': [{'type': 'text', 'text': 'Internal error while running the tool.'}],
                'isError': True}, None


def _handle(user, msg):
    """Handle one JSON-RPC message. Returns a response dict, or None for notifications."""
    if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0' or 'method' not in msg:
        return _error(msg.get('id') if isinstance(msg, dict) else None, -32600, 'Invalid Request')
    id_ = msg.get('id')
    method = msg['method']
    params = msg.get('params') or {}
    if id_ is None:  # notification (e.g. notifications/initialized)
        return None

    if method == 'initialize':
        asked = params.get('protocolVersion')
        version = asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return _result(id_, {
            'protocolVersion': version,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': SERVER_INFO,
            'instructions': INSTRUCTIONS,
        })
    if method == 'ping':
        return _result(id_, {})
    if method == 'tools/list':
        return _result(id_, {'tools': [_public_tool(t) for t in TOOLS]})
    if method == 'tools/call':
        result, err = _call_tool(user, params)
        return _error(id_, -32602, err) if err else _result(id_, result)
    if method in ('resources/list', 'resources/templates/list'):
        return _result(id_, {'resources' if method == 'resources/list' else 'resourceTemplates': []})
    if method == 'prompts/list':
        return _result(id_, {'prompts': []})
    return _error(id_, -32601, f'Method not found: {method}')


def _unauthorized():
    resp = jsonify({'jsonrpc': '2.0', 'id': None,
                    'error': {'code': -32001, 'message': 'Authentication required'}})
    resp.status_code = 401
    resp.headers['WWW-Authenticate'] = (
        f'Bearer resource_metadata="{resource_metadata_url()}", scope="wealthtrack"'
    )
    return resp


@mcp_bp.route('/mcp', methods=['POST', 'GET', 'DELETE'])
@csrf.exempt
@limiter.limit('120 per minute')
def mcp_endpoint():
    auth = request.headers.get('Authorization', '')
    token = auth[7:].strip() if auth[:7].lower() == 'bearer ' else None
    user = user_for_bearer(token)
    if not user:
        return _unauthorized()

    if request.method != 'POST':
        # Stateless server: no SSE stream to open and no session to delete.
        return Response(status=405, headers={'Allow': 'POST'})

    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify(_error(None, -32700, 'Parse error')), 400

    if isinstance(payload, list):
        out = [r for r in (_handle(user, m) for m in payload) if r is not None]
        return (jsonify(out), 200) if out else Response(status=202)
    r = _handle(user, payload)
    return (jsonify(r), 200) if r is not None else Response(status=202)
