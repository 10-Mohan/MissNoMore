# Fog Mode

Fog Mode is a starter project for warning train travellers in North India when
fog-related delays could cause them to miss a connection, and for suggesting
alternatives.

## Project layout

- `backend/` - FastAPI application with SQLAlchemy and SQLite configured
- `frontend/` - mobile-first React and Vite journey checker
- `.env.example` - example environment variables

## Architecture

- `backend/` contains the FastAPI API, local SQLite models, the RailRadar
  collector, local delay/connection logic, and the Open-Meteo weather collector.
- `frontend/` is a React/TypeScript application served by Vite. Its `/api`
  proxy sends requests to FastAPI; the browser does not call external services.
- `fog_mode.db`, `train_catalog.json`, and `stations.json` are generated local
  state. They are not required in a checkout and are ignored by Git.
- `trains.json` configures the 20 tracked train numbers. Tests use synthetic
  RailRadar-shaped payloads and do not require API credentials or network calls.

## Windows setup

From the project root, create the Python environment and install backend
dependencies:

```powershell
Set-Location "D:\Fog Mode"
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt
Copy-Item .env.example .env
```

Edit `.env` locally to add `RAILRADAR_API_KEY`. Never commit or share that file.
On a fresh checkout, the local train catalog and station cache are absent.
After setting up the key, create them with:

```powershell
py backend\scripts\collect_delays.py --refresh-catalog
```

This makes RailRadar requests for missing train details and consumes the
account's API quota. It is not required for unit tests. Do not copy cached
catalogs or API responses from another user.

## Run the backend (Windows PowerShell)

