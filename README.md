# Dues Reminder: monthly salary & bill reminders for 1M users

**Akshit Sharma**: R1 submission for Founding Dev, Doppel

The product reminds a household to pay **staff salaries** (cook, cleaner, driver, dog-walker) and **monthly bills** (rent, electricity) on time. Alongside this write-up I have built a working backend in this repo. It has a REST API, a scheduler and sender worker, email delivery through Resend, a small web UI, and 26 automated tests.


**Live demo:** https://dues-reminder-81w0.onrender.com (UI) · https://dues-reminder-81w0.onrender.com/docs (interactive API). It runs on Render's free tier, so the first load may take ~50s.
> **Demo note:** users sign in with **email only** (no password or OTP) so reminders can be emailed for free. Production would use phone + OTP and WhatsApp/SMS.

## TL;DR: the five questions, answered

| # | They asked | My answer (one line) | Where in code |
|---|---|---|---|
| 1 | **CRUD** | One `obligations` table for salaries *and* bills. Idempotent create (`Idempotency-Key`), optimistic-locked update (`If-Match: version` → 409), soft delete (keeps history), keyset pagination, money as integer paise. | `app/main.py` (obligations CRUD), `app/models.py` |
| 2 | **APIs** | `POST /v1/users`, `POST /v1/auth/login`, `POST/GET/PATCH/DELETE /v1/obligations`, `POST/GET /v1/obligations/{id}/payments` (mark paid → cancels the rest of that month's reminders and schedules next month), `GET /v1/reminders/upcoming` (home screen), `POST /v1/reminders/test`. Every error uses one JSON envelope. | `app/main.py` |
| 3 | **Services** | Postgres (constraints, transactions, `SKIP LOCKED`), Redis (idempotency keys, rate limits), SQS (absorbs the 9 AM spike), FCM / WhatsApp Cloud API / MSG91 / **Resend (email, live in this demo)**, Render (hosting). | §7 below |
| 4 | **Scheduling** | Reminders are **rows with `fire_at`**, not cron jobs. Only the current month is materialised. Dispatchers claim due rows with `FOR UPDATE SKIP LOCKED` plus a 5-min lease, then send. Sending retries with backoff (2/4/8/16 min), and after 5 failures the reminder goes to a dead-letter queue. A paid-check runs just before sending. Mark-paid rolls the schedule to next month. | `app/worker.py`, `app/scheduling.py` |
| 5 | **Validation & errors** | Pydantic validates at the edge (category enum, amount 1 paisa – ₹10L, due day 1–31 clamped to month length, offsets 0–15 and unique, reminder time 6:00–22:59, valid IANA timezone, email format). Errors are 401/404 (not 403, so we don't leak that data exists)/409 conflict/422 with per-field messages; 502 when the provider fails. | `app/main.py` schemas + handlers |

### Built for 1M users (what's already in the code)
- **Postgres-ready:** set `DATABASE_URL` and the same code runs on Postgres with a connection pool (`pool_pre_ping`, so dead connections after a failover are dropped). The dispatcher uses a single `SELECT … FOR UPDATE SKIP LOCKED LIMIT 500` + bulk `UPDATE`, so many dispatchers run in parallel without double-claiming.
- **Indexes match the hot queries:** `(status, fire_at)` for the scheduler, `(user_id, status, due_date)` for the home screen, `UNIQUE(obligation_id, cycle, offset_days)` so a reminder can never be duplicated, `UNIQUE(obligation_id, cycle)` so a month can't be paid twice.
- **No N+1 queries:** the list endpoint fetches every obligation's next reminder in **one** query. The "upcoming" query filters the 30-day window in SQL and caps rows.
- **Bounded storage:** only the current cycle's reminders exist (~15M rows/month). Old months can be partitioned by month and dropped or archived.
- **Spike handling:** batch claims of 500 rows, a lease so a crashed worker's rows come back, retries with backoff, and send-time re-checks so a paid bill is never nagged.
- **Next steps at real scale:** split the dispatcher and sender behind SQS, run senders on autoscaling, add a per-provider token bucket in Redis, shard reminders by `user_id`, and add ±5 min jitter to flatten the 9 AM peak.

---

## 1. Core idea in one paragraph

A salary and a bill are the same shape: *pay X amount to Y on day D every month*. So I model **one entity, `Obligation`**, with a `kind` (salary or bill) and a `category`. Reminders are not cron jobs per user. Each reminder is a **row in a `reminders` table with a `fire_at` timestamp**, and only the **current month's** reminders exist at any time. A small fleet of dispatchers repeatedly asks the database *"give me reminders whose time has come"*, claims them atomically, and hands them to a queue. Sender workers deliver them by push, WhatsApp or SMS. When a month's last reminder goes out, or the user marks it paid, the next month's reminders are created. The schedule rolls forward forever without storing infinite future rows.

---

## 2. Back-of-envelope scale (why the design looks like this)

| Quantity | Estimate |
|---|---|
| Users | 1,000,000 |
| Obligations | ~5 per user → **5M rows** (~1.5 GB) |
| Reminders | 3 per obligation per month → **~15M / month** (~500K/day on average) |
| Peak | Due dates cluster on the 1st to 5th and everyone wants 9 AM, so **~1.5M reminders in one morning hour → ~400–1,000 sends/sec** across channels |
| API traffic | ~20% DAU, a few calls each → a few hundred RPS. Easy. |

**Conclusion:** CRUD is the easy part. The hard parts are (a) the **9 AM spike on the 1st of the month**, (b) **never double-sending or missing** a reminder, and (c) **third-party rate limits** (WhatsApp, SMS). The design is built around these three.

---

## 3. Data model (CRUD)

```
users        (id, email, timezone, remind_hour, channels[])
obligations  (id, user_id, kind, category, payee_name, amount_paise, due_day 1-31,
              remind_offsets [3,1,0], upi_id, active, deleted_at, version)
reminders    (id, obligation_id, user_id, cycle "2026-12", due_date, offset_days,
              fire_at UTC, status, attempts, last_error, locked_until)
              UNIQUE(obligation_id, cycle, offset_days)   ← makes duplicates impossible
              INDEX(status, fire_at)                      ← the scheduler's only hot query
payments     (id, obligation_id, cycle, amount_paise, paid_at)  UNIQUE(obligation_id, cycle)
idempotency_keys (key, user_id, response)
```

Key decisions:
- **Money as integer paise**, never float (avoids ₹7999.9999 bugs).
- **`due_day` 1–31, clamped**: "31st" means 28 Feb, 30 Apr and so on. We never skip a month.
- **Soft delete** (`deleted_at`): payment history survives, undo is possible, and audits work.
- **Optimistic locking** (`version` + `If-Match` header): two family members editing the same salary at once gives a `409`, not a silent overwrite.
- **Only the current cycle is materialised.** 1M users × infinite future months is not stored. The next month is generated when needed.

**C / R / U / D behaviour**
- **Create**: validates the input, enforces a limit of 50 obligations per user, writes the obligation and this month's reminders in **one transaction**. It supports an `Idempotency-Key` header, so a client retry after a network timeout does not create a duplicate.
- **Read**: list with **cursor (keyset) pagination**, filterable by kind. Each item shows `next_reminder_at` and `next_due_date`. A dashboard endpoint lists everything due in the next N days plus the total amount.
- **Update** (PATCH): if `due_day`, `remind_offsets` or `active` changes, the unsent reminders are purged and rescheduled. Reminders already sent this month are never re-sent.
- **Delete**: soft delete + cancel pending reminders.

---

## 4. APIs (and why each exists)

| Method & path | Why |
|---|---|
| `POST /v1/users` | Onboarding. Captures the **timezone** and **preferred reminder hour**, without which "remind at 9 AM" means nothing. |
| `POST /v1/obligations` | Add a cook's salary or the rent. Idempotent. |
| `GET /v1/obligations?kind=&cursor=&limit=` | Home screen list. Keyset pagination stays fast at any depth. |
| `GET /v1/obligations/{id}` | Detail view. |
| `PATCH /v1/obligations/{id}` + `If-Match: <version>` | Raise a salary, change the due date, pause. Partial update with conflict detection. |
| `DELETE /v1/obligations/{id}` | Soft delete. |
| `POST /v1/obligations/{id}/payments` | **"Mark as paid"**: the most important action. It stops the remaining reminders for that month and rolls the schedule forward. Unique per cycle → paying twice gives `409 already_paid`. |
| `GET /v1/obligations/{id}/payments` | History ("did I pay the driver in October?"). |
| `GET /v1/reminders/upcoming?days=30` | Dashboard: what's due and the total cash needed this month. |

Not built but planned: `POST /v1/devices` (FCM/APNs tokens), `POST /v1/reminders/{id}/snooze`, provider **delivery-receipt webhooks**, OTP auth.

> **Demo note:** for this demo I identify users by **email** (and sign in with just the email) so reminders can be sent for free (e.g. Resend's free tier). In production I would use phone + OTP, because WhatsApp/SMS reach far more Indian households than email.

**Auth:** in production, phone OTP → short-lived JWT, verified at the API gateway. The demo uses an `X-User-Id` header. Every query is scoped by `user_id`, and another user's obligation returns `404` (not `403`) so we don't leak that it exists.

---

## 5. Scheduling: the heart of it

### Options considered

| Option | Verdict |
|---|---|
| One cron job per user | ❌ 1M crons. Can't be managed, and state is lost on restart. |
| Cloud per-reminder schedules (e.g. AWS EventBridge Scheduler, one schedule per reminder) | Works, but ~15M schedule objects/month to create, update and delete in sync with our DB. Two sources of truth. |
| **DB-backed "due-time table" + polling dispatchers + queue** | ✅ **Chosen.** One source of truth, easy to reschedule (just update a row), easy to inspect and replay. |
| Temporal/workflow engine | Good, but heavy for v1. Worth it if flows become multi-step (e.g. "if unpaid 2 days after due, escalate"). |

### How it works

```
   ┌────────────┐  writes obligation +   ┌──────────────┐
   │  API (k8s) │ ─ this month's rows ─▶ │  Postgres    │  reminders(status, fire_at) index
   └────────────┘                        └──────┬───────┘
                                                │ every 5s: claim due rows
                                   ┌────────────▼────────────┐
                                   │ Dispatchers (2–N pods)  │  SELECT … WHERE status='pending'
                                   │                         │  AND fire_at<=now() LIMIT 500
                                   └────────────┬────────────┘  FOR UPDATE SKIP LOCKED
                                                │ reminder ids
                                        ┌───────▼───────┐
                                        │  SQS queue    │ (+ dead-letter queue)
                                        └───────┬───────┘
                                   ┌────────────▼────────────┐   autoscale on queue depth
                                   │ Sender workers          │──▶ FCM/APNs (push, free)
                                   │ re-check "paid?" → send │──▶ WhatsApp Cloud API / BSP
                                   └─────────────────────────┘──▶ SMS (MSG91, DLT-registered)
```

1. **Materialise:** when an obligation is created, compute this month's due date (clamped) and, for each offset (3, 1, 0 days before), `fire_at = due − offset at 09:00 in the user's timezone → UTC`. Offsets already in the past are skipped. If the due date is today, fire immediately.
2. **Claim:** dispatchers run `FOR UPDATE SKIP LOCKED`, so **many dispatchers can run in parallel without ever picking the same row**. A claimed row becomes `processing` with a 5-minute **lease** (`locked_until`). If a worker crashes, the lease expires and another worker picks the row up. Nothing is lost.
3. **Send:** the worker **re-checks at send time** whether the cycle is already paid, paused or deleted. The user may have paid 2 seconds ago. Then it renders the message, with a **UPI deep link** (`upi://pay?pa=…&am=…`) so the reminder becomes a one-tap payment.
4. **Roll forward:** after the last reminder of a month is sent, or as soon as the user marks it paid, the next month's rows are created.
5. **Smoothing the 9 AM spike:** add a few minutes of random jitter to `fire_at` (9:00–9:15) and **rate-limit per provider** with a token bucket in Redis, so we stay inside WhatsApp/SMS throughput limits. Push notifications (free and fast) go first.

**Delivery guarantee:** at-least-once from the queue, made **effectively exactly-once** by the status check (`pending → processing → sent` compare-and-set), the `UNIQUE(obligation, cycle, offset)` constraint, and passing the reminder id as an idempotency key to the provider.

**Scaling further:** partition `reminders` by `fire_at` month (old partitions are dropped or archived cheaply) and hash-shard by `user_id` if one Postgres primary isn't enough. Each dispatcher then owns a set of shards.

---

## 6. Validations & error handling

**Input validation (returns `422` with a per-field list):**
- `amount_paise` > 0 and ≤ ₹10 lakh (catches extra-zero typos)
- `due_day` 1–31 · `category` from a fixed enum · `payee_name` 1–80 chars, not blank
- `remind_offsets`: 1–5 unique values, each 0–15 days
- `email` must be a valid address (lower-cased, unique) · `timezone` must be a real IANA zone · `remind_hour` 6–22 (no 3 AM pings)
- `upi_id` must look like a VPA (`name@bank`)
- Business rules: max 50 obligations per user; a month can be marked paid only once

**One error envelope everywhere:**
```json
{"error": {"code": "validation_failed", "message": "Invalid input",
           "fields": [{"field": "due_day", "issue": "Input should be less than or equal to 31"}]}}
```
`400/422` bad input · `401` not logged in · `404` not found or not yours · `409` version conflict, already paid or duplicate email · `429` rate limited · `5xx` our fault (logged with a request id, alerted).

**Failure handling in the pipeline:**
| Failure | Handling |
|---|---|
| Client retries a create | Idempotency key → same response, no duplicate |
| Two edits race | `version` check → `409`, client refetches |
| Provider 5xx / rate limit | Retry with **exponential backoff** (2, 4, 8, 16 min) up to 5 attempts |
| Still failing | Mark `failed` → dead-letter queue → alert + **fall back to another channel** (WhatsApp → SMS) |
| Worker crashes mid-send | Lease expires → another worker reclaims the row |
| User paid after the reminder was queued | Re-check at send time → `cancelled`, nothing sent |
| Edit after some reminders already went out | Already-sent offsets are never recreated for that month |
| Feb 30 / 31 | Clamp to the last day of the month |

---

## 7. Services and why

| Service | Why |
|---|---|
| **PostgreSQL** (AWS RDS/Aurora) | Relational data with real constraints (unique per cycle, foreign keys), transactions (obligation + reminders written together), and `SKIP LOCKED` makes it a solid job table. 5M obligations is small for Postgres. |
| **Redis** | Idempotency keys with a TTL, per-user API rate limiting, per-provider send token buckets, caching the dashboard. |
| **SQS** (+ DLQ) | Decouples "it's time" from "send it". Absorbs the 9 AM burst; workers scale on queue depth. A DLQ captures messages that keep failing. (Kafka if we later need replay and analytics streams.) |
| **FCM / APNs** | Free push, the primary channel. |
| **WhatsApp Business (Meta Cloud API or a BSP like Gupshup)** | The highest-attention channel in India. Uses pre-approved utility templates. |
| **SMS (MSG91)** | Fallback. Needs TRAI DLT template registration. |
| **Kubernetes / ECS** | API, dispatcher and sender as separate deployments that scale independently. |
| **Observability**: Prometheus + Grafana, Sentry, structured logs | Key metrics: reminders due vs sent per minute, **lag (now − fire_at)**, failure rate per provider, DLQ depth. Alert if lag > 5 min. |

---

## 8. What I built (this repo)

- `app/models.py`: the schema above (SQLAlchemy; SQLite for the demo, Postgres in prod)
- `app/scheduling.py`: pure date logic: month clamping, timezone → UTC, cycle creation
- `app/main.py`: FastAPI with all the endpoints above, validation, error envelope, idempotency, optimistic locking, soft delete
- `app/worker.py`: claim (atomic compare-and-set; `SKIP LOCKED` in Postgres), re-check, send, retry with backoff, roll forward. Message includes a UPI pay link.
- `tests/test_flow.py`: **26 tests**: Feb-31 clamping, timezone math, validation cases, idempotent create, version conflict, cross-user isolation, soft delete, mark-paid roll-forward, no double-send, skip-if-paid-after-queued, retry with backoff, email login, reminder-minute timing, test-email endpoint.

```bash
pip install -r requirements.txt
pytest -q                          # 26 passed
uvicorn app.main:app --reload      # http://localhost:8000/docs
python -m app.worker               # scheduler loop
```

## 9. What I'd add next

- **Natural-language add** (fits a consumer AI product): *"Remind me to pay Sunita ₹6,000 on the 7th"* → LLM extracts structured fields → **the same validators** run before saving. AI proposes, the API enforces.
- Electricity bills vary each month → fetch the actual amount via **BBPS (Bharat BillPay)**, and pay inside the app with UPI so "mark paid" happens automatically.
- Escalation: overdue nudges if unpaid after the due date. Leave and advance tracking for staff salaries.

## Email reminders (Resend) & configuration

For the demo, users are identified by **email**, and reminders go out by email through [Resend](https://resend.com) (free tier: 3,000 emails/month).
Secrets live in **environment variables**, never in the repo (`.env` is git-ignored, and `.env.example` lists the variables):

| Variable | Purpose |
|---|---|
| `RESEND_API_KEY` | Resend API key. If it isn't set, the notifier only logs, so tests and local runs need no key |
| `EMAIL_FROM` | Sender. `onboarding@resend.dev` works without a domain but only delivers to your own Resend account email |
| `RUN_WORKER` | `1` runs the scheduler loop inside the web process (demo, because Render's free tier has no background workers) |

`POST /v1/reminders/test` sends one reminder right away to the signed-in user.

### Letting anyone receive test emails
Resend's test sender only delivers to the Resend account owner. To let **any** reviewer get a real email, set one of these on Render (Environment tab, as secrets):
- **Gmail SMTP:** `SMTP_USER` = your Gmail address, `SMTP_PASSWORD` = a Google **App Password** (Google Account → Security → 2-Step Verification → App passwords). Free, ~500/day. Some free hosts block outbound SMTP ports; if sending fails, use Brevo.
- **Brevo (HTTPS):** `BREVO_API_KEY` + `BREVO_SENDER` (a sender address you've verified in Brevo). Free 300/day, no domain needed, and it works over HTTPS.

The code picks the provider automatically: Brevo > SMTP > Resend > log-only.
