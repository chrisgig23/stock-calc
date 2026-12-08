"""WSGI entry point for the Oracle VM (gunicorn).

Mirrors the PythonAnywhere WSGI file: load the repo-root .env with
override=True, then import the Flask app.
"""
import os
import sys

from dotenv import load_dotenv

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

load_dotenv(os.path.join(ROOT, '.env'), override=True)

from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402

from flask_app import app  # noqa: E402

# Behind the Cloudflare tunnel, cloudflared connects over plain HTTP on
# 127.0.0.1 and passes the real scheme and host in X-Forwarded-* headers.
# Trust one hop so url_for(..., _external=True) (password-reset and invite
# emails) builds https://<public host> links. Only cloudflared can reach
# 127.0.0.1:8001, so these headers can't be spoofed from outside.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

application = app
