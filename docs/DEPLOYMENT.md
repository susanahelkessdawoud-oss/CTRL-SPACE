# Deployment

Nothing has been deployed. This guide describes a single-server deployment; every step must be verified on the target machine.

1. Server with Python 3.10+. `git clone` or unzip the project.
2. `python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt waitress`
3. `cp .env.example .env`, then set `CTRLSPACE_ENV=production`, `CTRLSPACE_COOKIE_SECURE=true`, and the AI settings if used.
4. `python run.py create-admin admin@yourdomain "Admin"`
5. Run **one** process: `waitress-serve --listen=127.0.0.1:8000 wsgi:app` (or `gunicorn -w 1 --threads 8 wsgi:app` on Linux). With a proxy in front, read "Behind a reverse proxy" below first.
6. Put Nginx or Caddy in front with HTTPS, proxying to 127.0.0.1:8000.
7. Check `https://yourdomain/api/health` returns `"status":"ok"`, then run through `docs/DEMO_SCRIPT.md`.

## Backups

The whole state is `data/ctrlspace.db` plus `data/originals/`. Back up with `sqlite3 data/ctrlspace.db ".backup backup-$(date +%F).db"` (safe while running) and copy `data/originals/`. Restore: stop the app, replace the files, start. `data/seed/corpus.json` can always rebuild the verified seed corpus (`python run.py reset-db`), but that deletes users, collections and imports.

## Schema changes

`db.py` has `schema_version` (currently 1). Tables are created with `IF NOT EXISTS`. Any future change must add an explicit migration step and be tried on a copy of the production database first.

## Temporary demo accounts

Off by default on a deployment (`wsgi.py` needs the explicit setting, whatever `CTRLSPACE_ENV` says).

**Switch on before judging**

1. In `.env` add the line `CTRLSPACE_SEED_DEMO=true` (exactly `true`, lower case).
2. Restart the app process.
3. Open `/app` in a private window, choose the demo, and check that you land in a new account.

**Switch off after the demonstration**

1. Remove that line. Also check it is not set in the shell or service file that starts the app.
2. Restart the app process. A running process does not notice changes to `.env`.
3. Check: `curl -i -X POST -H "Content-Type: application/json" -d "{}" https://yourdomain/api/auth/demo` must answer `404`.

Demo sessions stop working at the restart. Each demo account and its data is deleted 24 hours after it
was created (checked every 10 minutes while the app runs). Registered accounts keep working.

## Behind a reverse proxy

Without this setting every visitor reaches the app from the proxy's address, so they all share one set
of rate limits. When the proxy runs on the same server, add to `.env` and restart:

    CTRLSPACE_TRUSTED_PROXIES=127.0.0.1

Accepted: addresses, or ranges no wider than /24 (IPv6 /120). Anything else stops the app at startup.
The proxy must write `X-Forwarded-For` itself, and you must list only proxies you run. Keep the app
listening on 127.0.0.1.

**Waitress** (the command in step 5) removes `X-Forwarded-For` by default, so the setting above has no
effect unless you turn that off:

    waitress-serve --listen=127.0.0.1:8000 --no-clear-untrusted-proxy-headers wsgi:app

**Nginx** passes on whatever the visitor sent unless you set the header. In the `location` block that
has `proxy_pass` (a `proxy_set_header` there replaces all those inherited from outer blocks):

    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

**Caddy** by default ignores a visitor's `X-Forwarded-For` and writes its own: `reverse_proxy 127.0.0.1:8000`.
If another service (a CDN) sits in front of Caddy or Nginx, that needs its own configuration.

Tested: Waitress 3.0.2 with the command above, behind Apache 2.4.58, on Windows over plain HTTP.
**Not tested:** Nginx, Caddy, Gunicorn and HTTPS; their notes here come from their documentation.

**Check after every change**

- The app log must show `Trusting X-Forwarded-For from: ...` and none of the other proxy warnings.
- From two different networks (for example Wi-Fi and mobile data) start the demo; then make one of them
  hit the limit (21 starts from fresh private windows) and confirm the other still works.

Visitors who share one public address (one Wi-Fi network) still share the limits.
