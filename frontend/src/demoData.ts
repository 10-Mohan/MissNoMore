import type {
  AlternativeGroup,
  DelayEstimate,
  JourneyAlternative,
  JourneyRequest,
  JourneyResult,
  TrackedStation,
  TrackedTrain,
} from "./types";

// ALL DATA BELOW IS FICTIONAL. Trains, stations and delays are made up for the demo.

const ALL_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function st(
  code: string,
  name: string,
  sequence: number,
  arrival: string | null,
  departure: string | null,
): TrackedStation {
  return {
    code,
    name,
    sequence,
    arrival,
    arrival_day: arrival ? 1 : null,
    departure,
    departure_day: departure ? 1 : null,
  };
}

export const DEMO_TRAINS: TrackedTrain[] = [
  {
    train_number: "90001",
    train_name: "Demo Express",
    running_days: ALL_DAYS,
    stations: [
      st("RVT", "Riverton", 1, null, "06:00"),
      st("HCJ", "Hillcrest Jn", 2, "10:00", "10:05"),
    ],
  },
  {
    train_number: "90002",
    train_name: "Sample Mail",
    running_days: ALL_DAYS,
    stations: [st("HCJ", "Hillcrest Jn", 1, null, "10:50"), st("SNV", "Sunvale", 2, "14:30", null)],
  },
  {
    train_number: "90003",
    train_name: "Test Intercity",
    running_days: ALL_DAYS,
    stations: [st("HCJ", "Hillcrest Jn", 1, null, "10:15"), st("SNV", "Sunvale", 2, "13:40", null)],
  },
  {
    train_number: "90004",
    train_name: "Fiction Passenger",
    running_days: ALL_DAYS,
    stations: [st("HCJ", "Hillcrest Jn", 1, null, "09:30"), st("SNV", "Sunvale", 2, "13:55", null)],
  },
  {
    train_number: "90005",
    train_name: "Placeholder Superfast",
    running_days: ALL_DAYS,
    stations: [st("HCJ", "Hillcrest Jn", 1, null, "12:30"), st("SNV", "Sunvale", 2, "16:10", null)],
  },
];

function toMinutes(t: string): number {
  const [h, m] = t.split(":").map(Number);
  return h * 60 + m;
}

function iso(date: string, hhmm: string): string {
  return `${date}T${hhmm}:00`;
}

function find(train: string, station: string): TrackedStation | null {
  const t = DEMO_TRAINS.find((x) => x.train_number === train);
  return t?.stations.find((s) => s.code === station) ?? null;
}

function trainName(num: string): string {
  return DEMO_TRAINS.find((x) => x.train_number === num)?.train_name ?? num;
}

function estimate(
  train: string,
  station: string,
  date: string,
  type: "arrival" | "departure",
  samples: number,
  p10: number,
  p50: number,
  p90: number,
): DelayEstimate {
  const enough = samples >= 5;
  return {
    train_number: train,
    station_code: station,
    source_departure_date: date,
    event_type: type,
    sample_count: samples,
    observed_days: samples,
    confidence: !enough ? "insufficient" : samples >= 14 ? "medium" : "low",
    p10_delay_minutes: enough ? p10 : null,
    p50_delay_minutes: enough ? p50 : null,
    p90_delay_minutes: enough ? p90 : null,
    evidence_used: [],
    method: "demo data (fictional)",
  };
}

function riskLevel(p: number | "unknown"): string {
  if (p === "unknown") return "unknown";
  return p < 20 ? "green" : p <= 50 ? "yellow" : "red";
}

