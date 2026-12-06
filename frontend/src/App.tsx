import { useEffect, useMemo, useState } from "react";
import type { FormEvent } from "react";

import type {
  AlternativeGroup,
  DelayEstimate,
  JourneyAlternative,
  JourneyRequest,
  JourneyResult,
  TrackedStation,
  TrackedTrain,
  WeatherForecast,
} from "./types";

interface JourneyFormState {
  first_train: string;
  boarding_station: string;
  change_station: string;
  second_train: string;
  destination: string;
  boarding_date: string;
  minimum_transfer_minutes: string;
  include_alternatives: boolean;
}

interface ChangeChoice {
  station: TrackedStation;
  secondStop: TrackedStation;
}

const EMPTY_FORM: JourneyFormState = {
  first_train: "",
  boarding_station: "",
  change_station: "",
  second_train: "",
  destination: "",
  boarding_date: "",
  minimum_transfer_minutes: "30",
  include_alternatives: false,
};

function isTrackedTrainList(value: unknown): value is TrackedTrain[] {
  return (
    Array.isArray(value) &&
    value.every(
      (train) => {
        if (
          !isRecord(train) ||
          typeof train.train_number !== "string" ||
          typeof train.train_name !== "string" ||
          !Array.isArray(train.running_days) ||
          !Array.isArray(train.stations)
        ) {
          return false;
        }
        return train.stations.every(
          (station) =>
            isRecord(station) &&
            typeof station.code === "string" &&
            typeof station.name === "string" &&
            typeof station.sequence === "number",
        );
      },
    )
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isJourneyResult(value: unknown): value is JourneyResult {
  return (
    isRecord(value) &&
    typeof value.risk_level === "string" &&
    typeof value.scheduled_buffer_minutes === "number" &&
    isRecord(value.alternatives)
  );
}

async function responseError(response: Response): Promise<string> {
  let detail: unknown;
  try {
    const body: unknown = await response.json();
    if (typeof body === "object" && body !== null && "detail" in body) {
      detail = body.detail;
    }
  } catch {
    detail = undefined;
  }
  if (typeof detail === "string") {
    return detail;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((item) =>
        typeof item === "object" && item !== null && "msg" in item
          ? String(item.msg)
          : String(item),
      )
      .join(" ");
  }
  return `Request failed (${response.status} ${response.statusText || "error"}).`;
}

function formatDateTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return new Intl.DateTimeFormat("en-IN", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "Asia/Kolkata",
  }).format(date);
}

function formatArrivalChange(value: number): string {
  if (value === 0) {
    return "Same arrival time as the original journey";
  }
  const duration = formatDuration(Math.abs(value));
  return value > 0 ? `Arrive ${duration} later` : `Arrive ${duration} earlier`;
}

function formatDuration(minutes: number): string {
  const sign = minutes < 0 ? "-" : "";
  const total = Math.abs(minutes);
  const hours = Math.floor(total / 60);
  const remainingMinutes = total % 60;
  if (hours === 0) {
    return `${sign}${remainingMinutes} min`;
  }
  return remainingMinutes === 0
    ? `${sign}${hours} hr`
    : `${sign}${hours} hr ${remainingMinutes} min`;
}

function formatDelay(value: number | null): string {
  if (value === null || !Number.isFinite(value)) {
    return "Not enough data";
  }
  return `${value > 0 ? "+" : ""}${value} min`;
}

function formatSampleCount(count: number): string {
  return count > 0 ? `${count} observed sample${count === 1 ? "" : "s"}` : "Not enough data";
}

function confidenceLabel(confidence: string): string {
  return confidence === "insufficient" ? "Not enough data" : confidence;
}

function estimateSummary(estimate: DelayEstimate): string {
  const evidence =
    estimate.sample_count > 0
      ? `${formatSampleCount(estimate.sample_count)} across ${estimate.observed_days} observed day${estimate.observed_days === 1 ? "" : "s"}`
      : "Not enough data";
  const confidence =
    estimate.confidence === "insufficient"
      ? "insufficient confidence"
      : `${estimate.confidence} confidence`;
  return `${evidence} · ${confidence}`;
}

function riskLabel(risk: string): string {
  switch (risk) {
    case "green":
      return "Lower risk";
    case "yellow":
      return "Moderate risk";
    case "red":
      return "Higher risk";
    default:
      return "Unknown risk";
  }
}

