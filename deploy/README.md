# Deploying WealthTrack on the Oracle VM (homelab-arm)

WealthTrack runs on the Ubuntu ARM VM next to LifeHub:

| Piece | Where |
|---|---|
| Code | `/home/ubuntu/wealthtrack` (git clone of this repo) |
| Python | `/home/ubuntu/wealthtrack/.venv` |
| Secrets | `/home/ubuntu/wealthtrack/.env` (chmod 600, git-ignored, never committed) |
| Database | local Postgres 16, database `wealthtrack`, role `stock_calc_app` |
| Web | `wealthtrack.service`: gunicorn, 2 workers, `127.0.0.1:8001` |
| Daily jobs | `wealthtrack-dca-reminders.timer` (14:30 UTC), `wealthtrack-snapshot.timer` (21:30 UTC) |

`deploy/wsgi_prod.py` loads `.env` with `override=True` and then imports the app,
the same way the PythonAnywhere WSGI file did.

## Rebuild from scratch

You need two files from a backup: a `pg_dump -Fc` dump and the old `.env`.

```bash
git clone https://github.com/chrisgig23/stock-calc.git /tmp/stock-calc
/tmp/stock-calc/deploy/setup.sh --dump ~/wealthtrack-backup/wealthtrack-YYYYMMDD.dump \
                                --env  ~/wealthtrack-backup/wealthtrack.env \
                                --branch <branch>
```

You can run the script again safely. It does the following:

- installs packages
- clones or updates the code
- builds the venv
- creates the Postgres role and database, restoring the dump only into an empty database
- writes `.env` with a new local `DATABASE_URL`
- runs `flask db upgrade` only if the database is behind the code
- installs the systemd units and starts the web service

It prints no secrets.

## Daily jobs

The timers are installed **disabled** so the jobs never run on two hosts at once,
which would send duplicate DCA reminder emails. Enable them at cutover, after
the PythonAnywhere scheduled tasks are turned off:

```bash
sudo systemctl enable --now wealthtrack-dca-reminders.timer wealthtrack-snapshot.timer
systemctl list-timers 'wealthtrack*'
```

## Day to day

```bash
# deploy new code
cd ~/wealthtrack && git pull && .venv/bin/pip install -r requirements.txt
.venv/bin/flask db upgrade        # if there are new migrations
sudo systemctl restart wealthtrack

# logs
journalctl -u wealthtrack -f
journalctl -u wealthtrack-dca-reminders -u wealthtrack-snapshot --since today

# backup
pg_dump -h 127.0.0.1 -U stock_calc_app -Fc wealthtrack -f ~/wealthtrack-backup/wealthtrack-$(date +%Y%m%d).dump
```

Public traffic is meant to reach `127.0.0.1:8001` through a Cloudflare tunnel.
The port is never exposed directly.
