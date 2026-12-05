import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "./App";
import type { JourneyResult, TrackedTrain } from "./types";

const trackedTrains: TrackedTrain[] = [
  {
    train_number: "12417",
    train_name: "Fixture First",
    running_days: ["sun"],
    stations: [
      {
        code: "BOARD",
        name: "Boarding",
        sequence: 1,
        arrival: null,
        arrival_day: null,
        departure: "10:00",
        departure_day: 1,
      },
      {
        code: "CHANGE",
        name: "Change",
        sequence: 2,
        arrival: "12:00",
        arrival_day: 1,
        departure: "12:05",
        departure_day: 1,
      },
    ],
  },
  {
    train_number: "12004",
    train_name: "Fixture Second",
    running_days: ["sun"],
    stations: [
      {
        code: "CHANGE",
        name: "Change",
        sequence: 1,
        arrival: null,
        arrival_day: null,
        departure: "12:45",
        departure_day: 1,
      },
      {
        code: "DEST",
        name: "Destination",
        sequence: 2,
        arrival: "14:00",
        arrival_day: 1,
        departure: null,
        departure_day: null,
      },
    ],
  },
];

function estimate(eventType: "arrival" | "departure", sampleCount = 0) {
  return {
    train_number: eventType === "arrival" ? "12417" : "12004",
    station_code: "CHANGE",
    source_departure_date: "2026-12-06",
    event_type: eventType,
    sample_count: sampleCount,
    observed_days: sampleCount > 0 ? 1 : 0,
    confidence: "insufficient",
    p10_delay_minutes: null,
    p50_delay_minutes: null,
    p90_delay_minutes: null,
    evidence_used: [],
    method: "Not enough data",
  };
}

function journeyResult({
  shortBuffer = false,
  searched = false,
  withNamedAlternative = false,
}: {
  shortBuffer?: boolean;
  searched?: boolean;
  withNamedAlternative?: boolean;
} = {}): JourneyResult {
  const reason = "No local-catalog train met the constraints.";
  const emptyGroup = {
    known_risk_options: [],
    unknown_risk_options: [],
    omitted_known_risk_count: 0,
    omitted_unknown_risk_count: 0,
    reason: searched ? reason : "Search was not triggered.",
  };
  const laterGroup = {
    known_risk_options: [],
    unknown_risk_options: withNamedAlternative
      ? [
          {
            train_number: "15566",
            train_name: "Fixture Alternative",
            source_departure_date: "2026-12-06",
            departure_station: "CHANGE",
            departure_at: "2026-12-06T13:00:00+05:30",
            arrival_station: "DEST",
            arrival_at: "2026-12-06T14:30:00+05:30",
            destination_arrival_at: "2026-12-06T14:30:00+05:30",
            scheduled_buffer_minutes: 60,
            change_in_destination_arrival_minutes: 30,
            sample_counts: {
              first_train_arrival: 0,
              second_train_departure: 0,
            },
            confidence: "insufficient",
            miss_probability_percent: "unknown" as const,
            risk_level: "unknown",
            seat_availability: "not checked",
          },
        ]
      : [],
    omitted_known_risk_count: 0,
    omitted_unknown_risk_count: 0,
    reason: searched && !withNamedAlternative ? reason : null,
  };
  return {
    valid: true,
    first_train: {
      train_number: "12417",
      train_name: "Fixture First",
      source_departure_date: "2026-12-06",
      boarding_station: "BOARD",
      boarding_at: "2026-12-06T10:00:00+05:30",
      change_station: "CHANGE",
      change_arrival_at: "2026-12-06T12:00:00+05:30",
      arrival_delay_estimate: estimate("arrival", 1),
    },
    second_train: {
      train_number: "12004",
      train_name: "Fixture Second",
      source_departure_date: "2026-12-06",
      change_station: "CHANGE",
      change_departure_at: "2026-12-06T12:14:00+05:30",
      destination: "DEST",
      destination_arrival_at: "2026-12-06T14:00:00+05:30",
      departure_delay_estimate: estimate("departure"),
    },
    scheduled_buffer_minutes: shortBuffer ? 14 : 60,
    minimum_transfer_minutes: 30,
    scheduled_buffer_meets_minimum: !shortBuffer,
    miss_probability_percent: "unknown",
    risk_level: "unknown",
    confidence: "insufficient",
    probability_method: "unknown: both event distributions need at least 5 samples",
    weather_forecasts: {
      first_train_arrival: null,
      second_train_departure: null,
      effect_applied: false,
    },
    warnings: ["Miss probability is unknown because there is not enough data."],
    alternatives: {
      searched,
      requested: false,
      triggered_by: shortBuffer ? ["scheduled_buffer_below_minimum"] : [],
      search_scope: "Cached tracked trains only.",
      later_second_trains: laterGroup,
      earlier_first_trains: emptyGroup,
      reason: searched ? reason : null,
    },
  };
}

