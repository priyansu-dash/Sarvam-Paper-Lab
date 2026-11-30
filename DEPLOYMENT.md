# Deployment

The app ships as one Docker image (API + static frontend). The recommended free setup is
**Render** (runs the `Dockerfile`, provides HTTPS) + **Neon** (serverless Postgres).
Everything the app stores (users, papers, chats, usage, payments) lives in the database,
so restarts and redeploys lose nothing.

```
Browser ──HTTPS──► Render proxy ──HTTP──► container (uvicorn :8000) ──TLS──► Neon Postgres
                   (adds X-Forwarded-For /                         └──HTTPS──► Sarvam AI
                    X-Forwarded-Proto)
```

---

## 1. Create the database (Neon)

1. Sign up at [neon.tech](https://neon.tech) and create a project. Pick a region close to
   where the app will run (e.g. Singapore).
2. On the project dashboard click **Connect** and copy two connection strings:

   | Neon string | Use as | Why |
   |---|---|---|
   | **Pooled** (host contains `-pooler`) | `DATABASE_URL` | All app queries; goes through PgBouncer so many short connections are cheap. |
   | **Direct** (pooling turned off) | `DATABASE_URL_DIRECT` | Migrations only; DDL should not go through PgBouncer. |

   `postgres://` / `postgresql://` URLs are accepted as-is (mapped to the psycopg 3 driver in `backend/db.py`).

## 2. Deploy the app (Render)

### Option A: Blueprint (uses `render.yaml`)
1. Sign up at [render.com](https://render.com) with GitHub.
2. **New → Blueprint**, pick this repository.
3. Render reads `render.yaml`, generates `JWT_SECRET` and `WEBHOOK_SECRET`, and asks for
   the three secret values: `SARVAM_API_KEY`, `DATABASE_URL`, `DATABASE_URL_DIRECT`.
4. Apply. The first build takes a few minutes.

### Option B: Manual
1. **New → Web Service**, pick this repository. Render detects the `Dockerfile`.
2. Instance type **Free**, same region as Neon.
3. **Health Check Path**: `/api/health`.
4. Add the environment variables from the table below, then **Create Web Service**.

### Environment variables

| Variable | Required | Value |
|---|---|---|
| `SARVAM_API_KEY` | yes | Your Sarvam API key. |
| `JWT_SECRET` | yes | Long random string. The app refuses to start without a strong one. Generate: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `DATABASE_URL` | yes | Neon pooled string. If unset the app falls back to SQLite on the container's disk, which is **wiped on every redeploy**. |
| `DATABASE_URL_DIRECT` | recommended | Neon direct string, used for migrations. |
| `WEBHOOK_SECRET` | recommended | Random string used to sign payment webhooks. If unset, a random one is generated on each start (fine for the mock flow only). |
| `MOCK_PAYMENTS` | no | `true` (default) keeps the demo checkout. Set `false` once a real provider is wired in. |
| `COOKIE_SECURE` | no | Leave unset (defaults to `true`, correct over HTTPS). Only `false` for plain-http local runs. |
| `LOG_FORMAT` / `LOG_LEVEL` | no | Image default is `json` / `INFO`. |
| `ENABLE_DOCS` | no | Leave unset in production (keeps `/docs` and `/openapi.json` off). |
| `FORWARDED_ALLOW_IPS` | no | Set to `*` in the image; see [Running behind a proxy](#running-behind-a-proxy). |

Database migrations run automatically when the app starts. Once the deploy is live the app
is at `https://<service-name>.onrender.com`.

## 3. Create the admin account

Admins can't be created through the API, only with `backend/create_admin.py`. The free
Render plan has no shell, so run it from your machine against Neon:

```bash
cd backend
DATABASE_URL='<neon direct string>' DATABASE_URL_DIRECT='<neon direct string>' \
  ../.venv/bin/python create_admin.py --username admin
```

It prompts for the password (or reads `ADMIN_PASSWORD`). Running it for an existing
username promotes that user to admin.

## 4. Verify the deployment

```bash
APP=https://<service-name>.onrender.com
curl -s $APP/api/health                     # {"ok":true}
curl -sI $APP/ | grep -iE "strict-transport|content-security|x-frame"
```

Then in the browser:
- [ ] Sign up as a normal user. Upload a PDF; OCR, summary and Q&A work; read-aloud shows as locked.
- [ ] **Upgrade** → mock checkout → Pay. Read-aloud and voice questions unlock.
- [ ] Log in as the admin; **Admin** link appears; `/admin.html` lists users and the payment.
- [ ] Five wrong passwords give "Too many attempts", and only for you (see below).

For the full security checklist see [SECURITY_TESTING.md](SECURITY_TESTING.md).

---

## Running behind a proxy

On Render (and Fly, Railway, Heroku…) the container never talks to the browser directly:
a platform proxy terminates HTTPS and forwards plain HTTP, adding
`X-Forwarded-For` (the real client IP) and `X-Forwarded-Proto: https`.

uvicorn only honours those headers from addresses listed in `FORWARDED_ALLOW_IPS`
(default `127.0.0.1`). Without trusting the proxy:

| Problem | Effect |
|---|---|
| Every request appears to come from the proxy's IP | All visitors share one login rate limit (5/min): one person mistyping a password locks everyone out. |
| Every request appears to be plain `http` | The app never sends `Strict-Transport-Security` (HSTS). |

The image therefore sets `FORWARDED_ALLOW_IPS="*"` and starts uvicorn with `--proxy-headers`.
Trusting all addresses is safe **only because the container is reachable solely through
the platform's proxy**, so a client can't send forged `X-Forwarded-*` headers that reach
the app unchanged. If you ever expose the container port directly to the internet, set
`FORWARDED_ALLOW_IPS` to the proxy's address instead.

Local `docker compose` binds the port to `127.0.0.1` only, so the same setting is harmless there.

---

## Free-tier behaviour

| Behaviour | What to do |
|---|---|
| Render free instances **sleep after 15 min** without traffic; the next request takes ~30–60 s. | For demos, ping `/api/health` every 10 min with a free uptime monitor (e.g. UptimeRobot). |
| A sleep or restart **during OCR** stops that job. | Handled: on startup interrupted papers are marked failed with a clear message, and the user re-uploads. |
| Rate limits, the OCR queue and TTS stream tokens are **in memory**. | Run a **single instance** (the free-tier default). Scaling out needs Redis for these. |
| Neon free compute **suspends when idle**. | The first query after idle takes a moment; the app's pool uses `pool_pre_ping` and recycles connections. |
| Every push to `main` redeploys. | In Render → Settings, set **Auto-Deploy** to *After CI Checks Pass* so a red CI run never ships. |

## Updating and rolling back

- **Deploy:** push to `main` (CI must pass if you set auto-deploy as above).
- **Roll back:** Render → *Events* → pick an earlier deploy → **Rollback**. Migrations only
  move forward automatically; a migration that must be undone needs
  `alembic downgrade -1` run against `DATABASE_URL_DIRECT` from your machine.
- **Rotate a secret:** change it in Render → *Environment* (this redeploys). Rotating
  `JWT_SECRET` signs everyone out.

## Running the image anywhere else

```bash
docker build -t paper-lab .
docker run -p 8000:8000 \
  -e SARVAM_API_KEY=... -e JWT_SECRET=... \
  -e DATABASE_URL=... -e DATABASE_URL_DIRECT=... \
  paper-lab
```
Put it behind an HTTPS reverse proxy (Caddy, nginx, a platform load balancer); without
HTTPS the `Secure` session cookie is not sent and login won't stick.
