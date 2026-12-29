import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("rjff_board")

FR24_IMPORT_SOURCE = "none"
FR24_IMPORT_ERROR: str | None = None

try:
    from FlightRadar24 import FlightRadar24API  # type: ignore[import-not-found]
    FR24_IMPORT_SOURCE = "FlightRadar24"
except ImportError as exc_primary:
    try:
        from FlightRadarAPI import FlightRadar24API  # type: ignore[import-not-found]
        FR24_IMPORT_SOURCE = "FlightRadarAPI"
    except ImportError as exc_fallback:
        FlightRadar24API = None  # type: ignore[assignment]
        FR24_IMPORT_ERROR = (
            f"FlightRadar24={exc_primary!r}; FlightRadarAPI={exc_fallback!r}"
        )

logger.info(
    "Python=%s FR24_IMPORT_SOURCE=%s FR24_IMPORT_ERROR=%s",
    sys.version.split()[0],
    FR24_IMPORT_SOURCE,
    FR24_IMPORT_ERROR,
)

BASE_DIR = Path(__file__).resolve().parent
CACHE_TTL_SEC = int(os.getenv("FR24_CACHE_TTL_SEC", "180"))
RATE_LIMIT_COOLDOWN_SEC = int(os.getenv("FR24_429_COOLDOWN_SEC", "120"))
RJFF_BOUNDS = os.getenv("RJFF_BOUNDS", "33.85,33.30,130.15,130.75")
REQUIRE_FUK_ROUTE = os.getenv("RJFF_REQUIRE_FUK_ROUTE", "0") == "1"

DESKTOP_FB_BASE_URL = os.getenv(
    "DESKTOP_FB_BASE_URL",
    "https://desktop-flightboard.onrender.com",
).rstrip("/")
FB_CACHE_TTL_SEC = int(os.getenv("FB_CACHE_TTL_SEC", "180"))

DOMESTIC_IATA_CODES = {
    "AKJ", "AOJ", "ASJ", "AXT", "CTS", "FKS", "FSZ", "FUK", "GAJ", "HAC",
    "HKD", "HND", "IBR", "ISG", "ITM", "IWJ", "IWK", "IZO", "KCZ", "KIX",
    "KKJ", "KMJ", "KMQ", "KOJ", "KUH", "MMB", "MMJ", "MYJ", "MBE", "NGO",
    "NGS", "NKM", "NRT", "NTQ", "OIT", "OKA", "OKJ", "ONJ", "OSA", "SDJ",
    "SHB", "SHM", "TAK", "TKS", "TOY", "TSJ", "UBJ",
}

DOM_GATES = [
    "1", "1L", "1R", "2", "3", "4", "5", "6", "6L", "6R", "7", "8", "9", "10",
    "11", "11L", "11R", "12", "12L", "12R", "13", "14", "15", "16", "17", "18",
    "19", "20", "21", "22", "23", "24", "25", "26", "27", "28", "29", "30",
    "31", "32", "32L", "32R", "81", "82",
]
INTL_GATES = [
    "53", "54", "55", "56", "57", "58", "59", "47",
    "48", "48L", "48R", "49", "49L", "49R",
    "50", "50L", "50R", "51", "51L", "51R",
    "52", "52L", "52R",
    "501", "502", "503", "504", "505",
]

app = FastAPI(title="RJFF / FUK Gate Map API")
fr_api = FlightRadar24API() if FlightRadar24API is not None else None

# bounds -> (timestamp, flights_list, warning_or_None, cooldown_until)
_bounds_cache: dict[str, tuple[float, list[Any], str | None, float]] = {}
_fb_departures_cache: dict[str, Any] = {"ts": 0.0, "rows": []}


def _norm_flight(code: str) -> str:
    return (code or "").replace(" ", "").strip().upper()


def _is_domestic_code(code: str) -> bool:
    c = (code or "").strip().upper()
    if not c:
        return False
    return c in DOMESTIC_IATA_CODES or c.startswith(("RJ", "RO"))


