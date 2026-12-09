# WealthTrack: PythonAnywhere to Oracle VM migration status

Keep this file current. Add each task here **before** starting it, then mark it done.
`[x]` done · `[~]` in progress · `[ ]` not started

Last updated: 2026-12-08 19:30 UTC

## Where things are
- Mac (MacBook Pro): `~/Projects/stock-calc`, branch `claude/project-thread-xu9stn` on top of `dev`, pushed to GitHub (not merged)
- VM: `ssh ubuntu@homelab-arm` (Tailscale). App in `~/wealthtrack`, service `wealthtrack` on `127.0.0.1:8001`
- Backups: `~/wealthtrack-backup/` on both the Mac and the VM (`wealthtrack-20261208.dump`, `wealthtrack.env`)
- PythonAnywhere SSH from the Mac: `ssh -i ~/.ssh/pythonanywhere chrisgig23@ssh.pythonanywhere.com`
- Live site: still PythonAnywhere. The live code is its local `production` branch, which was never pushed to GitHub.

## Step 1: inventory and backup (done)
- [x] Inventory the VM: aarch64, Ubuntu 24.04, 11 GiB RAM, 36G free, Python 3.12, Postgres 16. LifeHub uses :8000.
- [x] Set up SSH from the Mac to PythonAnywhere with the new key `~/.ssh/pythonanywhere`
- [x] pg_dump on PythonAnywhere (server PG 12.2): 79 KB. Rows: users 3, accounts 7, holdings 34, transactions 169, portfolio_snapshots 2250, allocations 30
- [x] Copy the dump and .env to the Mac and the VM (folders 700, files 600)

## Step 2: run on the VM (done)
- [x] Postgres role `stock_calc_app` and database `wealthtrack`; restore the dump; row counts match
- [x] Commit the code that was live on PythonAnywhere but missing from GitHub (Schwab route/template and Alembic files)
- [x] Clone to `~/wealthtrack` and build the venv
- [x] `.env`: the PythonAnywhere one with only DATABASE_URL changed (600, git-ignored)
- [x] Migrations: already at head `e5f6a7b8c9d0`, so no upgrade
- [x] systemd `wealthtrack` (gunicorn, 2 workers, 127.0.0.1:8001): /login 302 to /home (same as live), /home 200
- [x] Timers `wealthtrack-dca-reminders` and `wealthtrack-snapshot` installed and **disabled**
- [x] `deploy/` folder: README.md, setup.sh, wsgi_prod.py, systemd/
- [x] **Push the branch**: pushed from the VM 2026-12-08 (commits use the GitHub noreply email; the Mac repo now has `user.email` set to it)
- Note: the first setup run restarted LifeHub, morning-paper-web, Postgres and tailscaled about 19:28 UTC (needrestart after a libc update). All came back. setup.sh is fixed so this can't happen again.

