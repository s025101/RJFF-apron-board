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
RJFF_BOUNDS = "33.63,33.54,130.42,130.49"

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
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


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

    now = time.time()
    cached = _cache.get(term)
    if cached and (now - cached[0]) <= CACHE_TTL_SEC:
        return JSONResponse(cached[1])

    warning: str | None = None
    flights: list[Any] = []

    if fr_api is None:
        warning = f"Import failed: {FR24_IMPORT_ERROR}"
    else:
        try:
            flights = fr_api.get_flights(bounds=RJFF_BOUNDS) or []
        except Exception as e:
            warning = f"FlightRadarAPI error: {e}"
            logger.exception("get_flights failed for terminal=%s", term)

    if warning is not None:
        if cached:
            fallback_payload = dict(cached[1])
            fallback_payload["warning"] = warning
            fallback_payload["stale"] = True
            return JSONResponse(fallback_payload)

        empty_payload = {
            "terminal": term,
            "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
            "raw_count": 0,
            "skipped": {"wrong_terminal": 0, "alt_or_speed": 0},
            "nearby_count": 0,
            "assignments": {},
            "nearby": [],
            "warning": warning,
            "stale": True,
        }
        return JSONResponse(empty_payload)

    skipped = {
        "wrong_terminal": 0,
        "alt_or_speed": 0,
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
            "status": "occupied" if item["gspeed"] < 15 else "arriving",
            "flight": item["flight"],
            "aircraft": f"{item['type']} ({item['reg']})".strip(),
            "route": f"{item['orig'] or '?'} → {item['dest'] or '?'}",
            "estimated": True,
        }

    payload: dict[str, Any] = {
        "terminal": term,
        "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "raw_count": len(flights),
        "skipped": skipped,
        "nearby_count": len(nearby),
        "assignments": assignments,
        "nearby": nearby,
        "stale": False,
    }
    _cache[term] = (now, payload)
    return JSONResponse(payload)