def _is_intl_flight(orig: str, dest: str) -> bool:
    o = (orig or "").strip().upper()
    d = (dest or "").strip().upper()
    if not o and not d:
        return False
    if o and not _is_domestic_code(o):
        return True
    if d and not _is_domestic_code(d):
        return True
    return False


def _determine_status(orig: str, dest: str, gspeed: int) -> str:
    if gspeed < 15:
        return "occupied"
    if orig == "FUK":
        return "departing"
    if dest == "FUK":
        return "arriving"
    return "nearby"


def _fmt_jst_hm(ts: Any) -> str | None:
    if not ts:
        return None
    try:
        jst = timezone(timedelta(hours=9))
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(jst)
        return dt.strftime("%H:%M")
    except (TypeError, ValueError, OSError):
        return None


def _fetch_flights_cached(bounds: str) -> tuple[list[Any], str | None, bool]:
    now = time.time()
    cached = _bounds_cache.get(bounds)

    if cached:
        ts, flights, prev_warn, cooldown_until = cached
        if (now - ts) <= CACHE_TTL_SEC and prev_warn is None:
            return flights, None, False
        if now < cooldown_until:
            remain = int(cooldown_until - now)
            msg = prev_warn or f"Rate limited; cooling down ({remain}s left)"
            return flights, msg, True

    if fr_api is None:
        warning = f"Import failed: {FR24_IMPORT_ERROR}"
        if cached:
            return cached[1], warning, True
        return [], warning, True

    try:
        flights = fr_api.get_flights(bounds=bounds) or []
        _bounds_cache[bounds] = (now, flights, None, 0.0)
        return flights, None, False
    except Exception as e:
        err_text = str(e)
        is_429 = "429" in err_text
        prev_flights = cached[1] if cached else []
        cooldown = (
            now + RATE_LIMIT_COOLDOWN_SEC
            if is_429
            else (now + 30 if prev_flights else now + 10)
        )
        warning = f"FlightRadarAPI error: {e}"
        logger.exception("get_flights failed for bounds=%s", bounds)
        _bounds_cache[bounds] = (
            cached[0] if cached else now,
            prev_flights,
            warning,
            cooldown,
        )
        return prev_flights, warning, True


def _fetch_desktop_fuk_departures() -> list[dict[str, Any]]:
    now = time.time()
    if (
        _fb_departures_cache["rows"]
        and (now - _fb_departures_cache["ts"]) <= FB_CACHE_TTL_SEC
    ):
        return _fb_departures_cache["rows"]

    query = urlencode({"airport": "FUK", "type": "departures"})
    url = f"{DESKTOP_FB_BASE_URL}/api/flights?{query}"

    try:
        with urlopen(url, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))

        raw_rows = (
            payload if isinstance(payload, list) else payload.get("departures", [])
        )
        rows: list[dict[str, Any]] = []

        for r in raw_rows:
            flight = str(r.get("flightNumber") or "").strip()
            dest = str(r.get("destinationSub") or "").strip().upper()
            country = str(r.get("destinationCountry") or "").strip().upper()
            is_intl = bool(country and country != "JP") or (
                bool(dest) and not _is_domestic_code(dest)
            )

            sched_ts = r.get("scheduleTime")
            est_ts = r.get("estimatedTime")
            gate = str(r.get("gate") or "").strip()

            rows.append(
                {
                    "id": r.get("id") or flight,
                    "flight": flight,
                    "flight_key": _norm_flight(flight),
                    "codeshare": r.get("codeshareNumber"),
                    "dest": dest or "?",
                    "destination_name": r.get("destination") or "",
                    "is_intl": is_intl,
                    "terminal_raw": str(r.get("terminal") or "").strip(),
                    "gate": gate or None,
                    "schedule_ts": sched_ts,
                    "estimated_ts": est_ts,
                    "std": _fmt_jst_hm(sched_ts),
                    "etd": _fmt_jst_hm(est_ts),
                    "aircraft": r.get("aircraftCode") or r.get("aircraft") or "",
                    "status_text": str(r.get("status") or "ON TIME").strip(),
                    "source": "desktop_flightboard",
                }
            )

        if rows or not _fb_departures_cache["rows"]:
            _fb_departures_cache["ts"] = now
            _fb_departures_cache["rows"] = rows
        return _fb_departures_cache["rows"]
    except Exception:
        logger.exception(
            "Failed to fetch desktop-flightboard departures from %s", url
        )
        return _fb_departures_cache["rows"]


