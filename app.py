import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from FlightRadarAPI import FlightRadar24API

BASE_DIR = Path(__file__).resolve().parent
CACHE_TTL_SEC = int(os.getenv("FR24_CACHE_TTL_SEC", "120"))

# 福岡空港（RJFF）周辺 bounds: "y1,y2,x1,x2" (北, 南, 西, 東)
RJFF_BOUNDS = "33.63,33.54,130.42,130.49"

app = FastAPI(title="RJFF / FUK Gate Map API")
fr_api = FlightRadar24API()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _is_intl_flight(orig: str, dest: str) -> bool:
    domestic_prefixes = ("RJ", "RO")
    o_dom = orig.startswith(domestic_prefixes) if orig else True
    d_dom = dest.startswith(domestic_prefixes) if dest else True
    return not (o_dom and d_dom)


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "provider": "FlightRadarAPI", "cache_ttl_sec": CACHE_TTL_SEC}


@app.get("/")
def serve_dom() -> FileResponse:
    return FileResponse(BASE_DIR / "fuk-dom-gates.html")


@app.get("/intl")
def serve_intl() -> FileResponse:
    return FileResponse(BASE_DIR / "fuk-intl-gates.html")


@app.get("/all")
def serve_all() -> FileResponse:
    return FileResponse(BASE_DIR / "fuk-all-gates.html")


@app.get("/api/gates/{terminal}")
def gates_feed(terminal: str) -> JSONResponse:
    term = terminal.lower()
    if term not in ("dom", "intl"):
        raise HTTPException(status_code=400, detail="terminal must be 'dom' or 'intl'")

    cached = _cache.get(term)
    if cached and (time.time() - cached[0]) <= CACHE_TTL_SEC:
        return JSONResponse(cached[1])

    try:
        flights = fr_api.get_flights(bounds=RJFF_BOUNDS) or []
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"FlightRadarAPI error: {e}")

    nearby: list[dict[str, Any]] = []
    for f in flights:
        alt = getattr(f, "altitude", 0) or 0
        gspeed = getattr(f, "ground_speed", 0) or 0
        orig = (getattr(f, "origin_airport_iata", "") or "").upper()
        dest = (getattr(f, "destination_airport_iata", "") or "").upper()
        is_intl = _is_intl_flight(orig, dest)
        if term == "intl" and not is_intl and orig and dest:
            continue
        if term == "dom" and is_intl and orig and dest:
            continue
        if alt <= 3500 or gspeed <= 60:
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

    payload = {
        "terminal": term,
        "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "nearby_count": len(nearby),
        "assignments": assignments,
        "nearby": nearby,
    }
    _cache[term] = (time.time(), payload)
    return JSONResponse(payload)