function jsonResponse(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

async function submitJourney(
  result: JourneyResult,
): Promise<ReturnType<typeof vi.fn>> {
  const fetchMock = vi.fn();
  fetchMock
    .mockResolvedValueOnce(jsonResponse(trackedTrains))
    .mockResolvedValueOnce(jsonResponse(result));
  vi.stubGlobal("fetch", fetchMock);
  render(<App />);

  await screen.findByRole("heading", { name: "Build your connection" });
  fireEvent.change(screen.getByLabelText("First train"), {
    target: { value: "12417" },
  });
  fireEvent.change(screen.getByLabelText("Second train"), {
    target: { value: "12004" },
  });
  fireEvent.change(screen.getByLabelText("Boarding station"), {
    target: { value: "BOARD" },
  });
  fireEvent.change(screen.getByLabelText("Change station"), {
    target: { value: "CHANGE" },
  });
  fireEvent.change(screen.getByLabelText("Destination"), {
    target: { value: "DEST" },
  });
  fireEvent.change(screen.getByLabelText("Boarding date"), {
    target: { value: "2026-12-06" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Check connection" }));
  await screen.findByRole("heading", { name: "Connection result" });
  return fetchMock;
}

describe("journey result UI", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("shows unknown risk as a distinct grey state and allows a second alternatives request", async () => {
    const fetchMock = await submitJourney(journeyResult());
    fetchMock.mockResolvedValueOnce(
      jsonResponse(journeyResult({ searched: true })),
    );

    expect(screen.getByLabelText("Connection risk: Unknown risk")).toHaveClass(
      "risk--unknown",
    );
    expect(screen.getByText("Miss probability:")).toBeInTheDocument();
    expect(screen.getByText("Unknown — not enough data")).toBeInTheDocument();
    expect(
      screen.getByText("1 observed sample across 1 observed day · insufficient confidence"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/0 observed samples/)).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", {
        name: "Search alternatives despite unknown risk",
      }),
    );

    await screen.findAllByText("No local-catalog train met the constraints.");
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    const request = fetchMock.mock.calls[2][1] as RequestInit;
    expect(JSON.parse(String(request.body))).toMatchObject({
      include_alternatives: true,
    });
  });

  it("puts the short-buffer warning above an unknown-risk result", async () => {
    await submitJourney(journeyResult({ shortBuffer: true, searched: true }));

    const warning = screen.getByRole("alert");
    expect(warning).toHaveTextContent("Scheduled connection is below your minimum");
    expect(warning).toHaveTextContent("Only 14 min between trains");
    expect(screen.getByLabelText("Connection risk: Unknown risk")).toHaveClass(
      "risk--unknown",
    );
  });

  it("explains when both alternative lists are empty", async () => {
    await submitJourney(journeyResult({ shortBuffer: true, searched: true }));

    expect(
      screen.getByRole("heading", { name: "Later second trains" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Earlier first trains" }),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText("No local-catalog train met the constraints.").length,
    ).toBeGreaterThan(0);
    expect(screen.getByText(/Only tracked trains are searched/)).toBeInTheDocument();
  });

  it("shows catalog names in train choices, journey legs, and alternatives", async () => {
    await submitJourney(journeyResult({ searched: true, withNamedAlternative: true }));

    expect(
      screen.getAllByRole("option", { name: "12417 · Fixture First" }),
    ).toHaveLength(2);
    expect(
      screen.getAllByRole("option", { name: "12004 · Fixture Second" }),
    ).toHaveLength(2);
    expect(screen.getByText("First train · 12417 · Fixture First")).toBeInTheDocument();
    expect(screen.getByText("Second train · 12004 · Fixture Second")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "15566 · Fixture Alternative" }),
    ).toBeInTheDocument();
  });

  it("shows a clear backend-offline state when the catalog request fails", async () => {
    const fetchMock = vi.fn().mockRejectedValueOnce(new TypeError("fetch failed"));
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    expect(
      await screen.findByText(
        "Backend unavailable. Start the FastAPI server and try again.",
      ),
    ).toBeInTheDocument();
  });

  it("shows validation details returned by the journey endpoint", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(trackedTrains))
      .mockResolvedValueOnce(jsonResponse({ detail: "Invalid station order." }, 422));
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);
    await screen.findByRole("heading", { name: "Build your connection" });

    fireEvent.change(screen.getByLabelText("First train"), {
      target: { value: "12417" },
    });
    fireEvent.change(screen.getByLabelText("Second train"), {
      target: { value: "12004" },
    });
    fireEvent.change(screen.getByLabelText("Boarding station"), {
      target: { value: "BOARD" },
    });
    fireEvent.change(screen.getByLabelText("Change station"), {
      target: { value: "CHANGE" },
    });
    fireEvent.change(screen.getByLabelText("Destination"), {
      target: { value: "DEST" },
    });
    fireEvent.change(screen.getByLabelText("Boarding date"), {
      target: { value: "2026-12-06" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Check connection" }));

    expect(await screen.findByText("Invalid station order.")).toBeInTheDocument();
  });
});