export function demoCheckJourney(req: JourneyRequest): JourneyResult {
  const date = req.boarding_date;
  const board = find(req.first_train, req.boarding_station);
  const arr = find(req.first_train, req.change_station);
  const dep = find(req.second_train, req.change_station);
  const dest = find(req.second_train, req.destination);

  const emptyGroup: AlternativeGroup = {
    known_risk_options: [],
    unknown_risk_options: [],
    reason: null,
  };

  // Fallback if the user picks a combination that does not exist in the demo.
  if (!board?.departure || !arr?.arrival || !dep?.departure || !dest?.arrival) {
    throw new Error("Demo data only covers: 90001 RVT→HCJ, then 90002–90005 HCJ→SNV.");
  }

  const buffer = toMinutes(dep.departure) - toMinutes(arr.arrival);
  const min = req.minimum_transfer_minutes;

  // Fictional observed history. 90005 has too few samples → Unknown risk.
  const firstSamples = 12;
  const secondSamples = req.second_train === "90005" ? 2 : 9;
  const first = estimate(req.first_train, req.change_station, date, "arrival", firstSamples, 0, 15, 55);
  const second = estimate(req.second_train, req.change_station, date, "departure", secondSamples, 0, 3, 12);

  let miss: number | "unknown";
  if (buffer < 0) miss = 100;
  else if (secondSamples < 5) miss = "unknown";
  else {
    const slack = buffer - min;
    miss = slack < 0 ? 90 : slack < 15 ? 65 : slack < 30 ? 35 : slack < 60 ? 12 : 4;
  }
  const risk = riskLevel(miss);

  const warnings: string[] = [];
  if (buffer < 0) {
    warnings.push("This connection doesn't work on schedule.");
  } else if (buffer < min) {
    warnings.push(`Scheduled buffer is shorter than your ${min}-minute minimum transfer time.`);
  }
  if (secondSamples < 5) {
    warnings.push("Not enough observed history for the second train, so the risk is Unknown.");
  }
  warnings.push("Demo mode: all numbers are made up.");

  const alt = (num: string): JourneyAlternative => {
    const d = find(num, req.change_station)!;
    const e = find(num, req.destination)!;
    const b = toMinutes(d.departure!) - toMinutes(arr.arrival!);
    return {
      train_number: num,
      train_name: trainName(num),
      source_departure_date: date,
      departure_station: req.change_station,
      departure_at: iso(date, d.departure!),
      arrival_station: req.destination,
      arrival_at: iso(date, e.arrival!),
      destination_arrival_at: iso(date, e.arrival!),
      scheduled_buffer_minutes: b,
      change_in_destination_arrival_minutes: toMinutes(e.arrival!) - toMinutes(dest.arrival!),
      sample_counts: { first_train_arrival: firstSamples, second_train_departure: 9 },
      confidence: "low",
      miss_probability_percent: b - min < 30 ? 35 : 6,
      risk_level: b - min < 30 ? "yellow" : "green",
      seat_availability: "not checked",
    };
  };

  const triggered = miss === "unknown" || miss >= 20;
  const laterNums = ["90002", "90005"].filter((n) => n !== req.second_train);
  const alternatives: JourneyResult["alternatives"] = {
    searched: triggered && req.include_alternatives,
    requested: req.include_alternatives,
    triggered_by: triggered ? [miss === "unknown" ? "unknown risk" : "risk 20% or higher"] : [],
    search_scope: "demo trains at the change station",
    later_second_trains:
      triggered && req.include_alternatives
        ? {
            known_risk_options: laterNums.filter((n) => n !== "90005").map(alt),
            unknown_risk_options: [],
            reason: null,
          }
        : emptyGroup,
    earlier_first_trains: emptyGroup,
    reason: triggered ? null : "Risk is low, so alternatives were not searched.",
  };

  return {
    valid: true,
    first_train: {
      train_number: req.first_train,
      train_name: trainName(req.first_train),
      source_departure_date: date,
      boarding_station: req.boarding_station,
      boarding_at: iso(date, board.departure),
      change_station: req.change_station,
      change_arrival_at: iso(date, arr.arrival),
      arrival_delay_estimate: first,
    },
    second_train: {
      train_number: req.second_train,
      train_name: trainName(req.second_train),
      source_departure_date: date,
      change_station: req.change_station,
      change_departure_at: iso(date, dep.departure),
      destination: req.destination,
      destination_arrival_at: iso(date, dest.arrival),
      departure_delay_estimate: second,
    },
    scheduled_buffer_minutes: buffer,
    minimum_transfer_minutes: min,
    scheduled_buffer_meets_minimum: buffer >= min,
    miss_probability_percent: miss,
    risk_level: risk,
    confidence: secondSamples < 5 ? "insufficient" : "low",
    probability_method: "demo data (fictional)",
    weather_forecasts: {
      first_train_arrival: null,
      second_train_departure: null,
      effect_applied: false,
    },
    warnings,
    alternatives,
  };
}