function forecastValue(value: number | null, unit: string): string {
  return value === null || !Number.isFinite(value) ? "Not available" : `${value} ${unit}`;
}

function stationLabel(station: TrackedStation): string {
  return `${station.name} (${station.code})`;
}

function trainLabel(trainNumber: string, trainName: string): string {
  return trainName && trainName !== trainNumber
    ? `${trainNumber} · ${trainName}`
    : trainNumber;
}

function EstimatePanel({
  title,
  estimate,
}: {
  title: string;
  estimate: DelayEstimate;
}) {
  return (
    <section className="estimate-panel" aria-label={title}>
      <h4>{title}</h4>
      <p className="estimate-meta">{estimateSummary(estimate)}</p>
      <dl className="estimate-values">
        <div>
          <dt>p10</dt>
          <dd>{formatDelay(estimate.p10_delay_minutes)}</dd>
        </div>
        <div>
          <dt>p50</dt>
          <dd>{formatDelay(estimate.p50_delay_minutes)}</dd>
        </div>
        <div>
          <dt>p90</dt>
          <dd>{formatDelay(estimate.p90_delay_minutes)}</dd>
        </div>
      </dl>
    </section>
  );
}

function WeatherPanel({
  title,
  forecast,
}: {
  title: string;
  forecast: WeatherForecast | null;
}) {
  return (
    <section className="weather-panel">
      <h4>{title}</h4>
      <p className="weather-disclaimer">Model forecast, not used in risk estimate</p>
      {forecast ? (
        <>
          <p>
            {forecast.station_code} · forecast for{" "}
            <time dateTime={forecast.forecast_target_time}>
              {formatDateTime(forecast.forecast_target_time)}
            </time>
          </p>
          <dl className="weather-values">
            <div>
              <dt>Visibility</dt>
              <dd>{forecastValue(forecast.visibility, "m")}</dd>
            </div>
            <div>
              <dt>Humidity</dt>
              <dd>{forecastValue(forecast.relative_humidity_2m, "%")}</dd>
            </div>
          </dl>
          <p className="weather-fetched">
            Fetched{" "}
            <time dateTime={forecast.fetched_at}>{formatDateTime(forecast.fetched_at)}</time>
          </p>
        </>
      ) : (
        <p>No saved forecast is available for this event.</p>
      )}
    </section>
  );
}

function AlternativeCard({
  option,
  direction,
  result,
}: {
  option: JourneyAlternative;
  direction: "later" | "earlier";
  result: JourneyResult;
}) {
  return (
    <article className="alternative-card">
      <div className="alternative-heading">
        <h5>{trainLabel(option.train_number, option.train_name)}</h5>
        <span className={`risk-badge risk--${option.risk_level}`}>
          {riskLabel(option.risk_level)}
        </span>
      </div>
      <p className="alternative-arrival-change">
        {formatArrivalChange(option.change_in_destination_arrival_minutes)}
      </p>
      <p>
        Departs {option.departure_station} at{" "}
        <time dateTime={option.departure_at}>{formatDateTime(option.departure_at)}</time>
      </p>
      <p>
        Arrives {option.arrival_station} at{" "}
        <time dateTime={option.arrival_at}>{formatDateTime(option.arrival_at)}</time>
      </p>
      {direction === "earlier" && (
        <p>
          Then train{" "}
          {trainLabel(
            result.second_train.train_number,
            result.second_train.train_name,
          )}{" "}
          {result.second_train.change_station} at{" "}
          <time dateTime={result.second_train.change_departure_at}>
            {formatDateTime(result.second_train.change_departure_at)}
          </time>{" "}
          and arrives at {result.second_train.destination} at{" "}
          <time dateTime={option.destination_arrival_at}>
            {formatDateTime(option.destination_arrival_at)}
          </time>
        </p>
      )}
      <dl className="alternative-details">
        <div>
          <dt>Scheduled transfer buffer</dt>
          <dd>{formatDuration(option.scheduled_buffer_minutes)}</dd>
        </div>
        <div>
          <dt>Miss probability</dt>
          <dd>
            {option.miss_probability_percent === "unknown"
              ? "Unknown — not enough data"
              : `${option.miss_probability_percent}%`}
          </dd>
        </div>
        <div>
          <dt>Data confidence</dt>
          <dd>{confidenceLabel(option.confidence)}</dd>
        </div>
        <div>
          <dt>Arrival samples</dt>
          <dd>{formatSampleCount(option.sample_counts.first_train_arrival)}</dd>
        </div>
        <div>
          <dt>Departure samples</dt>
          <dd>{formatSampleCount(option.sample_counts.second_train_departure)}</dd>
        </div>
        <div>
          <dt>Seats</dt>
          <dd>Not checked</dd>
        </div>
      </dl>
    </article>
  );
}