def _html_response(*candidates: str) -> FileResponse:
    for name in candidates:
        path = BASE_DIR / name
        if path.exists():
            return FileResponse(path)
    raise HTTPException(
        status_code=404, detail=f"HTML not found: {', '.join(candidates)}"
    )


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "provider": "FlightRadarAPI",
        "desktop_fb_base_url": DESKTOP_FB_BASE_URL,
        "import_source": FR24_IMPORT_SOURCE,
        "import_error": FR24_IMPORT_ERROR,
        "bounds": RJFF_BOUNDS,
        "require_fuk_route": REQUIRE_FUK_ROUTE,
        "cache_ttl_sec": CACHE_TTL_SEC,
        "cooldown_sec": RATE_LIMIT_COOLDOWN_SEC,
    }


@app.get("/")
def serve_root() -> FileResponse:
    return _html_response("fuk-all-gates.html", "fuk-dom-gates.html")


@app.get("/intl")
def serve_intl() -> FileResponse:
    return _html_response("fuk-all-gates.html", "fuk-intl-gates.html")


@app.get("/all")
def serve_all() -> FileResponse:
    return _html_response("fuk-all-gates.html", "fuk-dom-gates.html")


@app.get("/api/gates/{terminal}")
def gates_feed(terminal: str) -> JSONResponse:
    term = terminal.lower()
    if term not in ("dom", "intl"):
        raise HTTPException(
            status_code=400, detail="terminal must be 'dom' or 'intl'"
        )

    flights, warning, stale = _fetch_flights_cached(RJFF_BOUNDS)
    schedule_rows = _fetch_desktop_fuk_departures()
    sched_by_flight = {
        r["flight_key"]: r for r in schedule_rows if r.get("flight_key")
    }

    skipped = {"wrong_terminal": 0, "alt_or_speed": 0, "not_fuk_route": 0}
    nearby: list[dict[str, Any]] = []

    for f in flights:
        try:
            alt = int(getattr(f, "altitude", 0) or 0)
        except (TypeError, ValueError):
            alt = 0
        try:
            gspeed = int(getattr(f, "ground_speed", 0) or 0)
        except (TypeError, ValueError):
            gspeed = 0

        orig = (getattr(f, "origin_airport_iata", "") or "").upper()
        dest = (getattr(f, "destination_airport_iata", "") or "").upper()

        if REQUIRE_FUK_ROUTE and (orig or dest) and "FUK" not in (orig, dest):
            skipped["not_fuk_route"] += 1
            continue

        is_intl = _is_intl_flight(orig, dest)
        if term == "intl" and not is_intl and (orig or dest):
            skipped["wrong_terminal"] += 1
            continue
        if term == "dom" and is_intl and (orig or dest):
            skipped["wrong_terminal"] += 1
            continue

        if not (alt <= 3500 or gspeed <= 60):
            skipped["alt_or_speed"] += 1
            continue

        flight_label = (
            getattr(f, "callsign", None)
            or getattr(f, "number", None)
            or "N/A"
        )
        nearby.append(
            {
                "flight": flight_label,
                "reg": getattr(f, "registration", "") or "",
                "type": getattr(f, "aircraft_code", "") or "",
                "orig": orig,
                "dest": dest,
                "alt": alt,
                "gspeed": gspeed,
                "status": _determine_status(orig, dest, gspeed),
            }
        )

    pool = INTL_GATES if term == "intl" else DOM_GATES
    assignments: dict[str, dict[str, Any]] = {}
    used_gates: set[str] = set()

    # 1. スケジュール側の gate がプールにあれば優先反映
    for r in schedule_rows:
        if (term == "intl") != bool(r.get("is_intl")):
            continue
        gate = r.get("gate")
        if gate in pool and gate not in used_gates:
            used_gates.add(gate)
            assignments[gate] = {
                "status": "departing",
                "flight": r["flight"],
                "aircraft": r.get("aircraft") or "",
                "route": f"FUK → {r['dest']}",
                "std": r.get("std"),
                "etd": r.get("etd"),
                "estimated": False,
            }

    # 2. 残りのレーダー捕捉機を空きゲートへ補完
    rem_pool = [g for g in pool if g not in used_gates]
    for idx, item in enumerate(nearby[: len(rem_pool)]):
        gate_id = rem_pool[idx]
        matched = sched_by_flight.get(_norm_flight(item["flight"]))
        assignments[gate_id] = {
            "status": item["status"],
            "flight": item["flight"],
            "aircraft": f"{item['type']} ({item['reg']})".strip(),
            "route": f"{item['orig'] or '?'} → {item['dest'] or '?'}",
            "std": matched.get("std") if matched else None,
            "etd": matched.get("etd") if matched else None,
            "alt": item["alt"],
            "gspeed": item["gspeed"],
            "estimated": True,
        }

    payload: dict[str, Any] = {
        "terminal": term,
        "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "bounds": RJFF_BOUNDS,
        "raw_count": len(flights),
        "skipped": skipped,
        "nearby_count": len(nearby),
        "assignments": assignments,
        "nearby": nearby,
        "stale": stale,
    }
    if warning:
        payload["warning"] = warning
    return JSONResponse(payload)


