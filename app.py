import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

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
DATA_DIR = BASE_DIR / "data"
AIRPORTS_DIR = DATA_DIR / "airports"
SHARED_DIR = DATA_DIR / "shared"

CACHE_TTL_SEC = int(os.getenv("FR24_CACHE_TTL_SEC", "180"))
RATE_LIMIT_COOLDOWN_SEC = int(os.getenv("FR24_429_COOLDOWN_SEC", "120"))
DEFAULT_AIRPORT_ICAO = os.getenv("DEFAULT_AIRPORT_ICAO", "RJFF").upper()
REQUIRE_ROUTE_MATCH = os.getenv("RJFF_REQUIRE_FUK_ROUTE", "0") == "1"

DESKTOP_FB_BASE_URL = os.getenv(
    "DESKTOP_FB_BASE_URL",
    "https://desktop-flightboard.onrender.com",
).rstrip("/")
FB_CACHE_TTL_SEC = int(os.getenv("FB_CACHE_TTL_SEC", "180"))


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


AIRLINES_2L: dict[str, str] = _load_json(SHARED_DIR / "airlines.json")
AIRPORTS_3L: dict[str, str] = _load_json(SHARED_DIR / "airports_3l.json")


def _load_airport_config(icao: str) -> dict[str, Any]:
    code = (icao or DEFAULT_AIRPORT_ICAO).strip().upper()
    path = AIRPORTS_DIR / f"{code}.json"
    if not path.exists():
        raise HTTPException(
            status_code=404, detail=f"Airport config not found: {code}"
        )
    cfg = _load_json(path)
    cfg["icao"] = code
    cfg["iata"] = str(cfg.get("iata") or "").upper()
    env_bounds = os.getenv("RJFF_BOUNDS")
    cfg["bounds"] = (
        env_bounds
        if code == "RJFF" and env_bounds
        else cfg.get("bounds", "33.85,33.30,130.15,130.75")
    )
    cfg["domestic_iata_set"] = {
        str(x).upper() for x in cfg.get("domestic_iata_codes", [])
    }
    gates_raw = cfg.get("gates")
    if not isinstance(gates_raw, dict):
        gates_raw = {"dom": [], "intl": []}
    cfg["gates"] = {
        str(k).lower(): [str(g) for g in (v or [])]
        for k, v in gates_raw.items()
    }
    return cfg


DEFAULT_AIRPORT = _load_airport_config(DEFAULT_AIRPORT_ICAO)

app = FastAPI(title="Airport Gate Map API")
if DATA_DIR.exists():
    app.mount("/data", StaticFiles(directory=str(DATA_DIR)), name="data")

fr_api = FlightRadar24API() if FlightRadar24API is not None else None

# bounds -> (timestamp, flights_list, warning_or_None, cooldown_until)
_bounds_cache: dict[str, tuple[float, list[Any], str | None, float]] = {}
_fb_departures_cache: dict[str, dict[str, Any]] = {}


def _norm_flight(code: str) -> str:
    return (code or "").replace(" ", "").strip().upper()


def _is_domestic_code(code: str, dom_iata_set: set[str]) -> bool:
    c = (code or "").strip().upper()
    if not c:
        return False
    return c in dom_iata_set or c.startswith(("RJ", "RO"))


def _is_intl_flight(orig: str, dest: str, dom_iata_set: set[str]) -> bool:
    o = (orig or "").strip().upper()
    d = (dest or "").strip().upper()
    if not o and not d:
        return False
    if o and not _is_domestic_code(o, dom_iata_set):
        return True
    if d and not _is_domestic_code(d, dom_iata_set):
        return True
    return False


def _determine_status(orig: str, dest: str, gspeed: int, airport_iata: str) -> str:
    if gspeed < 15:
        return "occupied"
    if orig == airport_iata:
        return "departing"
    if dest == airport_iata:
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