From the project root:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt
Set-Location backend
uvicorn app.main:app --reload
```

The API will be available at <http://127.0.0.1:8000>. Check
<http://127.0.0.1:8000/health> for the health endpoint, or visit
<http://127.0.0.1:8000/docs> for the interactive API docs.

`RAILRADAR_API_KEY` in the project-root `.env` is used only by the backend
RailRadar client. The health endpoint and local prediction endpoints do not
use this key.

## Run the backend and frontend together (Windows)

Install backend dependencies as described above, and run these in two
PowerShell terminals from the project root. In terminal 1:

```powershell
Set-Location "D:\Fog Mode"
.\.venv\Scripts\Activate.ps1
python -m uvicorn app.main:app --app-dir backend --reload --host 127.0.0.1 --port 8000
```

In terminal 2 (run `npm ci` once after checkout, then use `npm run dev` on
subsequent starts):

```powershell
Set-Location "D:\Fog Mode\frontend"
npm ci
npm run dev
```

Open <http://127.0.0.1:5173>. Vite proxies `/api` requests to FastAPI on
`127.0.0.1:8000`; the browser does not call RailRadar or Open-Meteo.
Frontend tests and a production build:

```powershell
Set-Location "D:\Fog Mode\frontend"
npm test
npm run build
```

Backend tests (no external API calls):

```powershell
Set-Location "D:\Fog Mode"
.\.venv\Scripts\Activate.ps1
python -m unittest discover -s backend\tests
```

## RailRadar client and response samples

`backend/app/railradar.py` provides a raw-response client for the documented
train endpoints. It reads `RAILRADAR_API_KEY` from the project-root `.env`
(and falls back to `backend/.env` if the root file is absent), uses Bearer
authentication, enforces a persistent limit of 300 requests per Asia/Kolkata
day and 10 per rolling minute, retries transient failures, and caches
successful responses in memory for 30 seconds. Every network attempt,
including retries, counts toward the local limits.

RailRadar's documented external limits are monthly and per-minute; its docs do
not specify an external daily quota or a daily reset time. The app's 300/day
and 240 automatic/day counters are local policy and reset on the Asia/Kolkata
calendar day. On HTTP 429 the client honors `Retry-After`, uses the documented
rate-limit headers when available, and persists backoff across collector
restarts. If the monthly remaining header is zero and no retry time is given,
it holds requests until manually cleared after confirming the next billing
period has begun. This local command does not make an API request or reset
request counters:

```powershell
py backend\scripts\reset_railradar_backoff.py
```

See RailRadar's [rate-limit](https://railradar.in/docs/rate-limits) and
[error](https://railradar.in/docs/errors) documentation for current account
limits and billing-period status.

The sample script makes one client call for each endpoint and saves the
unmodified JSON response bodies under `samples/`. It does not interpret the
responses. The default train and station values are configurable:

```powershell
py backend\scripts\fetch_samples.py
```

It defaults to train `12417` and stations `NDLS` to `CNB`. Override them with
`--train-number`, `--from-station`, and `--to-station`. The script saves three
files in `samples/`. It never prints or logs the API key. RailRadar response
files and generated caches are ignored by Git; tests use synthetic payloads so
they work without these local files.

RailRadar's [Terms of Service](https://railradar.in/terms) state that API data
may be shown in your own apps, but may not be resold, redistributed in bulk, or
used to build a competing data service without written agreement. The
[OpenAPI specification](https://api.railradar.in/openapi.json) labels the API
license proprietary. For that reason, raw RailRadar samples, `train_catalog.json`
and `stations.json` are kept local and excluded from source control. The
collector recreates the caches from your own API account.

Run the backend unit tests with:

```powershell
py -m unittest discover -s backend\tests
```

## Automatic 15-minute polling

The collector has durable per-train schedules and run-day data in
`train_catalog.json`; `stations.json` merges station records from every cached
train without duplicate station codes. Refresh the catalog when changing
`trains.json` or when you want to load newly added trains:

```powershell
py backend\scripts\collect_delays.py --refresh-catalog
```

The automatic mode wakes every 15 minutes but only calls the API for due runs.
It uses the source departure date in the live API `date` parameter, first polls
one hour after departure, then polls at `max(3 hours, journey duration / 5)`.
It makes a final poll 30 minutes after scheduled arrival, then retries every
two hours while allowing for reported delays. Polling stops when
`data.status` is `completed`, after eight attempts per run (with two reserved
for final checks), or at the seven-day maximum run age. Failed attempts count
toward the per-run limit and don't stop other trains.

Automatic polling selects at most five runs per wake-up and paces usage toward
200 requests/day, below the hard automatic cap of 240/day and shared limits of
300/day and 10/minute. Final-arrival checks are prioritized when pacing or the
wake-up limit defers runs. Per-run attempts and next-poll times persist across
restarts. DNS/network failures stop that wake early, preserve the affected
run's attempt and final-fetch reserve, and retry on the next wake; local request
quota accounting remains conservative. A RailRadar 429 stops the wake and
persists a cross-wake backoff. Weather is skipped for a stopped cycle, while an
ordinary weather failure is tracked separately and retried after 30 minutes,
with exponential backoff up to six hours.

Dry-run before installing the task:

```powershell
py backend\scripts\collect_delays.py --due --dry-run
```

To install the Windows Task Scheduler task (the script uses the cached train
catalog and prints a fresh dry-run before registration; it does not refresh
train details):

```powershell
.\scripts\windows\collector_task.ps1 -Install
```

If PowerShell script execution is restricted, use:

```powershell
powershell -ExecutionPolicy Bypass -File ".\scripts\windows\collector_task.ps1" -Install
```

The task runs `--due` every 15 minutes with the project root as its working
directory, including when the project path contains spaces. Check or remove it
with:

```powershell
.\scripts\windows\collector_task.ps1 -Status
.\scripts\windows\collector_task.ps1 -Remove
```

View requests, recent runs, last successful fetch, today's errors, and
per-station observed, missing, pending, and not-yet-due event counts with:

```powershell
py backend\scripts\status.py
```

Run a seven-day, no-API simulation against the cached schedules for on-time
and six-hour-late arrivals:

```powershell
py backend\scripts\simulate_polling.py --days 7
```

The collector writes to `logs\collector.log` and ignores concurrent instances.
The request counter and snapshots are local SQLite files ignored by Git.

On each non-dry-run `--due` wake, the collector makes a SQLite online backup
before polling, while holding the same collector lock. Automatic backups are
integrity-checked and stored in `backups\automatic\`; only the latest seven
automatic backups are retained. Other/manual backups are not pruned. A backup
failure is logged and does not prevent train collection.

Check local collector health without making API calls:

```powershell
py backend\scripts\health.py
```

The report includes recent train/weather fetches, RailRadar usage, errors,
backup freshness/integrity, due runs, and observed-day coverage for tracked
train/station pairs.

Run a single collection cycle after creating the train catalog:

```powershell
py backend\scripts\collect_delays.py --once
```

For the already configured Task Scheduler setup, the collector runs with
`--due`; check its status with `.\scripts\windows\collector_task.ps1 -Status`.
Do not install another copy of the scheduled task.

Actual arrival/departure fields are populated only from valid `observed`
values. `predicted_*` fields keep forecast values and their response timestamps
separate. The read-only SQLite view `observed_training_events` exposes only
non-null observed arrival/departure events for model training.

To rebuild snapshots from the saved raw responses without API calls:

```powershell
py backend\scripts\rebuild_snapshots.py
```

The rebuild acquires the collector lock, creates a backup using SQLite's
backup API beside `fog_mode.db`, and replays raw responses in fetch order in
one transaction. Raw responses are retained unchanged.

## Open-Meteo hourly forecasts

The weather collector reads only halt stations in `trains.json`, using the
cached coordinates in `stations.json`. It requests 72 hourly forecast steps
for visibility, relative humidity, temperature, dew point, and wind speed in
one multi-location request, with timestamps in `Asia/Kolkata`. Forecast rows
are append-only; missing values remain SQL `NULL`. The standard forecast
response does not provide a model-run timestamp, so `model_run_time` remains
`NULL` rather than being inferred from response-generation diagnostics.
Open-Meteo documents comma-separated coordinate batching and list-shaped
responses, but does not publish a maximum location batch size. Its published
free-tier request limits are 600/minute, 5,000/hour, 10,000/day, and
300,000/month; this schedule makes at most four HTTP requests per day when
healthy.

Run one collection manually:

```powershell
py backend\scripts\collect_weather.py
```

The existing 15-minute `--due` collector collects weather only when due, every
six hours after success. Failed weather requests retry after 30 minutes, with
exponential backoff up to six hours. It shares the collector lock, backs up
`fog_mode.db` through SQLite's backup API before weather schema changes, and
logs weather failures without changing the train-collection result. Weather
requests do not call RailRadar. No additional Task Scheduler task is required.

`app.weather.join_arrival_with_forecast` joins an arrival event to the latest
forecast for its scheduled hour fetched strictly before the supplied prediction
time. It returns no forecast when no eligible row exists, preventing future
weather from leaking into training. Open-Meteo also offers Historical Forecast
and Single Runs APIs for earlier forecast runs; those APIs are not used here.
Ask before adding historical weather to training.

Open-Meteo forecast documentation: <https://open-meteo.com/en/docs>. The free
API is intended for non-commercial use; review its current terms and limits
before deployment.

## Local delay predictions and connection checks

The predictor reads only the SQLite `observed_training_events` view and cached
train schedules. It excludes the target run's event from its own history and
requires `fetched_at` to be strictly earlier than `prediction_time`. It uses
linear empirical percentiles only with at least five non-null observed delays:
5–13 samples are low confidence, 14 or more are medium, and fewer than five
returns `null` percentiles with insufficient confidence. A preceding halt can
serve as a clearly labelled low-confidence fallback. The latest observed delay
at an earlier halt in the target run is included as evidence and shifts the
distribution only when comparable history is available.

The API endpoints are:

- `GET /tracked-trains`, returning only trains in `trains.json`, their cached
  `running_days`, and ordered halt `stations` with `code`, `name`, `sequence`,
  arrival/departure times, and their day offsets. This endpoint reads the local
  catalog only.
- `POST /predict-delay` with `train_number`, `station_code`,
  `source_departure_date`, `event_type` (`arrival` or `departure`), and optional
  timezone-aware `prediction_time`.
- `POST /check-journey` with `first_train`, `boarding_station`, `change_station`,
  `second_train`, `destination`, `boarding_date`, and optional
  `minimum_transfer_minutes` (default 30).

The connection checker converts station dates to each train's source departure
date using the cached day offsets, then validates service days and halt order.
It reports an unknown miss probability unless both delay distributions have at
least five samples. Otherwise it pairs their observed delay samples and reports
the estimated miss share, assuming independent train delays. A scheduled
buffer below the requested minimum is flagged regardless of data. The latest
forecast for each scheduled change event may be displayed if it was fetched
before prediction time; weather is not used to adjust delay estimates. These
endpoints do not make external API calls.

`/check-journey` searches for alternatives when risk is yellow/red, the
scheduled buffer is below the requested minimum, or unknown risk is explicitly
requested with `"include_alternatives": true`. It returns up to three later
second-train choices and up to three earlier first-train choices, subject to
source-date running days, halt/order checks, current time, a minimum scheduled
buffer, and at most 24 hours waiting at the change station. Known-risk choices
are ranked by miss probability then destination arrival; unknown-risk choices
are returned in a separate list and are never described as safe. Search is
limited to `train_catalog.json`, and seat availability is always `"not
checked"`.

## Current limitations

- The local database has little observed history so far. Where evidence is
  insufficient, the connection risk and miss probability remain **unknown**;
  unknown is not a safe/green result.
- The local catalog covers only the 20 train numbers in `trains.json`.
- Weather forecasts are displayed as context but are not used in prediction.
- Seat availability is not checked for suggested alternatives.
- Schedules and delay estimates can be incomplete or change; verify travel
  details with official railway information before relying on them.

## Collect train delay snapshots

The collector reads train numbers from `trains.json`, fetches the live response
for each train, stores halt-only station snapshots and the raw response history
in the root `fog_mode.db`, and creates/updates `stations.json` from train
details. The station catalog is reused when it already covers the live route.
The existing RailRadar client counts retries against its persistent request
limits.

Run one collection cycle:

```powershell
py backend\scripts\collect_delays.py --once
```

To request a specific source departure date, use the documented `date` query
parameter:

```powershell
py backend\scripts\collect_delays.py --once --date 2026-12-04
```

When `--date` is omitted, RailRadar auto-detects the active run in
Asia/Kolkata. Snapshot rows are unique by train, `startDate`, and station
sequence. Re-fetches update known values but do not replace them with missing
values. Each successful live response is separately retained with its
`fetched_at` timestamp.