@app.get("/api/departures/{terminal}")
def departures_feed(terminal: str) -> JSONResponse:
    term = terminal.lower()
    if term not in ("dom", "intl"):
        raise HTTPException(
            status_code=400, detail="terminal must be 'dom' or 'intl'"
        )

    flights, warning, stale = _fetch_flights_cached(RJFF_BOUNDS)
    schedule_rows = _fetch_desktop_fuk_departures()

    radar_by_key: dict[str, dict[str, Any]] = {}
    for f in flights:
        orig = (getattr(f, "origin_airport_iata", "") or "").upper()
        dest = (getattr(f, "destination_airport_iata", "") or "").upper()
        if dest == "FUK" and orig != "FUK":
            continue
        if orig and orig != "FUK":
            continue
        label = (
            getattr(f, "callsign", None) or getattr(f, "number", None) or ""
        )
        key = _norm_flight(label)
        if not key:
            continue
        try:
            gspeed = int(getattr(f, "ground_speed", 0) or 0)
        except (TypeError, ValueError):
            gspeed = 0
        radar_by_key[key] = {
            "flight": label,
            "dest": dest or "?",
            "gspeed": gspeed,
            "status": "occupied" if gspeed < 15 else "departing",
            "aircraft": getattr(f, "aircraft_code", "") or "",
        }

    departures: list[dict[str, Any]] = []
    for r in schedule_rows:
        if (term == "intl") != bool(r.get("is_intl")):
            continue
        row = dict(r)
        radar = radar_by_key.get(r["flight_key"])
        if radar:
            row["radar_status"] = radar["status"]
            row["gspeed"] = radar["gspeed"]
            if not row.get("aircraft"):
                row["aircraft"] = radar["aircraft"]
        else:
            row["radar_status"] = None
        departures.append(row)

    return JSONResponse(
        {
            "terminal": term,
            "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
            "departures_count": len(departures),
            "departures": departures,
            "stale": stale,
            **({"warning": warning} if warning else {}),
        }
    )