## Step 3: public access (tunnel running; DNS not switched)
- [x] DNS: wealthtrackapp.com already uses Cloudflare nameservers (registrar stays Squarespace; nothing to move)
- [x] Install cloudflared on the VM (2026.12.0, from Cloudflare apt repo; no tunnel yet)
- [x] Log cloudflared in to Cloudflare (Chris authorized wealthtrackapp.com; cert at ~/.cloudflared/cert.pem on the VM)
- [x] `cloudflared tunnel create wealthtrack`: id c1961c01-5b5a-46a0-b088-222816a9f313 (credentials stay in ~/.cloudflared / /etc/cloudflared, never in git)
- [x] /etc/cloudflared/config.yml: www.wealthtrackapp.com -> http://127.0.0.1:8001, catch-all http_status:404
- [x] **Do NOT** run `cloudflared tunnel route dns` or touch DNS records (www CNAME still points at PythonAnywhere; switch it in the Cloudflare dashboard at cutover)
- [x] Install cloudflared as a systemd service, enable, start; `cloudflared tunnel info wealthtrack` shows connections; journal clean
- [x] Add cloudflared notes/template to deploy/ (no credentials) and push from the VM
- [x] Trial: add test.wealthtrackapp.com to tunnel ingress, validate, restart cloudflared (CNAME test -> tunnel added by the coordinator in the Cloudflare dashboard)
- [x] Trial: curl https://test.wealthtrackapp.com/home from the Mac: 200, served by the VM, redirects relative (stay https), __Host-session cookie Secure
- [x] Add ProxyFix (x_for=1, x_proto=1, x_host=1) to deploy/wsgi_prod.py: needed because password-reset and invite emails build links with url_for(_external=True), which would be http:// behind the tunnel. Restarted and retested: _external URLs now https://test.wealthtrackapp.com/..., real client IP reaches the rate limiter. Pushed.
- [x] HTTPS behind the tunnel checked on test.wealthtrackapp.com (secure cookie, https redirects, ProxyFix added)
- [x] FIXED bug on test site: market values showed $0.00. Cause: Yahoo returns 429 to yfinance 0.2.41 (from the stale requirements.txt). PythonAnywhere actually runs yfinance 0.2.66 + curl_cffi 0.13.0, and also has resend 2.26.0 (emails!), websockets 15.0.1, protobuf 6.32.1 that requirements.txt lacks
  - [x] Installed PA's versions on the VM, requirements.txt now matches PA, restarted; all 20 held tickers price through the app's price cache, no more 429s
  - [x] Chris confirmed the dashboard looks right and said go (2026-12-08 21:11 UTC)
- [ ] Optional: Chris logs in on https://test.wealthtrackapp.com and clicks around (it uses the VM's copy of the data from the 2026-12-08 dump; changes there are NOT on the live site)

## Step 4: cutover (LIVE on the VM since 2026-12-08 ~21:13 UTC)
- [x] SCHWAB_CALLBACK_URL already uses https://www.wealthtrackapp.com, so no change; root domain 301s to www at Cloudflare
- [x] Fresh pg_dump on PythonAnywhere (wealthtrack-20261208-cutover.dump, ~21:13 UTC) copied to Mac + VM
- [x] Restored on the VM; counts match (3/7/34/169/2250/30), alembic head, app back up
- [x] Snapshot timer enabled on the VM (first run 21:30 UTC today)
- [x] (coordinator, 21:13 UTC) switch the www CNAME in Cloudflare to c1961c01-5b5a-46a0-b088-222816a9f313.cfargotunnel.com (proxied)
- [x] (coordinator, 21:13 UTC) disable PythonAnywhere scheduled tasks (DCA reminders + snapshot)
- [x] Enabled wealthtrack-dca-reminders.timer (next run 2026-12-09 14:30 UTC); snapshot timer next run 2026-12-08 21:30 UTC
- [x] Verified 21:14 UTC: www.wealthtrackapp.com/home 200 from the VM (hit in the wealthtrack journal), /login redirects to https www, root 301s to www
- [ ] Coordinator/Chris: disable the PythonAnywhere web app (keep a few days as fallback), then cancel the plan
- [ ] Tomorrow: check the 21:30 snapshot run and the 14:30 DCA run in `journalctl -u wealthtrack-snapshot -u wealthtrack-dca-reminders`
- [ ] Optional: add ENCRYPTION_KEY (not set on live today; Schwab tokens are stored unencrypted)
- [ ] Update SCHWAB_CALLBACK_URL and the callback registered in the Schwab developer portal, if the host changes
- [ ] Turn off the PythonAnywhere scheduled tasks (DCA reminders, daily snapshot)
- [ ] Take a fresh dump on PythonAnywhere, then restore it on the VM (drop and recreate the `wealthtrack` db first)
- [ ] Enable the timers: `sudo systemctl enable --now wealthtrack-dca-reminders.timer wealthtrack-snapshot.timer`
- [ ] In the Cloudflare dashboard, point the www CNAME at c1961c01-5b5a-46a0-b088-222816a9f313.cfargotunnel.com (proxied); check the root domain redirect; then test login, dashboard, Schwab, email; check login, dashboard, Schwab, email
- [ ] Disable the PythonAnywhere web app (keep it a few days as a fallback), then cancel the plan

