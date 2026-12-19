# ParkOS — Vehicle Parking Management System

A full-stack parking lot management system. The backend is a **FastAPI** REST API backed by **PostgreSQL** (Neon in production); the frontend is a **zero-dependency HTML/CSS/JS SPA** with an industrial dark theme.

---

## Project Structure

```
parkos-parking-system/
├── api/                  # Deployed copy - what Vercel actually runs (see below)
│   └── index.py          # Vercel entrypoint, imports main:app
├── backend/               # Source of truth for local dev + tests
│   ├── auth.py           # Operator login (bearer token, no DB, no user table)
│   ├── main.py            # FastAPI app + all routes
│   ├── db.py               # Connection handling + schema setup
│   ├── parking.py         # Lot logic (park, remove, status)
│   ├── reports.py         # Daily/all-time reports (SQL-aggregated) + CSV export
│   ├── timeutil.py        # IST (India Standard Time) display/day-bucketing helpers
│   ├── requirements.txt
│   ├── data/               # Local report .txt output (auto-created)
│   └── tests/
│       ├── test_api.py
│       └── test_auth.py
├── frontend/
│   └── index.html         # Full SPA (no build step required)
├── scripts/
│   └── sync_backend_to_api.sh   # Run after editing backend/ - see below
└── .env.example
```

`api/` and `backend/` contain the same application code. `backend/` is
what you edit and test against locally; `api/` is the copy Vercel
actually deploys (`vercel.json` points at `api/index.py`). They're
kept as two synced copies rather than one shared module because
Vercel's Python builder bundles based on `api/`'s own contents, and a
cross-directory import hasn't been verified against a real deploy.
**After changing anything in `backend/`, run `./scripts/sync_backend_to_api.sh`
before committing** - otherwise your fix only ships to local dev, not
to the actual deployment.

---

## Features

**Backend (FastAPI)**
- `POST /api/login` — Exchange the operator password for a session token (rate-limited per IP; optionally records an operator name, carried in the token)
- `POST /api/logout-all` — Revoke every outstanding session token immediately (lost device, suspected leak) *(requires login)*
- `POST /api/park` — Park a vehicle; returns assigned slot *(requires login)*
- `POST /api/checkout/{vehicle_number}` — Checkout, calculate fee, log session, return a UPI payment link + QR code if `UPI_VPA` is set *(requires login)*
- `POST /api/checkout/undo/{vehicle_number}` — Undo a checkout made in the last 60 seconds, restoring the vehicle to its original slot *(requires login)*
- `GET  /api/status` — Slot occupancy stats
- `GET  /api/vehicles` — Currently parked vehicles
- `GET  /api/log` — Transaction history, paginated (`?limit=&offset=`), optionally filtered by plate (`?q=` - partial, case-insensitive)
- `GET  /api/log/export` — Full transaction history as a CSV download
- `GET  /api/report` — Daily revenue report, bucketed by **IST calendar day** (`?report_date=YYYY-MM-DD`, defaults to today in IST); add `&format=csv` for a CSV download instead of JSON
- `GET  /api/summary` — All-time totals
- `GET  /api/health` — DB-connectivity check for uptime monitoring (`200` + `{"status":"ok"}`, or `503` on failure); not used by the frontend

Browsing (status, vehicle list, history, reports) doesn't require
login. Only the two actions that change data - parking and checking
out a vehicle - are gated behind the operator login.

**Frontend (Vanilla SPA)**
- Dashboard with live stats + quick park/checkout
- Operator login modal with an optional name, so parked/checked-out
  rows and receipts show *who* handled them (only needed for park/checkout)
- Park Vehicle & Checkout pages, with a confirmation prompt before checkout
- Active vehicle table with inline checkout + an OVERSTAY badge past 12 hours
- Visual slot map (free / occupied)
- Daily revenue report with a date picker (defaults to today in IST)
  and a per-type breakdown, plus CSV export
- Paginated transaction history (newest first, "Load More"), with a
  live search box to filter by plate (partial match, carries across
  pages), plus full CSV export
- Receipt modal on checkout, with a UPI QR code (if configured), a
  print button, an UNDO button (60-second window), and the operator
  who processed it
