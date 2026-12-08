# MissNoMore

**Will I make my train connection in North Indian fog?**

MissNoMore (built under the working name *Fog Mode*) is a prototype that checks a two-train journey, flags connections that are too tight or do not work on schedule, and suggests alternatives. Despite the name, it cannot guarantee a connection. When there is not enough data, it says the risk is **unknown**.

## Features

- Two-train connection check with overnight and running-day handling
- Warning when the scheduled buffer is below your minimum, or the second train leaves before you arrive
- Delay estimates (p10, p50, p90) built only from observed delays
- Miss probability and risk level when enough history exists
- Later or earlier train alternatives from the tracked trains
- Fog-related weather forecasts (shown for context, not used in the estimate)
- Delay collector with scheduling, backoff on network and rate-limit errors, daily backups and a health check

## How estimates work

| Usable samples | Result |
|---|---|
| Fewer than 5 | No percentiles, confidence "insufficient" |
| 5 to 13 | Low confidence |
| 14 or more | Medium confidence |

A miss probability is shown only when both delay estimates have enough samples: green below 20%, yellow 20-50%, red above 50%. Predicted times from the data provider are stored separately and never used as observed delays.

## Tech stack

- **Backend:** Python, FastAPI, SQLAlchemy, SQLite
- **Frontend:** React, TypeScript, Vite
- **Data:** [RailRadar](https://railradar.in) for trains, [Open-Meteo](https://open-meteo.com) for weather
- **Scheduling:** Windows Task Scheduler

```
RailRadar ──┐
            ├─> collectors ─> SQLite ─> FastAPI ─> React UI
Open-Meteo ─┘
```

## Setup (Windows)

You need Python, Node.js and your own RailRadar API key.

```powershell
git clone https://github.com/10-Mohan/MissNoMore.git
cd MissNoMore
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
Copy-Item .env.example .env
```

Add your key to `.env` as `RAILRADAR_API_KEY`. Never commit this file.

Train schedules and station data are not included in the repository. Build them locally (this uses API quota, about one request per tracked train in `trains.json`):

```powershell
.\.venv\Scripts\python.exe backend\scripts\collect_delays.py --refresh-catalog
```

## Run

Terminal 1 (backend):

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

Terminal 2 (frontend):

```powershell
cd frontend
npm ci
npm run dev
```

Open http://127.0.0.1:5173.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Service check |
| GET | `/tracked-trains` | Tracked trains and their halts |
| POST | `/predict-delay` | Delay estimate for a train and station |
| POST | `/check-journey` | Connection check and alternatives |

## Data collection

```powershell
.\.venv\Scripts\python.exe backend\scripts\collect_weather.py
.\.venv\Scripts\python.exe backend\scripts\collect_delays.py --due --dry-run
.\.venv\Scripts\python.exe backend\scripts\status.py
.\.venv\Scripts\python.exe backend\scripts\health.py
```

> **Warning: check your API quota before collecting.** The author's RailRadar account allows **100 requests per month**. The code's current limits (300 per day, 240 automatic) and 20-train list were designed on a wrong assumption and do **not** fit that quota. Do not install the scheduled task on a 100-request plan until the limits and train list are reduced.

The scheduled task script is `scripts\windows\collector_task.ps1` (`-Install`, `-Status`, `-Remove`).

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s backend\tests
cd frontend
npm test
npm run build
```

## Limitations

- Very little delay history has been collected, so risk currently shows as unknown
- Only the trains in `trains.json` are searched
- Some stations often lack observed times from the data source
- Weather forecasts do not affect predictions yet
- Seat availability is not checked
- Transfers between different stations are not supported
- Runs locally; there is no hosted deployment

## Next steps

- Fit collection to the monthly API quota (1-3 trains, mainly final results)
- Collect enough history to evaluate the baseline
- Test whether weather and the incoming rake's delay improve predictions
- Try an ML model such as quantile regression and compare it with the baseline

## Data and attribution

Train data comes from RailRadar and is subject to its [terms](https://railradar.in/terms); raw responses and derived catalogs are deliberately excluded from this repository. Weather data is from [Open-Meteo](https://open-meteo.com).

## Author

Mohan Kumbar

## Run on AWS (SAM CLI, no AWS account needed)

MissNoMore's demo API runs as an AWS Lambda function behind API Gateway, using the open-source **AWS SAM CLI** locally. All data is fictional.

Requirements: Docker Desktop (running) and [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html).

1. Terminal 1 - start the Lambda API:
```
   cd aws
   sam build
   sam local start-api --port 8000
   ```

2. Terminal 2 - start the frontend:

   ```
   cd frontend
   npm install
   npm run dev
   ```

3. Open the printed link. Try train 90001 (RVT to HCJ), then 90004 (HCJ to SNV).

The same template deploys to a real AWS account with `sam deploy --guided` (Lambda + API Gateway).