## Step 5: protect against losing the VM (DB backups + Calibre backup to the NAS running)
- [x] Looked at ~/calibre/backup-to-nas.sh: rsync over SSH (Tailscale) to calibre-backup@100.76.1.7:/volume1/Backups/calibre with key ~/.ssh/nasferatu_backup
- [x] Coordinator installed the VM key for calibre-backup on the NAS (rsync-only account, no shell). rsync to /volume1/Backups works (tested 21:23 UTC): check SSH service, calibre-backup user + home service + Backups write access, install the VM key
- [x] (was BLOCKED) NAS key: fixed (Permission denied, publickey). The Calibre NAS backup has never succeeded either (log: unreachable 12-06/12-07; 12-08 host key unknown + rsync failed). Needs Chris on the NAS: enable SSH/rsync for a backup user and add the VM's public key (~/.ssh/nasferatu_backup.pub on homelab-arm) to its authorized_keys
- Note: I saved the NAS host key (ED25519 SHA256:DtYpU+aEIfuFBtRFTTK/5YA3Q1J3bq0DOUGboX9vlQE) in ~/.ssh/known_hosts_nasferatu_db on the VM; I did not touch the Calibre job's files
- [x] deploy/db-backup.sh: pg_dump -Fc of wealthtrack (and LifeHub, per coordinator) + the .env files to <NAS>/Backups/db-backups/, keep 3 local, 14 daily + 8 weekly on the NAS
- [x] db-backup.timer enabled (03:00 ET nightly, next 2026-12-09 08:00 UTC); ran once 21:24 UTC: both dumps + both .env files on the NAS in /volume1/Backups/db-backups (700/600), NAS copies byte-identical
- [x] Calibre backup fixed: created ~/.ssh/known_hosts_nasferatu (verified NAS host key), ran the job once 21:27 UTC: 35 books, 123M library, NAS metadata.db checksum matches; nightly 03:30 ET job unchanged
- [x] Restored the NAS copy of wealthtrack into a scratch db: counts match (3/7/34/169/2250/30); scratch db dropped
- [x] Code is on GitHub (branch claude/project-thread-xu9stn) so `deploy/setup.sh` can rebuild on any Ubuntu box

## Step 6: morning check, Dec 9 (done, ~15:05 UTC)
- [x] Overnight jobs all succeeded: snapshot 21:30 UTC (6 created, 1 empty skipped); db-backup 08:00 UTC (both dumps + both .env on the NAS); Calibre 03:30 ET (35 books, 123M); DCA reminders 14:30 UTC exit 0, none due today
- [x] www.wealthtrackapp.com/home 200; no app errors (only 404s from a bot probing /error.log); cloudflared 0 errors
- [x] Removed the test.wealthtrackapp.com ingress rule (backup: /etc/cloudflared/config.yml.bak-20261209), validated, restarted cloudflared; www 200; test no longer resolves (CNAME deleted)
- Note: Tailscale SSH asked Chris to re-approve my login this morning (its periodic check)

## Step 7: test email (Dec 9)
- [x] Sent ONE test DCA reminder email to Chris (15:19 UTC) with the app's own send_dca_reminder_email + Resend from the VM; Resend accepted it; no other users, no DB writes

## Step 8: login 500 error (Dec 9, reported 15:35 UTC)
- [x] Cause: unattended-upgrades updated Postgres 16.15 -> 16.16 at 06:38 UTC and restarted it; gunicorn kept dead pooled DB connections ("SSL connection has been closed unexpectedly"). Fix: SQLALCHEMY_ENGINE_OPTIONS pool_pre_ping + pool_recycle in flask_app/__init__.py, restarted 15:36 UTC; login POST path returns 302 (no 500), no OperationalError since
- [x] LifeHub: restarted 15:37 UTC with pool_pre_ping + pool_recycle loaded (verified), 0 DB errors since; working tree in ~/lifehub left unchanged (edit reverted after restart)
- [ ] LifeHub PR https://github.com/chrisgig23/lifehub/pull/12 (Chris to review/merge; until then a LifeHub restart drops the fix)