function AlternativeGroupView({
  title,
  direction,
  group,
  result,
}: {
  title: string;
  direction: "later" | "earlier";
  group: AlternativeGroup;
  result: JourneyResult;
}) {
  return (
    <section className="alternative-group">
      <h4>{title}</h4>
      {group.known_risk_options.length > 0 && (
        <>
          <h5>Options with an estimate</h5>
          <div className="alternative-list">
            {group.known_risk_options.map((option) => (
              <AlternativeCard
                key={`${option.train_number}-${option.source_departure_date}`}
                option={option}
                direction={direction}
                result={result}
              />
            ))}
          </div>
        </>
      )}
      {group.unknown_risk_options.length > 0 && (
        <>
          <h5>Unknown risk — not described as safe</h5>
          <div className="alternative-list">
            {group.unknown_risk_options.map((option) => (
              <AlternativeCard
                key={`${option.train_number}-${option.source_departure_date}`}
                option={option}
                direction={direction}
                result={result}
              />
            ))}
          </div>
        </>
      )}
      {group.known_risk_options.length === 0 &&
        group.unknown_risk_options.length === 0 && (
          <p className="empty-note">
            {group.reason ?? "No qualifying alternatives were found."}
          </p>
        )}
      {(group.omitted_known_risk_count ?? 0) > 0 && (
        <p className="empty-note">
          {group.omitted_known_risk_count} additional estimated option(s) omitted.
        </p>
      )}
      {(group.omitted_unknown_risk_count ?? 0) > 0 && (
        <p className="empty-note">
          {group.omitted_unknown_risk_count} additional unknown-risk option(s) omitted.
        </p>
      )}
    </section>
  );
}

