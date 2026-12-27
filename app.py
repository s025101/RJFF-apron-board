import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
CACHE_TTL_SEC = int(os.getenv("FR24_CACHE_TTL_SEC", "120"))

# 福岡空港（RJFF）周辺 bounds: "y1,y2,x1,x2" (北, 南, 西, 東)
RJFF_BOUNDS = os.getenv("RJFF_BOUNDS", "33.85,33.30,130.15,130.75")
REQUIRE_FUK_ROUTE = os.getenv("RJFF_REQUIRE_FUK_ROUTE", "0") == "1"

# IATA 3レター国内線空港コード判定用（必要に応じて追記）
DOMESTIC_IATA_CODES = {
    "AKJ", "AOJ", "ASJ", "AXT", "CTS", "FKS", "FSZ", "FUK", "GAJ", "HAC",
    "HKD", "HND", "IBR", "ISG", "ITM", "IWJ", "IWK", "IZO", "KCZ", "KIX",
    "KKJ", "KMJ", "KMQ", "KOJ", "KUH", "MMB", "MMJ", "MYJ", "MBE", "NGO",
    "NGS", "NKM", "NRT", "NTQ", "OIT", "OKA", "OKJ", "ONJ", "OSA", "SDJ",
    "SHB", "SHM", "TAK", "TKS", "TOY", "TSJ", "UBJ",
}

app = FastAPI(title="RJFF / FUK Gate Map API")
fr_api = FlightRadar24API() if FlightRadar24API is not None else None

# bounds 単位の共有キャッシュ: bounds -> (timestamp, flights_list, warning_or_None)
_bounds_cache: dict[str, tuple[float, list[Any], str | None]] = {}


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


def _fetch_flights_cached(bounds: str) -> tuple[list[Any], str | None, bool]:
    now = time.time()
    cached = _bounds_cache.get(bounds)
    if cached and (now - cached[0]) <= CACHE_TTL_SEC:
        return cached[1], cached[2], False

    if fr_api is None:
        warning = f"Import failed: {FR24_IMPORT_ERROR}"
        if cached:
            return cached[1], warning, True
        return [], warning, True

    try:
        flights = fr_api.get_flights(bounds=bounds) or []
        _bounds_cache[bounds] = (now, flights, None)
        return flights, None, False
    except Exception as e:
        warning = f"FlightRadarAPI error: {e}"
        logger.exception("get_flights failed for bounds=%s", bounds)
        if cached:
            _bounds_cache[bounds] = (cached[0], cached[1], warning)
            return cached[1], warning, True
        return [], warning, True


def _html_response(primary: str, fallback: str = "fuk-all-gates.html") -> FileResponse:
    primary_path = BASE_DIR / primary
    if primary_path.exists():
        return FileResponse(primary_path)

    fallback_path = BASE_DIR / fallback
    if fallback_path.exists():
        return FileResponse(fallback_path)

    raise HTTPException(status_code=404, detail=f"{primary} not found")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "provider": "FlightRadarAPI",
        "import_source": FR24_IMPORT_SOURCE,
        "import_error": FR24_IMPORT_ERROR,
        "bounds": RJFF_BOUNDS,
        "require_fuk_route": REQUIRE_FUK_ROUTE,
        "cache_ttl_sec": CACHE_TTL_SEC,
    }


@app.get("/")
def serve_dom() -> FileResponse:
    return _html_response("fuk-dom-gates.html")


@app.get("/intl")
def serve_intl() -> FileResponse:
    return _html_response("fuk-intl-gates.html")


@app.get("/all")
def serve_all() -> FileResponse:
    return _html_response("fuk-all-gates.html")


@app.get("/api/gates/{terminal}")
def gates_feed(terminal: str) -> JSONResponse:
    term = terminal.lower()
    if term not in ("dom", "intl"):
        raise HTTPException(status_code=400, detail="terminal must be 'dom' or 'intl'")

    flights, warning, stale = _fetch_flights_cached(RJFF_BOUNDS)

    skipped = {
        "wrong_terminal": 0,
        "alt_or_speed": 0,
        "not_fuk_route": 0,
    }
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

        nearby.append({
            "flight": getattr(f, "callsign", None) or getattr(f, "number", None) or "N/A",
            "reg": getattr(f, "registration", "") or "",
            "type": getattr(f, "aircraft_code", "") or "",
            "orig": orig,
            "dest": dest,
            "alt": alt,
            "gspeed": gspeed,
            "status": _determine_status(orig, dest, gspeed),
        })

    pool = (
        ["53", "54", "55", "56", "57", "58", "59", "47"]
        if term == "intl"
        else ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"]
    )
    assignments: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(nearby[: len(pool)]):
        gate_id = pool[idx]
        assignments[gate_id] = {
            "status": item["status"],
            "flight": item["flight"],
            "aircraft": f"{item['type']} ({item['reg']})".strip(),
            "route": f"{item['orig'] or '?'} → {item['dest'] or '?'}",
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