- Toast notifications

---

## Parking Rates

| Type  | Rate/hour |
|-------|-----------|
| Bike  | ₹10       |
| Car   | ₹30       |
| Truck | ₹60       |

Minimum charge: 1 hour.

---

## Timezone

All timestamps are stored in UTC (`TIMESTAMPTZ` columns) and converted
to IST (India Standard Time, UTC+5:30, no DST) at the point of display
or when bucketing a transaction into a calendar day for the daily
report - see `backend/timeutil.py`. This matters because a vehicle
that checks out at, say, 11:30 PM IST has already crossed into the
next UTC day; bucketing by day in UTC (or using naive server-local
timestamps, as this app originally did) would silently attribute that
transaction to the wrong day's report.

---

## Getting Started

### 1 — Environment variables

Copy `.env.example` to `.env` and fill in real values (or export them
directly in your shell). Required:

- `DATABASE_URL` — your Postgres connection string
- `OPERATOR_PASSWORD` — the password operators use to log in
- `SECRET_KEY` — random string used to sign login tokens (`openssl rand -hex 32`)

`backend/main.py` and `db.py` will raise a clear error naming exactly
which one is missing if you forget one.

Optional:
- `UPI_VPA` — your UPI ID (e.g. `yourname@okaxis`). If set, checkout
  returns a UPI payment link + QR code for the fee. Leave unset to
  skip payment collection entirely - checkout still works.
- `UPI_PAYEE_NAME` — display name shown in the operator's UPI app
  (defaults to `ParkOS`).
- `TOKEN_TTL_HOURS` — how long a login session lasts before it expires
  on its own (defaults to `12`). Shortening this bounds the damage a
  leaked token can do; `POST /api/logout-all` (see below) revokes
  everyone's session immediately instead of waiting out the expiry.

### 2 — Backend

```bash
cd backend
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```

API docs: http://localhost:8000/docs

### 3 — Frontend

The frontend calls the API via a relative path (`const API = ""`), so
it expects to be served from the *same origin* as the API - which is
exactly how production works (Vercel serves both from one domain, see
`vercel.json`). Locally, that means opening `frontend/index.html`
directly (`file://`) won't reach the backend. Two ways to run it
locally instead:

- **Quickest**: temporarily change `const API = "";` to
  `const API = "http://localhost:8000";` near the top of the
  `<script>` block, then open `frontend/index.html` in your browser.
  Revert the line before committing.
- **Closer to production**: serve `frontend/` with any static file
  server (e.g. `python -m http.server 5500` from inside `frontend/`),
  set `ALLOWED_ORIGINS=http://localhost:5500` when starting the
  backend, and still point `API` at `http://localhost:8000` as above
  (CORS only permits the cross-origin request - it doesn't rewrite
  the relative URLs for you).

### 4 — Tests

```bash
cd backend
pytest tests/ -v
```

`test_api.py` needs `DATABASE_URL` pointed at a real (ideally scratch)
Postgres database and truncates `active_sessions`/`parking_log`/`login_attempts`
between tests (including coverage for IST day-boundary bucketing,
operator tracking, and login rate limiting). `test_auth.py` doesn't
touch the database at all and runs regardless - including through
`/api/login`, which fails open on the rate-limit check when there's no
DB to check against. CI (`.github/workflows/tests.yml`) runs both
against a throwaway Postgres service container on every push/PR.

---

## Configuration

**Slot count** — edit `ParkingLot(total_slots=50)` in `backend/main.py`.

**Parking rates** — edit `PARKING_RATES` in `backend/parking.py`.

