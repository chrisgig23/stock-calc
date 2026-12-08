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

from flask_app import app as application  # noqa: E402

app = application
