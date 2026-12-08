#!/usr/bin/env bash
# Rebuild WealthTrack on a fresh Ubuntu (ARM or x86) VM.
#
# Usage:
#   deploy/setup.sh --dump /path/to/wealthtrack.dump --env /path/to/wealthtrack.env [--branch BRANCH]
#
#   --dump    pg_dump -Fc file to restore (only restored into an EMPTY database)
#   --env     the app's .env from the old host; every value is kept except
#             DATABASE_URL, which is rewritten to the local Postgres database
#   --branch  git branch to deploy (default: the branch this script came from, else dev)
#
# Safe to re-run. Prints no secrets. Run as the ubuntu user (uses sudo).
# The daily job timers are installed but left DISABLED; enable them at cutover:
#   sudo systemctl enable --now wealthtrack-dca-reminders.timer wealthtrack-snapshot.timer
set -euo pipefail

REPO_URL="https://github.com/chrisgig23/stock-calc.git"
APP_DIR="$HOME/wealthtrack"
DB_NAME="wealthtrack"
DB_USER="stock_calc_app"
PORT=8001
DUMP="" ; ENV_IN="" ; BRANCH=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dump)   DUMP="$2"; shift 2 ;;
    --env)    ENV_IN="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "$DUMP" ] && [ -f "$DUMP" ] || { echo "--dump FILE is required" >&2; exit 2; }
[ -n "$ENV_IN" ] && [ -f "$ENV_IN" ] || { echo "--env FILE is required" >&2; exit 2; }
if [ -z "$BRANCH" ]; then
  SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
  BRANCH="$(git -C "$SCRIPT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo dev)"
  [ "$BRANCH" = "HEAD" ] && BRANCH=dev
fi
umask 077

echo "== 1/7 packages"
need=()
for p in git postgresql python3-venv curl; do dpkg -s "$p" >/dev/null 2>&1 || need+=("$p"); done
if [ ${#need[@]} -gt 0 ]; then
  # NEEDRESTART_MODE=l: list services that need a restart instead of restarting
  # them, so installing packages never bounces other apps on this host.
  sudo apt-get update -qq
  sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y -qq "${need[@]}"
fi

echo "== 2/7 code ($BRANCH)"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" checkout -q "$BRANCH"
  if git -C "$APP_DIR" fetch -q origin "$BRANCH" 2>/dev/null; then
    git -C "$APP_DIR" merge -q --ff-only FETCH_HEAD
  else
    echo "  (branch $BRANCH not on origin; using the local checkout)"
  fi
else
  git clone -q --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
git -C "$APP_DIR" log --oneline -1

echo "== 3/7 virtualenv"
[ -x "$APP_DIR/.venv/bin/python" ] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" gunicorn psycopg2-binary pandas_market_calendars

echo "== 4/7 postgres role + database"
# Reuse the password already in the app's .env if there is one, else make a new one.
PW=""
if [ -f "$APP_DIR/.env" ]; then
  PW="$(sed -nE "s#^DATABASE_URL=['\"]?postgresql://$DB_USER:([^@]+)@(127\.0\.0\.1|localhost)(:5432)?/$DB_NAME['\"]?\$#\1#p" "$APP_DIR/.env" | head -1)"
fi
[ -n "$PW" ] || PW="$(openssl rand -hex 24)"
cd /tmp
if sudo -u postgres psql -tAc "select 1 from pg_roles where rolname='$DB_USER'" | grep -q 1; then verb=ALTER; else verb=CREATE; fi
printf "%s ROLE %s LOGIN PASSWORD :'pw';\n" "$verb" "$DB_USER" | sudo -u postgres psql -q -v ON_ERROR_STOP=1 -v pw="$PW" >/dev/null
sudo -u postgres psql -tAc "select 1 from pg_database where datname='$DB_NAME'" | grep -q 1 \
  || sudo -u postgres createdb -O "$DB_USER" "$DB_NAME"
export PGPASSWORD="$PW"
PSQL=(psql -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" -tA)
tables="$("${PSQL[@]}" -c "select count(*) from information_schema.tables where table_schema='public'")"
if [ "$tables" = "0" ]; then
  echo "restoring $DUMP"
  # Errors about roles that only exist on the old host (default privileges) are expected.
  pg_restore --no-owner --role="$DB_USER" -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" "$DUMP" || true
else
  echo "database already has $tables tables; not restoring"
fi
for t in users accounts holdings transactions portfolio_snapshots allocations; do
  printf "  %-20s %s\n" "$t" "$("${PSQL[@]}" -c "select count(*) from $t" 2>/dev/null || echo '?')"
done

echo "== 5/7 .env"
tmp="$(mktemp)"
grep -v '^DATABASE_URL=' "$ENV_IN" > "$tmp" || true
printf 'DATABASE_URL=postgresql://%s:%s@127.0.0.1:5432/%s\n' "$DB_USER" "$PW" "$DB_NAME" >> "$tmp"
install -m 600 "$tmp" "$APP_DIR/.env"; rm -f "$tmp"
unset PW PGPASSWORD
git -C "$APP_DIR" check-ignore -q .env && echo ".env is git-ignored" || { echo "WARNING: .env is not git-ignored" >&2; }
echo "variables: $(cut -d= -f1 "$APP_DIR/.env" | grep -v '^\s*#' | grep -v '^\s*$' | paste -sd' ' -)"

echo "== 6/7 migrations"
(
  cd "$APP_DIR"
  # flask reads FLASK_APP and the rest from ./.env itself (python-dotenv)
  grep -q '^FLASK_APP=' .env || export FLASK_APP=flask_app
  cur="$(.venv/bin/flask db current 2>/dev/null | grep -oE '^[0-9a-f]+' | head -1 || true)"
  head="$(.venv/bin/flask db heads 2>/dev/null | grep -oE '^[0-9a-f]+' | head -1 || true)"
  echo "  current: ${cur:-none}  head: ${head:-none}"
  if [ -n "$cur" ] && [ -n "$head" ] && [ "$cur" != "$head" ]; then
    echo "  upgrading"; .venv/bin/flask db upgrade
  fi
)

echo "== 7/7 systemd"
for u in "$APP_DIR"/deploy/systemd/*; do sudo install -m 644 "$u" /etc/systemd/system/; done
sudo systemctl daemon-reload
sudo systemctl enable -q wealthtrack.service
sudo systemctl restart wealthtrack.service
sleep 4
code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/login" || true)"
echo "  GET /login -> $code"
echo "  timers (left disabled until cutover):"
for t in wealthtrack-dca-reminders.timer wealthtrack-snapshot.timer; do
  echo "    $t: $(systemctl is-enabled "$t" 2>/dev/null || true)/$(systemctl is-active "$t" 2>/dev/null || true)"
done
echo "done"
