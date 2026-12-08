#!/usr/bin/env bash
# Nightly Postgres backups from homelab-arm to the NAS (nasferatu) over Tailscale.
#
# For each database: pg_dump -Fc into ~/db-backups/<db>/<db>-YYYYMMDD.dump,
# prune to 14 daily + 8 weekly (Sunday) dumps, then mirror the folder to
#   NAS:/volume1/Backups/db-backups/<db>/        (rsync --delete)
# The app .env files go to NAS:/volume1/Backups/db-backups/secrets/ (700/600).
#
# The NAS account is rsync-only (no shell), so pruning happens locally and
# rsync --delete carries it over. Logs to ~/db-backups/backup.log.
# Exits non-zero on any failure.
#
# Usage: db-backup.sh [--verify]   --verify: pull today's dumps back from the NAS
#                                  and check them with pg_restore --list
set -uo pipefail
umask 077

DBS=(wealthtrack lifehub)
ENV_FILES=("$HOME/wealthtrack/.env:wealthtrack.env" "$HOME/lifehub/.env:lifehub.env")
ROOT="$HOME/db-backups"
LOG="$ROOT/backup.log"
KEEP_DAILY=14
KEEP_WEEKLY=8

NAS=100.76.1.7                         # nasferatu on the tailnet
NAS_USER=calibre-backup                # rsync-only account on the NAS
DEST=/volume1/Backups/db-backups
KEY=$HOME/.ssh/nasferatu_backup
KNOWN=$HOME/.ssh/known_hosts_nasferatu_db

SSH="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 \
 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o UserKnownHostsFile=$KNOWN \
 -o StrictHostKeyChecking=yes"
RSYNC=(rsync -rt --timeout=120 -e "$SSH")

mkdir -p "$ROOT"
log() { echo "$(date -u '+%F %T')Z [db-backup] $*" | tee -a "$LOG"; }
fail() { log "ERROR: $*"; exit 1; }

exec 9>"$ROOT/.lock"
flock -n 9 || fail "previous run still going"

TODAY=$(date -u +%Y%m%d)
cd /tmp

# 1. Dump and prune locally.
for db in "${DBS[@]}"; do
  dir="$ROOT/$db"; mkdir -p "$dir"
  out="$dir/$db-$TODAY.dump"
  sudo -n -u postgres pg_dump -Fc "$db" > "$out.tmp" || { rm -f "$out.tmp"; fail "pg_dump $db failed"; }
  pg_restore --list "$out.tmp" > /dev/null || { rm -f "$out.tmp"; fail "dump of $db is not readable"; }
  mv "$out.tmp" "$out"
  log "dumped $db: $(du -h "$out" | cut -f1)"

  # Keep the newest $KEEP_DAILY dumps, plus Sunday dumps from the last $KEEP_WEEKLY weeks.
  mapfile -t files < <(ls -1 "$dir"/"$db"-????????.dump 2>/dev/null | sort -r)
  i=0
  for f in "${files[@]}"; do
    i=$((i + 1))
    d=$(basename "$f" .dump); d=${d##*-}
    [ "$i" -le "$KEEP_DAILY" ] && continue
    age=$(( ( $(date -u +%s) - $(date -u -d "$d" +%s) ) / 86400 ))
    if [ "$(date -u -d "$d" +%u)" = 7 ] && [ "$age" -le $((KEEP_WEEKLY * 7)) ]; then continue; fi
    rm -f "$f" && log "pruned $(basename "$f")"
  done
done

# 2. Secrets for a rebuild.
mkdir -p "$ROOT/secrets"; chmod 700 "$ROOT/secrets"
for pair in "${ENV_FILES[@]}"; do
  src=${pair%%:*}; name=${pair##*:}
  [ -f "$src" ] && install -m 600 "$src" "$ROOT/secrets/$name"
done

# 3. Mirror to the NAS.
timeout 10 bash -c "</dev/tcp/$NAS/22" 2>/dev/null || fail "NAS $NAS not reachable on port 22"
for db in "${DBS[@]}"; do
  "${RSYNC[@]}" --delete --chmod=D700,F600 "$ROOT/$db/" "$NAS_USER@$NAS:$DEST/$db/" >> "$LOG" 2>&1 \
    || fail "rsync of $db to the NAS failed"
done
"${RSYNC[@]}" --delete --chmod=D700,F600 "$ROOT/secrets/" "$NAS_USER@$NAS:$DEST/secrets/" >> "$LOG" 2>&1 \
  || fail "rsync of secrets to the NAS failed"
log "ok: ${DBS[*]} mirrored to $NAS:$DEST"

# 4. Optional: pull today's dumps back and check them.
if [ "${1:-}" = "--verify" ]; then
  chk=$(mktemp -d)
  for db in "${DBS[@]}"; do
    "${RSYNC[@]}" "$NAS_USER@$NAS:$DEST/$db/$db-$TODAY.dump" "$chk/" >> "$LOG" 2>&1 || fail "could not fetch $db from the NAS"
    cmp -s "$chk/$db-$TODAY.dump" "$ROOT/$db/$db-$TODAY.dump" || fail "NAS copy of $db differs"
    n=$(pg_restore --list "$chk/$db-$TODAY.dump" | grep -c "TABLE DATA")
    log "verify: NAS copy of $db matches, $n tables"
  done
  rm -rf "$chk"
fi
