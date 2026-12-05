export interface TrackedStation {
  code: string;
  name: string;
  sequence: number;
  arrival: string | null;
  arrival_day: number | null;
  departure: string | null;
  departure_day: number | null;
}

export interface TrackedTrain {
  train_number: string;
  train_name: string;
  running_days: string[];
  stations: TrackedStation[];
}

export interface DelayEstimate {
  train_number: string;
  station_code: string;
  source_departure_date: string;
  event_type: "arrival" | "departure";
  sample_count: number;
  observed_days: number;
  confidence: string;
  p10_delay_minutes: number | null;
  p50_delay_minutes: number | null;
  p90_delay_minutes: number | null;
  evidence_used: Array<Record<string, unknown>>;
  method: string;
}

export interface WeatherForecast {
  station_code: string;
  forecast_target_time: string;
  fetched_at: string;
  model_run_time: string | null;
  visibility: number | null;
  relative_humidity_2m: number | null;
  temperature_2m: number | null;
  dew_point_2m: number | null;
  wind_speed_10m: number | null;
}

export interface JourneyAlternative {
  train_number: string;
  train_name: string;
  source_departure_date: string;
  departure_station: string;
  departure_at: string;
  arrival_station: string;
  arrival_at: string;
  destination_arrival_at: string;
  scheduled_buffer_minutes: number;
  change_in_destination_arrival_minutes: number;
  sample_counts: {
    first_train_arrival: number;
    second_train_departure: number;
  };
  confidence: string;
  miss_probability_percent: number | "unknown";
  risk_level: string;
  seat_availability: "not checked" | string;
}

export interface AlternativeGroup {
  known_risk_options: JourneyAlternative[];
  unknown_risk_options: JourneyAlternative[];
  omitted_known_risk_count?: number;
  omitted_unknown_risk_count?: number;
  reason: string | null;
}

export interface JourneyResult {
  valid: boolean;
  first_train: {
    train_number: string;
    train_name: string;
    source_departure_date: string;
    boarding_station: string;
    boarding_at: string;
    change_station: string;
    change_arrival_at: string;
    arrival_delay_estimate: DelayEstimate;
  };
  second_train: {
    train_number: string;
    train_name: string;
    source_departure_date: string;
    change_station: string;
    change_departure_at: string;
    destination: string;
    destination_arrival_at: string;
    departure_delay_estimate: DelayEstimate;
  };
  scheduled_buffer_minutes: number;
  minimum_transfer_minutes: number;
  scheduled_buffer_meets_minimum: boolean;
  miss_probability_percent: number | "unknown";
  risk_level: string;
  confidence: string;
  probability_method: string;
  weather_forecasts: {
    first_train_arrival: WeatherForecast | null;
    second_train_departure: WeatherForecast | null;
    effect_applied: false;
  };
  warnings: string[];
  alternatives: {
    searched: boolean;
    requested: boolean;
    triggered_by: string[];
    search_scope: string;
    later_second_trains: AlternativeGroup;
    earlier_first_trains: AlternativeGroup;
    reason: string | null;
  };
}

export interface JourneyRequest {
  first_train: string;
  boarding_station: string;
  change_station: string;
  second_train: string;
  destination: string;
  boarding_date: string;
  minimum_transfer_minutes: number;
  include_alternatives: boolean;
}