function JourneyResultCard({
  result,
  onRequestAlternatives,
  requestingAlternatives,
}: {
  result: JourneyResult;
  onRequestAlternatives: () => void;
  requestingAlternatives: boolean;
}) {
  return (
    <section className="result-card" aria-labelledby="result-title" aria-live="polite">
      <div className="result-title-row">
        <div>
          <p className="eyebrow">Journey assessment</p>
          <h2 id="result-title">Connection result</h2>
        </div>
        <span
          className={`risk-badge risk--${result.risk_level}`}
          aria-label={`Connection risk: ${riskLabel(result.risk_level)}`}
        >
          {riskLabel(result.risk_level)}
        </span>
      </div>

      {!result.scheduled_buffer_meets_minimum && (
        <div className="prominent-warning" role="alert">
          {result.scheduled_buffer_minutes < 0 ? (
            <>
              <strong>This connection doesn't work on schedule</strong>
              <span>
                The second train leaves{" "}
                {formatDuration(Math.abs(result.scheduled_buffer_minutes))} before
                you arrive.
              </span>
            </>
          ) : (
            <>
              <strong>Scheduled connection is below your minimum</strong>
              <span>
                Only {formatDuration(result.scheduled_buffer_minutes)} between
                trains; your minimum is{" "}
                {formatDuration(result.minimum_transfer_minutes)}.
              </span>
            </>
          )}
        </div>
      )}

      <div className="risk-summary">
        <p>
          Miss probability:{" "}
          <strong>
            {result.miss_probability_percent === "unknown"
              ? "Unknown — not enough data"
              : `${result.miss_probability_percent}%`}
          </strong>
        </p>
        <p>
          Scheduled buffer: <strong>{formatDuration(result.scheduled_buffer_minutes)}</strong>
        </p>
        <p>Confidence: {confidenceLabel(result.confidence)}</p>
      </div>

      <div className="legs-grid">
        <section className="leg-panel">
          <p className="eyebrow">
            First train ·{" "}
            {trainLabel(
              result.first_train.train_number,
              result.first_train.train_name,
            )}
          </p>
          <h3>{result.first_train.boarding_station} to {result.first_train.change_station}</h3>
          <p>
            Source departure date: <strong>{result.first_train.source_departure_date}</strong>
          </p>
          <p>
            Boards{" "}
            <time dateTime={result.first_train.boarding_at}>
              {formatDateTime(result.first_train.boarding_at)}
            </time>
          </p>
          <p>
            Arrives at change{" "}
            <time dateTime={result.first_train.change_arrival_at}>
              {formatDateTime(result.first_train.change_arrival_at)}
            </time>
          </p>
          <EstimatePanel
            title="Possible arrival delay"
            estimate={result.first_train.arrival_delay_estimate}
          />
        </section>

        <section className="leg-panel">
          <p className="eyebrow">
            Second train ·{" "}
            {trainLabel(
              result.second_train.train_number,
              result.second_train.train_name,
            )}
          </p>
          <h3>{result.second_train.change_station} to {result.second_train.destination}</h3>
          <p>
            Source departure date: <strong>{result.second_train.source_departure_date}</strong>
          </p>
          <p>
            Departs change{" "}
            <time dateTime={result.second_train.change_departure_at}>
              {formatDateTime(result.second_train.change_departure_at)}
            </time>
          </p>
          <p>
            Arrives at destination{" "}
            <time dateTime={result.second_train.destination_arrival_at}>
              {formatDateTime(result.second_train.destination_arrival_at)}
            </time>
          </p>
          <EstimatePanel
            title="Possible departure delay"
            estimate={result.second_train.departure_delay_estimate}
          />
        </section>
      </div>

      {result.warnings.length > 0 && (
        <section className="warnings-section" aria-label="Warnings">
          <h3>Warnings</h3>
          <ul>
            {result.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </section>
      )}

      <details className="method-details">
        <summary>How this estimate is calculated</summary>
        <p>{result.probability_method}</p>
      </details>

      <section className="weather-section" aria-labelledby="weather-title">
        <div>
          <p className="eyebrow">Weather context</p>
          <h3 id="weather-title">Forecast at {result.first_train.change_station}</h3>
        </div>
        <div className="weather-grid">
          <WeatherPanel
            title="First train arrival"
            forecast={result.weather_forecasts.first_train_arrival}
          />
          <WeatherPanel
            title="Second train departure"
            forecast={result.weather_forecasts.second_train_departure}
          />
        </div>
        <p className="weather-disclaimer">
          Model forecast, not used in risk estimate.
        </p>
      </section>

      {result.risk_level === "unknown" && !result.alternatives.searched && (
        <button
          className="secondary-button"
          type="button"
          onClick={onRequestAlternatives}
          disabled={requestingAlternatives}
        >
          {requestingAlternatives
            ? "Searching tracked trains…"
            : "Search alternatives despite unknown risk"}
        </button>
      )}

      <section className="alternatives-section" aria-labelledby="alternatives-title">
        <div className="alternatives-heading">
          <div>
            <p className="eyebrow">Local schedule search</p>
            <h3 id="alternatives-title">Alternative journeys</h3>
          </div>
          <p className="catalog-only-note">
            Only tracked trains are searched. Seat availability is not checked.
          </p>
        </div>
        <p className="search-scope">{result.alternatives.search_scope}</p>
        <div className="alternative-directions">
          <AlternativeGroupView
            title="Later second trains"
            direction="later"
            group={result.alternatives.later_second_trains}
            result={result}
          />
          <AlternativeGroupView
            title="Earlier first trains"
            direction="earlier"
            group={result.alternatives.earlier_first_trains}
            result={result}
          />
        </div>
      </section>
    </section>
  );
}

export default function App() {
  const [trains, setTrains] = useState<TrackedTrain[]>([]);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogError, setCatalogError] = useState<string | null>(null);
  const [form, setForm] = useState<JourneyFormState>(EMPTY_FORM);
  const [result, setResult] = useState<JourneyResult | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [apiError, setApiError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    async function loadCatalog() {
      setCatalogLoading(true);
      setCatalogError(null);
      try {
        const response = await fetch("/api/tracked-trains", {
          signal: controller.signal,
        });
        if (!response.ok) {
          throw new Error(await responseError(response));
        }
        const payload: unknown = await response.json();
        if (!isTrackedTrainList(payload)) {
          throw new Error("The backend returned an unexpected tracked-trains response.");
        }
        setTrains(payload);
      } catch (error) {
        if (controller.signal.aborted) {
          return;
        }
        setCatalogError(
          error instanceof TypeError
            ? "Backend unavailable. Start the FastAPI server and try again."
            : error instanceof Error
              ? error.message
              : "Could not load tracked trains.",
        );
      } finally {
        if (!controller.signal.aborted) {
          setCatalogLoading(false);
        }
      }
    }
    void loadCatalog();
    return () => controller.abort();
  }, []);

  const firstTrain = trains.find((train) => train.train_number === form.first_train);
  const secondTrain = trains.find((train) => train.train_number === form.second_train);
  const boardingChoices =
    firstTrain?.stations.filter((station) => station.departure !== null) ?? [];
  const selectedBoarding = firstTrain?.stations.find(
    (station) => station.code === form.boarding_station,
  );

  const changeChoices = useMemo<ChangeChoice[]>(() => {
    if (!firstTrain || !secondTrain || !selectedBoarding) {
      return [];
    }
    const matches: ChangeChoice[] = [];
    for (const firstStop of firstTrain.stations) {
      if (
        firstStop.sequence <= selectedBoarding.sequence ||
        firstStop.arrival === null
      ) {
        continue;
      }
      const secondStop = secondTrain.stations.find(
        (station) => station.code === firstStop.code && station.departure !== null,
      );
      if (secondStop) {
        matches.push({ station: firstStop, secondStop });
      }
    }
    return matches;
  }, [firstTrain, secondTrain, selectedBoarding]);
  const selectedChange = changeChoices.find(
    (choice) => choice.station.code === form.change_station,
  );
  const destinationChoices =
    secondTrain?.stations.filter(
      (station) =>
        station.arrival !== null &&
        selectedChange !== undefined &&
        station.sequence > selectedChange.secondStop.sequence,
    ) ?? [];

  function updateForm<K extends keyof JourneyFormState>(
    key: K,
    value: JourneyFormState[K],
  ) {
    setForm((current) => ({ ...current, [key]: value }));
  }

  async function checkJourney(includeAlternatives = form.include_alternatives) {
    if (
      !form.first_train ||
      !form.boarding_station ||
      !form.change_station ||
      !form.second_train ||
      !form.destination ||
      !form.boarding_date
    ) {
      setApiError("Choose valid stations and complete every required field.");
      return;
    }
    setSubmitting(true);
    setApiError(null);
    setResult(null);
    const body: JourneyRequest = {
      first_train: form.first_train,
      boarding_station: form.boarding_station,
      change_station: form.change_station,
      second_train: form.second_train,
      destination: form.destination,
      boarding_date: form.boarding_date,
      minimum_transfer_minutes: Number(form.minimum_transfer_minutes),
      include_alternatives: includeAlternatives,
    };
    try {
      const response = await fetch("/api/check-journey", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!response.ok) {
        throw new Error(await responseError(response));
      }
      const payload: unknown = await response.json();
      if (!isJourneyResult(payload)) {
        throw new Error("The backend returned an unexpected journey response.");
      }
      setResult(payload);
    } catch (error) {
      setApiError(
        error instanceof TypeError
          ? "Backend unavailable. Check that FastAPI is running, then try again."
          : error instanceof Error
            ? error.message
            : "Could not check this journey.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void checkJourney();
  }

  function selectTrain(which: "first_train" | "second_train", value: string) {
    if (which === "first_train") {
      setForm((current) => ({
        ...current,
        first_train: value,
        boarding_station: "",
        change_station: "",
        destination: "",
      }));
    } else {
      setForm((current) => ({
        ...current,
        second_train: value,
        change_station: "",
        destination: "",
      }));
    }
  }

  return (
    <main className="app-shell">
      <header className="site-header">
        <a className="brand" href="/" aria-label="MissNoMore home">
          <span className="brand-mark" aria-hidden="true">M</span>
          <span>MissNoMore</span>
        </a>
        <p className="header-note">North India · train connection check</p>
      </header>

      <div className="page-content">
        <section className="intro">
          <p className="eyebrow">Plan with the schedule. Prepare for uncertainty.</p>
          <h1>Will I make my connection?</h1>
          <p>
            Check a two-train journey using tracked schedules and locally observed
            delays. Unknown risk is always shown as unknown.
          </p>
        </section>

        <section className="form-card" aria-labelledby="journey-form-title">
          <div className="section-heading">
            <div>
              <p className="eyebrow">Journey details</p>
              <h2 id="journey-form-title">Build your connection</h2>
            </div>
          </div>

          {catalogLoading ? (
            <p className="status-message" role="status">Loading tracked trains…</p>
          ) : catalogError ? (
            <div className="error-message" role="alert">
              <strong>Could not load tracked trains</strong>
              <span>{catalogError}</span>
            </div>
          ) : trains.length === 0 ? (
            <p className="empty-note">No trains are currently tracked in the local catalog.</p>
          ) : (
            <form onSubmit={handleSubmit}>
              <div className="form-grid">
                <label>
                  First train
                  <select
                    value={form.first_train}
                    onChange={(event) => selectTrain("first_train", event.target.value)}
                    required
                  >
                    <option value="">Choose a tracked train</option>
                    {trains.map((train) => (
                      <option key={train.train_number} value={train.train_number}>
                        {trainLabel(train.train_number, train.train_name)}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  Boarding station
                  <select
                    value={form.boarding_station}
                    onChange={(event) => {
                      updateForm("boarding_station", event.target.value);
                      updateForm("change_station", "");
                      updateForm("destination", "");
                    }}
                    required
                    disabled={!firstTrain}
                  >
                    <option value="">Choose a boarding halt</option>
                    {boardingChoices.map((station) => (
                      <option key={`${station.code}-${station.sequence}`} value={station.code}>
                        {stationLabel(station)}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  Change station
                  <select
                    value={form.change_station}
                    onChange={(event) => {
                      updateForm("change_station", event.target.value);
                      updateForm("destination", "");
                    }}
                    required
                    disabled={changeChoices.length === 0}
                  >
                    <option value="">Choose a shared halt</option>
                    {changeChoices.map(({ station }) => (
                      <option key={`${station.code}-${station.sequence}`} value={station.code}>
                        {stationLabel(station)}
                      </option>
                    ))}
                  </select>
                  {firstTrain && secondTrain && form.boarding_station && changeChoices.length === 0 && (
                    <span className="field-hint">
                      No shared halt after this boarding station is available for this train pair.
                    </span>
                  )}
                </label>

                <label>
                  Second train
                  <select
                    value={form.second_train}
                    onChange={(event) => selectTrain("second_train", event.target.value)}
                    required
                  >
                    <option value="">Choose a tracked train</option>
                    {trains.map((train) => (
                      <option key={train.train_number} value={train.train_number}>
                        {trainLabel(train.train_number, train.train_name)}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  Destination
                  <select
                    value={form.destination}
                    onChange={(event) => updateForm("destination", event.target.value)}
                    required
                    disabled={!selectedChange}
                  >
                    <option value="">Choose a destination halt</option>
                    {destinationChoices.map((station) => (
                      <option key={`${station.code}-${station.sequence}`} value={station.code}>
                        {stationLabel(station)}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  Boarding date
                  <input
                    type="date"
                    value={form.boarding_date}
                    onChange={(event) => updateForm("boarding_date", event.target.value)}
                    required
                  />
                </label>

                <label>
                  Minimum transfer
                  <span className="input-with-suffix">
                    <input
                      type="number"
                      min="0"
                      step="1"
                      value={form.minimum_transfer_minutes}
                      onChange={(event) =>
                        updateForm("minimum_transfer_minutes", event.target.value)
                      }
                      required
                    />
                    <span>minutes</span>
                  </span>
                </label>
              </div>

              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={form.include_alternatives}
                  onChange={(event) =>
                    updateForm("include_alternatives", event.target.checked)
                  }
                />
                Search local alternatives even if risk is unknown
              </label>

              <button
                className="primary-button"
                type="submit"
                disabled={submitting || !form.first_train || !form.second_train}
              >
                {submitting ? "Checking connection…" : "Check connection"}
              </button>
            </form>
          )}
          {apiError && (
            <div className="error-message form-error" role="alert">
              <strong>Could not check this journey</strong>
              <span>{apiError}</span>
            </div>
          )}
        </section>

        {submitting && (
          <p className="status-message" role="status">Checking your journey…</p>
        )}
        {result && (
          <JourneyResultCard
            result={result}
            requestingAlternatives={submitting}
            onRequestAlternatives={() => void checkJourney(true)}
          />
        )}
      </div>

      <footer className="site-footer">
        MissNoMore uses local observed data and cached train schedules. Predictions
        are estimates, not guarantees.
      </footer>
    </main>
  );
}
