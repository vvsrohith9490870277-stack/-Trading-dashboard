# Render keepalive: keeping signal-atlas-paper awake on the free tier

## Why this is needed

The Render free tier sleeps a web service after about 15 minutes
without *inbound* HTTP traffic. `signal-atlas-paper` serves `/health`
over HTTP, so it is a web service and it sleeps. When it sleeps, the
supervisor (and with it the in-process scheduler, the worker loop and
the support monitor) stops. It wakes on the next HTTP request, but
any job whose slot passed while it slept is missed — the scheduler's
catch-up only covers a missed scan (before 15:00) and a missed EOD
(after 16:10), so a long sleep can still lose the pre-flight, the
worker hours and the history sync.

Loopback (127.0.0.1 / localhost) requests do **not** count as inbound
traffic. An in-process quote worker also does not keep the service
awake.

Two layers keep the service up on the free plan. Neither requires a
paid Render plan.

1. **External pinger (cron-job.org)** — the first wake of the morning,
   and a safety net if the process dies. Something *outside* Render
   must hit `/health` or the service stays asleep.
2. **In-app self-ping** — once the process is already awake, the
   supervisor GETs its own *public* `/health` URL about every 8
   minutes during weekday 08:00–18:00 IST, so Render's proxy sees
   inbound traffic and does not sleep the instance mid-session.

The self-ping cannot wake a sleeping service. The external pinger
(or a manual visit to `/health`) is still required for the first
wake.

## The in-app self-ping

The supervisor starts a single daemon thread (`render_keepalive.py`)
after the HTTP server is listening. It:

- GETs `RENDER_EXTERNAL_URL` + `/health` (Render sets this env var on
  web services, e.g. `https://signal-atlas-paper.onrender.com`). If
  the var is absent (local runs, tests) the thread is not started.
- Runs only Monday–Friday, 08:00–18:00 IST, and skips NSE holidays
  from `config.json`. Interval is 8 minutes plus a small jitter,
  timeout 10 seconds. Failures are logged (type name only) and
  swallowed; the next attempt waits the same 8-minute interval, never
  a tight retry. A stop flag is checked every second so SIGTERM can
  exit within the existing 25-second budget.
- Does no Turso read, no Fyers call and no job run. `/health` itself
  is served from an in-memory snapshot.
- Can be turned off with `RENDER_SELF_KEEPALIVE=0` without a deploy
  of other code. Default is on when the public URL is present.

`/health` reports a small `self_keepalive` object: `enabled`,
`last_ok_at` (IST ISO time of the last successful public ping, or
null) and `last_error` (exception type name, or null). A 503 from
`/health` (for example `lease_lost`) still counts as inbound traffic,
so it is recorded as success for this purpose.

Confirm on the service that `RENDER_EXTERNAL_URL` is set to the
public `onrender.com` URL, not localhost.

## The external pinger to set up (free, cron-job.org)

This is still required for the first wake of the day. The in-app
thread is not running while the service is asleep.

1. Open https://cron-job.org and create a free account (email only,
   no card).
2. Create a cron job:
   - **Title:** `signal-atlas-paper keepalive`
   - **URL:** `https://signal-atlas-paper.onrender.com/health`
   - **Schedule:** every 10 minutes, weekdays (Monday–Friday),
     08:00–18:00, timezone **Asia/Kolkata**.
     As a cron expression that is `*/10 8-18 * * 1-5` in the
     Asia/Kolkata timezone (08:00, 08:10, …, 17:50, 18:00).
   - Leave the defaults for everything else (GET, no auth, no body).
3. Save and enable it. cron-job.org shows the last run and the HTTP
   status; `/health` answers 200 while the service is up and 503
   while the lease is lost, so a 200 *or* a 503 in the log means the
   pinger reached the service (a timeout usually means it was waking
   from sleep).
4. Check it once on the first trading day: open the cron-job.org
   execution log and confirm a hit every 10 minutes between 08:00
   and 18:00 IST. If a run shows an error, the service may have
   slept — the next ping wakes it, the in-app self-ping then keeps
   it up, and the scheduler catches up the scan (before 15:00) and
   the EOD (after 16:10) on its own.

The pinger only needs to run on weekdays, 08:00–18:00 IST. Outside
those hours the service may sleep; the scheduler starts the day
fresh at 08:15 pre-flight when the first ping wakes it. Jobs after
18:00 (audit export, retention) may still need that same first-wake
path if the instance has already gone to sleep; the 18:00 cron hit
is the last one in this window.

## /health is cheap

A ping costs the service nothing measurable: `/health` is served
from an in-memory snapshot (the supervisor refreshes the store
fields at most once every 300 s in the background). A ping does no
Turso read, no Fyers call and no job run. The external pinger's 61
hits a day (08:00–18:00 every 10 minutes) plus the in-app pings
(about every 8 minutes in the same window) add no Turso reads and
no Fyers requests.

## Free-tier instance hours

Render's free plan includes 750 instance-hours per month. This
project stays on the free plan and runs **one** web service.

- Weekday-only 08:00–18:00 IST is 10 hours × about 22 weekdays ≈
  220 hours a month, well inside 750.
- Even 24/7 for one service is 24 × ~31 ≈ 744 hours, which still
  fits the monthly allotment (with almost no margin). We do not
  need 24/7: the design sleeps nights and weekends on purpose.

A second always-on free-tier service would not fit next to a 24/7
first one. Keeping this service on the 08:00–18:00 weekday window
leaves plenty of headroom.

## Would the paid Starter plan remove the need for the pingers?

Yes. On Render, paid instances (Starter and above) do not sleep:
they stay running around the clock, so the scheduler would never
need an external ping or a self-ping to stay awake. The free tier
is the only one that sleeps after ~15 minutes without traffic.

This project stays on the free plan, so the two layers above are
how the service stays awake during the trading day. If the plan
ever changes to Starter, the cron-job.org job can be deleted and
`RENDER_SELF_KEEPALIVE=0` can be set — nothing in the trading path
depends on either pinger.