**API base URL** — change `const API = "";` in `frontend/index.html`
(see "Frontend" above for why it's empty by default).

**Allowed origins for CORS** — set `ALLOWED_ORIGINS` (comma-separated).
Defaults to `http://localhost:8000,http://127.0.0.1:8000`. Production
doesn't need this changed since the frontend and API share an origin.

---

## Security notes

- Parking and checkout require an operator login (`POST /api/login`
  with `OPERATOR_PASSWORD`, returns a signed bearer token valid for
  `TOKEN_TTL_HOURS`, default 12). Read-only endpoints are
  intentionally left open.
- Tokens are stateless (signature + expiry, no DB lookup) until
  `POST /api/logout-all` is called, which invalidates every token
  issued before that moment - checked via one extra `token_revocations`
  lookup per request from then on. Since there's one shared password
  and no per-operator identity, this can only revoke *everyone's*
  session at once, including the caller's; there's no way to kick out
  a single compromised session while leaving others logged in. Like
  the rate limiter, this check fails open (treats the token as valid)
  if the database can't be reached, rather than locking every operator
  out over a DB hiccup.
- Login is rate-limited per IP (5 failed attempts / 15 minutes,
  tracked in the `login_attempts` table) to slow down brute-forcing
  the single shared password. If the attempt log can't be reached,
  the check fails open rather than locking every operator out.
- `vehicle_number` is restricted server-side to letters, numbers,
  hyphens, and spaces (max 20 characters) on **both** `/api/park` and
  `/api/checkout/{vehicle_number}`, and the frontend HTML-escapes
  everything it renders (including toast notifications), closing the
  stored-XSS gaps that used to exist here.
- This is deliberately a single shared operator credential, not
  per-user accounts with roles - right-sized for one login gating two
  write endpoints. An operator can optionally give their name at
  login; it's embedded in their session token and recorded on the
  park/checkout rows they create, for lightweight accountability
  (e.g. "who checked this vehicle out") without a real user table. If
  you need per-operator accounts, roles, or a separate park-by/
  checkout-by pair later, replace `auth.py` rather than extending it
  in place.
- The UPI link/QR code at checkout is a convenience for the operator
  to show the driver - it is **not** a payment gateway integration.
  Nothing here confirms a payment actually happened; the operator
  still has to see the money (cash, or a confirmation in their own
  UPI app) before releasing the vehicle.
- `POST /api/checkout/undo/{vehicle_number}` only works within 60
  seconds of the checkout, and only if the slot hasn't been given to
  another vehicle and the same plate hasn't already been re-parked -
  it covers "checked out the wrong vehicle by mistake," not a general
  audit/void trail. Any operator can undo any other operator's recent
  checkout (there's no per-operator ownership check); the restored
  session records whoever triggered the undo, not the original
  parking operator, since only the checkout operator survives once a
  session becomes a log row.

---

## Not implemented

A few things flagged as possible next steps were deliberately left out
of this round of changes, since they're bigger architectural additions
rather than fixes to the existing code:
- **Hardware/IoT integration** - automatic gate barriers, entry/exit
  sensors (e.g. ESP32-based), or camera-based plate recognition. Every
  entry/exit here is still operator-triggered.
- **Slot zoning/typing** - slots aren't reserved by vehicle type or
  physical zone; `ParkingLot` just assigns the first free slot.
- **Full audit/void trail** - `/api/checkout/undo` covers the narrow
  "undid it within 60 seconds" case only; there's no general history
  of corrections, no ability to void or edit an older row, and no log
  of *who* undid *whose* checkout beyond the restored row's operator
  field.
- **Multi-lot / multi-location** - one shared password and one slot
  pool; nothing here scopes operators, slots, or reports to a
  particular site.
- **QR/barcode ticket-based entry** - vehicle number is the only
  identifier; there's no printed ticket scanned at exit.
- **Real payment-gateway verification** - the UPI QR code is a
  convenience link, not a confirmed-payment webhook or receipt.
- **Offline/degraded-mode operation** - the app does nothing useful
  without a live database connection; there's no local queue-and-sync
  for a spotty connection.

---

## License

MIT — see [LICENSE](LICENSE).

## 🌐 Live Demo
[https://parkos-parking-system.vercel.app](https://parkos-parking-system.vercel.app)

Once you deploy these changes, set `OPERATOR_PASSWORD`, `SECRET_KEY`,
and (if you use it) `ALLOWED_ORIGINS` in Vercel's Project Settings →
Environment Variables — the live demo will otherwise 500 on login and
on any DB-touching route until `DATABASE_URL` and those two are set.
