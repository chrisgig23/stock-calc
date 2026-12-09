# gunicorn settings for the Oracle VM (see deploy/systemd/wealthtrack.service).
# Access log records the URL path only (%(U)s), never the query string, so
# OAuth codes/state in /oauth/authorize redirects never land in the journal.
bind = '127.0.0.1:8001'
workers = 2
timeout = 120
accesslog = '-'
access_log_format = '%(h)s %(t)s "%(m)s %(U)s %(H)s" %(s)s %(b)s %(L)ss "%(a)s"'
