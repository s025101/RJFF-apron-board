import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse

BASE_DIR = Path(__file__).resolve().parent
CACHE_TTL_SEC = int(os.getenv("FR24_CACHE_TTL_SEC", "120"))

# 福岡空港（RJFF）周辺 bounds: "y1,y2,x1,x2" (北, 南, 西, 東)
# FR24 feed.js は "北,南,西,東" 順
RJFF_BOUNDS = "33.63,33.54,130.42,130.49"
FR24_FEED_URL = "https://data-live.flightradar24.com/zones/fcgi/feed.js"
FR24_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Encoding": "gzip, deflate",
}

# IATA 3レター国内線空港コード判定用（必要に応じて追記）
DOMESTIC_IATA_CODES = {
    "AKJ", "AOJ", "ASJ", "AXT", "CTS", "FKS", "FSZ", "FUK", "GAJ", "HAC",
    "HKD", "HND", "IBR", "ISG", "ITM", "IWJ", "IWK", "IZO", "KCZ", "KIX",
    "KKJ", "KMJ", "KMQ", "KOJ", "KUH", "MMB", "MMJ", "MYJ", "MBE", "NGO",
    "NGS", "NKM", "NRT", "NTQ", "OIT", "OKA", "OKJ", "ONJ", "OSA", "SDJ",
    "SHB", "SHM", "TAK", "TKS", "TOY", "TSJ", "UBJ",
}

app = FastAPI(title="RJFF / FUK Gate Map API")
_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_raw_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])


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


def _fetch_fr24_flights() -> list[dict[str, Any]]:
    global _raw_cache
    now = time.time()
    if _raw_cache[1] and (now - _raw_cache[0]) <= CACHE_TTL_SEC:
        return _raw_cache[1]

    params = {
        "bounds": RJFF_BOUNDS,
        "faa": "1",
        "satellite": "1",
        "mlat": "1",
        "flarm": "1",
        "adsb": "1",
        "gnd": "1",
        "air": "1",
        "vehicles": "1",
        "estimated": "1",
        "maxage": "14400",
        "gliders": "0",
        "stats": "0",
    }

    try:
        resp = requests.get(FR24_FEED_URL, params=params, headers=FR24_HEADERS, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        if _raw_cache[1]:
            return _raw_cache[1]
        raise HTTPException(status_code=502, detail=f"FlightRadarAPI error: {e}")

    if not isinstance(data, dict):
        if _raw_cache[1]:
            return _raw_cache[1]
        raise HTTPException(status_code=502, detail="FlightRadarAPI error: unexpected payload type")

    flights: list[dict[str, Any]] = []
    for key, val in data.items():
        if key in ("full_count", "version", "stats") or not isinstance(val, list):
            continue
        flights.append({
            "id": key,
            "reg": val[9] if len(val) > 9 else "",
            "type": val[8] if len(val) > 8 else "",
            "alt": val[4] if len(val) > 4 else 0,
            "gspeed": val[5] if len(val) > 5 else 0,
            "orig": val[11] if len(val) > 11 else "",
            "dest": val[12] if len(val) > 12 else "",
            "flight": val[16] or val[13] or "N/A" if len(val) > 16 else (val[13] if len(val) > 13 else "N/A"),
        })

    _raw_cache = (now, flights)
    return flights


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
    return {"ok": True, "provider": "FR24-feed", "cache_ttl_sec": CACHE_TTL_SEC}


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

    cached = _cache.get(term)
    if cached and (time.time() - cached[0]) <= CACHE_TTL_SEC:
        return JSONResponse(cached[1])

    flights = _fetch_fr24_flights()

    nearby: list[dict[str, Any]] = []
    for f in flights:
        try:
            alt = int(f.get("alt") or 0)
        except (TypeError, ValueError):
            alt = 0
        try:
            gspeed = int(f.get
