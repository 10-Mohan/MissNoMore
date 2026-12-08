"""MissNoMore demo API for AWS Lambda.

ALL DATA IS FICTIONAL: made-up trains, stations and delays. No RailRadar data.
Routes: GET /health, GET /tracked-trains, POST /check-journey
"""
import json

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _st(code, name, seq, arr, dep):
    return {
        "code": code, "name": name, "sequence": seq,
        "arrival": arr, "arrival_day": 1 if arr else None,
        "departure": dep, "departure_day": 1 if dep else None,
    }


TRAINS = [
    {"train_number": "90001", "train_name": "Demo Express", "running_days": DAYS,
     "stations": [_st("RVT", "Riverton", 1, None, "06:00"), _st("HCJ", "Hillcrest Jn", 2, "10:00", "10:05")]},
    {"train_number": "90002", "train_name": "Sample Mail", "running_days": DAYS,
     "stations": [_st("HCJ", "Hillcrest Jn", 1, None, "10:50"), _st("SNV", "Sunvale", 2, "14:30", None)]},
    {"train_number": "90003", "train_name": "Test Intercity", "running_days": DAYS,
     "stations": [_st("HCJ", "Hillcrest Jn", 1, None, "10:15"), _st("SNV", "Sunvale", 2, "13:40", None)]},
    {"train_number": "90004", "train_name": "Fiction Passenger", "running_days": DAYS,
     "stations": [_st("HCJ", "Hillcrest Jn", 1, None, "09:30"), _st("SNV", "Sunvale", 2, "13:55", None)]},
    {"train_number": "90005", "train_name": "Placeholder Superfast", "running_days": DAYS,
     "stations": [_st("HCJ", "Hillcrest Jn", 1, None, "12:30"), _st("SNV", "Sunvale", 2, "16:10", None)]},
]


def _mins(t):
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _iso(date, hhmm):
    return f"{date}T{hhmm}:00"


def _find(train, station):
    for t in TRAINS:
        if t["train_number"] == train:
            for s in t["stations"]:
                if s["code"] == station:
                    return s
    return None


def _name(num):
    return next((t["train_name"] for t in TRAINS if t["train_number"] == num), num)


def _estimate(train, station, date, kind, samples, p10, p50, p90):
    enough = samples >= 5
    return {
        "train_number": train, "station_code": station, "source_departure_date": date,
        "event_type": kind, "sample_count": samples, "observed_days": samples,
        "confidence": "insufficient" if not enough else ("medium" if samples >= 14 else "low"),
        "p10_delay_minutes": p10 if enough else None,
        "p50_delay_minutes": p50 if enough else None,
        "p90_delay_minutes": p90 if enough else None,
        "evidence_used": [], "method": "demo data (fictional)",
    }


def _risk(p):
    if p == "unknown":
        return "unknown"
    return "green" if p < 20 else ("yellow" if p <= 50 else "red")


class JourneyError(Exception):
    pass