def _normalize_terminal_key(terminal_raw: str) -> str:
    s = (terminal_raw or "").strip().lower()
    if not s:
        return ""
    m = re.search(r"(\d+)", s)
    if m:
        return f"t{int(m.group(1))}"
    if "cargo" in s:
        return "cargo"
    if "intl" in s or "international" in s:
        return "intl"
    if "dom" in s or "domestic" in s:
        return "dom"
    return s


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


def _fetch_desktop_departures(airport_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    airport_iata = str(
        airport_cfg.get("desktop_fb_airport") or airport_cfg["iata"]
    ).upper()
    dom_iata_set = airport_cfg["domestic_iata_set"]
    now = time.time()
    cache = _fb_departures_cache.get(airport_iata) or {"ts": 0.0, "rows": []}

    if cache["rows"] and (now - cache["ts"]) <= FB_CACHE_TTL_SEC:
        return cache["rows"]

    query = urlencode({"airport": airport_iata, "type": "departures"})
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
                bool(dest) and not _is_domestic_code(dest, dom_iata_set)
            )

            sched_ts = r.get("scheduleTime")
            est_ts = r.get("estimatedTime")
            gate = str(r.get("gate") or "").strip()
            terminal_raw = str(r.get("terminal") or "").strip()

            rows.append(
                {
                    "id": r.get("id") or flight,
                    "flight": flight,
                    "flight_key": _norm_flight(flight),
                    "codeshare": r.get("codeshareNumber"),
                    "dest": dest or "?",
                    "destination_name": r.get("destination") or "",
                    "is_intl": is_intl,
                    "terminal_raw": terminal_raw,
                    "terminal_key": _normalize_terminal_key(terminal_raw),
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

        if rows or not cache["rows"]:
            _fb_departures_cache[airport_iata] = {"ts": now, "rows": rows}
        return _fb_departures_cache[airport_iata]["rows"]
    except Exception:
        logger.exception(
            "Failed to fetch desktop-flightboard departures from %s", url
        )
        return cache["rows"]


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
        "default_airport": DEFAULT_AIRPORT["icao"],
        "desktop_fb_base_url": DESKTOP_FB_BASE_URL,
        "import_source": FR24_IMPORT_SOURCE,
        "import_error": FR24_IMPORT_ERROR,
        "bounds": DEFAULT_AIRPORT["bounds"],
        "require_fuk_route": REQUIRE_ROUTE_MATCH,
        "cache_ttl_sec": CACHE_TTL_SEC,
        "cooldown_sec": RATE_LIMIT_COOLDOWN_SEC,
    }


@app.get("/api/airports")
def list_airports() -> dict[str, Any]:
    airports: list[dict[str, str]] = []
    if AIRPORTS_DIR.exists():
        for path in sorted(AIRPORTS_DIR.glob("*.json")):
            cfg = _load_json(path)
            icao = path.stem.upper()
            airports.append(
                {
                    "icao": icao,
                    "iata": str(cfg.get("iata") or "").upper(),
                    "name": str(cfg.get("name") or icao),
                }
            )
    if not airports:
        airports.append({"icao": "RJFF", "iata": "FUK", "name": "Fukuoka"})
    return {"airports": airports}


@app.get("/api/meta")
def meta(airport: str | None = None) -> dict[str, Any]:
    cfg = _load_airport_config(airport or DEFAULT_AIRPORT_ICAO)
    return {
        "airport": {
            "icao": cfg["icao"],
            "iata": cfg["iata"],
            "name": cfg.get("name", cfg["icao"]),
            "bounds": cfg["bounds"],
            "gates": cfg.get("gates", {"dom": [], "intl": []}),
        },
        "airlines": AIRLINES_2L,
        "airports_3l": AIRPORTS_3L,
    }


@app.get("/api/airports/{icao}")
def airport_meta(icao: str) -> dict[str, Any]:
    cfg = _load_airport_config(icao)
    return {
        "icao": cfg["icao"],
        "iata": cfg["iata"],
        "name": cfg.get("name", cfg["icao"]),
        "bounds": cfg["bounds"],
        "gates": cfg.get("gates", {"dom": [], "intl": []}),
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
def gates_feed(terminal: str, airport: str | None = None) -> JSONResponse:
    term = terminal.strip().lower()
    cfg = _load_airport_config(airport or DEFAULT_AIRPORT_ICAO)
    gates_map: dict[str, list[str]] = cfg.get("gates") or {}

    if term not in gates_map:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown terminal '{term}' for airport {cfg['icao']}",
        )

    bounds = cfg["bounds"]
    airport_iata = cfg["iata"]
    dom_iata_set = cfg["domestic_iata_set"]
    pool: list[str] = list(gates_map.get(term, []))

    flights, warning, stale = _fetch_flights_cached(bounds)
    schedule_rows = _fetch_desktop_departures(cfg)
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

        if REQUIRE_ROUTE_MATCH and (orig or dest) and airport_iata not in (orig, dest):
            skipped["not_fuk_route"] += 1
            continue

        if term in ("dom", "intl"):
            is_intl = _is_intl_flight(orig, dest, dom_iata_set)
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
                "status": _determine_status(orig, dest, gspeed, airport_iata),
            }
        )

    assignments: dict[str, dict[str, Any]] = {}
    used_gates: set[str] = set()

    for r in schedule_rows:
        if term in ("dom", "intl"):
            if (term == "intl") != bool(r.get("is_intl")):
                continue
        elif r.get("terminal_key") and r.get("terminal_key") != term:
            continue

        gate = r.get("gate")
        if gate in pool and gate not in used_gates:
            used_gates.add(gate)
            assignments[gate] = {
                "status": "departing",
                "flight": r["flight"],
                "aircraft": r.get("aircraft") or "",
                "route": f"{airport_iata} → {r['dest']}",
                "std": r.get("std"),
                "etd": r.get("etd"),
                "estimated": False,
            }

    rem_pool = [g for g in pool if g not in used_gates]
    nearby_pool = (
        nearby if term == "cargo" else [n for n in nearby if n["status"] != "occupied" or term != "cargo"]
    )
    for idx, item in enumerate(nearby_pool[: len(rem_pool)]):
        gate_id = rem_pool[idx]
        matched = sched_by_flight.get(_norm_flight(item["flight"]))
        assignments[gate_id] = {
            "status": item["status"],
            "flight": item["flight"],
            "aircraft": f"{item['type']} ({item['reg']})".strip(),
            "route": f"{item['orig'] or '?'} → {item['dest'] or '?'}",
            "std": matched.get("std") if matched else None,
            "etd": matched.get("etd") if matched else None,
            "estimated": True,
        }

    payload: dict[str, Any] = {
        "airport": cfg["icao"],
        "terminal": term,
        "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "bounds": bounds,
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
def departures_feed(terminal: str, airport: str | None = None) -> JSONResponse:
    term = terminal.strip().lower()
    cfg = _load_airport_config(airport or DEFAULT_AIRPORT_ICAO)
    gates_map: dict[str, list[str]] = cfg.get("gates") or {}
    if term not in gates_map:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown terminal '{term}' for airport {cfg['icao']}",
        )

    airport_iata = cfg["iata"]

    flights, warning, stale = _fetch_flights_cached(cfg["bounds"])
    schedule_rows = _fetch_desktop_departures(cfg)

    radar_by_key: dict[str, dict[str, Any]] = {}
    for f in flights:
        orig = (getattr(f, "origin_airport_iata", "") or "").upper()
        dest = (getattr(f, "destination_airport_iata", "") or "").upper()
        if dest == airport_iata and orig != airport_iata:
            continue
        if orig and orig != airport_iata:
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
        if term in ("dom", "intl"):
            if (term == "intl") != bool(r.get("is_intl")):
                continue
        elif r.get("terminal_key") and r.get("terminal_key") != term:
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
            "airport": cfg["icao"],
            "terminal": term,
            "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
            "departures_count": len(departures),
            "departures": departures,
            "stale": stale,
            **({"warning": warning} if warning else {}),
        }
    )