def check_journey(req):
    for k in ("first_train", "boarding_station", "change_station", "second_train",
              "destination", "boarding_date"):
        if not req.get(k):
            raise JourneyError(f"Missing field: {k}")
    date = req["boarding_date"]
    min_t = int(req.get("minimum_transfer_minutes", 30))
    board = _find(req["first_train"], req["boarding_station"])
    arr = _find(req["first_train"], req["change_station"])
    dep = _find(req["second_train"], req["change_station"])
    dest = _find(req["second_train"], req["destination"])
    if not (board and board["departure"] and arr and arr["arrival"]
            and dep and dep["departure"] and dest and dest["arrival"]):
        raise JourneyError("Demo data covers: 90001 RVT to HCJ, then 90002-90005 HCJ to SNV.")

    buffer = _mins(dep["departure"]) - _mins(arr["arrival"])
    first_n = 12
    second_n = 2 if req["second_train"] == "90005" else 9
    first = _estimate(req["first_train"], req["change_station"], date, "arrival", first_n, 0, 15, 55)
    second = _estimate(req["second_train"], req["change_station"], date, "departure", second_n, 0, 3, 12)

    if buffer < 0:
        miss = 100
    elif second_n < 5:
        miss = "unknown"
    else:
        slack = buffer - min_t
        miss = 90 if slack < 0 else 65 if slack < 15 else 35 if slack < 30 else 12 if slack < 60 else 4

    warnings = []
    if buffer < 0:
        warnings.append("This connection doesn't work on schedule.")
    elif buffer < min_t:
        warnings.append(f"Scheduled buffer is shorter than your {min_t}-minute minimum transfer time.")
    if second_n < 5:
        warnings.append("Not enough observed history for the second train, so the risk is Unknown.")
    warnings.append("Demo mode: all numbers are made up.")

    def alt(num):
        d = _find(num, req["change_station"])
        e = _find(num, req["destination"])
        b = _mins(d["departure"]) - _mins(arr["arrival"])
        tight = b - min_t < 30
        return {
            "train_number": num, "train_name": _name(num), "source_departure_date": date,
            "departure_station": req["change_station"], "departure_at": _iso(date, d["departure"]),
            "arrival_station": req["destination"], "arrival_at": _iso(date, e["arrival"]),
            "destination_arrival_at": _iso(date, e["arrival"]),
            "scheduled_buffer_minutes": b,
            "change_in_destination_arrival_minutes": _mins(e["arrival"]) - _mins(dest["arrival"]),
            "sample_counts": {"first_train_arrival": first_n, "second_train_departure": 9},
            "confidence": "low",
            "miss_probability_percent": 35 if tight else 6,
            "risk_level": "yellow" if tight else "green",
            "seat_availability": "not checked",
        }

    include = bool(req.get("include_alternatives"))
    triggered = miss == "unknown" or miss >= 20
    empty = {"known_risk_options": [], "unknown_risk_options": [], "reason": None}
    later = [n for n in ("90002", "90005") if n != req["second_train"] and n != "90005"]
    searched = triggered and include

    return {
        "valid": True,
        "first_train": {
            "train_number": req["first_train"], "train_name": _name(req["first_train"]),
            "source_departure_date": date, "boarding_station": req["boarding_station"],
            "boarding_at": _iso(date, board["departure"]), "change_station": req["change_station"],
            "change_arrival_at": _iso(date, arr["arrival"]), "arrival_delay_estimate": first,
        },
        "second_train": {
            "train_number": req["second_train"], "train_name": _name(req["second_train"]),
            "source_departure_date": date, "change_station": req["change_station"],
            "change_departure_at": _iso(date, dep["departure"]), "destination": req["destination"],
            "destination_arrival_at": _iso(date, dest["arrival"]), "departure_delay_estimate": second,
        },
        "scheduled_buffer_minutes": buffer,
        "minimum_transfer_minutes": min_t,
        "scheduled_buffer_meets_minimum": buffer >= min_t,
        "miss_probability_percent": miss,
        "risk_level": _risk(miss),
        "confidence": "insufficient" if second_n < 5 else "low",
        "probability_method": "demo data (fictional)",
        "weather_forecasts": {"first_train_arrival": None, "second_train_departure": None,
                              "effect_applied": False},
        "warnings": warnings,
        "alternatives": {
            "searched": searched, "requested": include,
            "triggered_by": (["unknown risk" if miss == "unknown" else "risk 20% or higher"] if triggered else []),
            "search_scope": "demo trains at the change station",
            "later_second_trains": ({"known_risk_options": [alt(n) for n in later],
                                     "unknown_risk_options": [], "reason": None} if searched else empty),
            "earlier_first_trains": empty,
            "reason": None if triggered else "Risk is low, so alternatives were not searched.",
        },
    }


def _resp(status, body):
    return {"statusCode": status,
            "headers": {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"},
            "body": json.dumps(body)}


def lambda_handler(event, context):
    path = (event.get("path") or "").rstrip("/") or "/"
    method = event.get("httpMethod", "GET")
    if path == "/health" and method == "GET":
        return _resp(200, {"status": "ok", "mode": "demo"})
    if path == "/tracked-trains" and method == "GET":
        return _resp(200, TRAINS)
    if path == "/check-journey" and method == "POST":
        try:
            return _resp(200, check_journey(json.loads(event.get("body") or "{}")))
        except (JourneyError, ValueError) as e:
            return _resp(422, {"detail": str(e)})
    return _resp(404, {"detail": "Not found"})
