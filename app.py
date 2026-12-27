import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse

BASE_DIR = Path(__file__).resolve().parent
FR24_TOKEN = os.getenv("FR24_API_TOKEN", "").strip()
CACHE_TTL_SEC = int(os.getenv("FR24_CACHE_TTL_SEC", "120"))
FR24_BASE = "https://fr24api.flightradar24.com/api"

# 福岡空港（RJFF）周辺バウンディングボックス（北, 南, 西, 東）
RJFF_BOUNDS = "33.63,33.54,130.42,130.49"

app = FastAPI(title="RJFF / FUK Gate Map API")

_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _get_cached(key: str) -> dict[str, Any] | None:
    entry = _cache.get(key)
    if not entry:
        return None
    ts, payload = entry
    if time.time() - ts <= CACHE_TTL_SEC:
        return payload
    return None


def _set_cached(key: str, payload: dict[str, Any]) -> None:
    _cache[key] = (time.time(), payload)


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "fr24_token_configured": bool(FR24_TOKEN),
        "cache_ttl_sec": CACHE_TTL_SEC,
    }


@app.get("/")
def serve_dom() -> FileResponse:
    target = BASE_DIR / "fuk-dom-gates.html"
    if not target.exists():
        raise HTTPException(status_code=404, detail="fuk-dom-gates.html not found")
    return FileResponse(target)


@app.get("/intl")
def serve_intl() -> FileResponse:
    target = BASE_DIR / "fuk-intl-gates.html"
    if not target.exists():
        raise HTTPException(status_code=404, detail="fuk-intl-gates.html not found")
    return FileResponse(target)


@app.get("/all")
def serve_all() -> FileResponse:
    target = BASE_DIR / "fuk-all-gates.html"
    if not target.exists():
        raise HTTPException(status_code=404, detail="fuk-all-gates.html not found")
    return FileResponse(target)


async def _fetch_fr24_positions() -> list[dict[str, Any]]:
    if not FR24_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="FR24_API_TOKEN is not set in environment variables.",
        )
    headers = {
        "Authorization": f"Bearer {FR24_TOKEN}",
        "API-Version": "v1",
        "Accept": "application/json",
    }
    params = {"bounds": RJFF_BOUNDS}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{FR24_BASE}/live/flight-positions/full",
            headers=headers,
            params=params,
        )
    if resp.status_code != 200:
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"FR24 API error: {resp.text[:300]}",
        )
    data = resp.json()
    if isinstance(data, dict):
        return data.get("data") or []
    return []


def _is_intl_flight(orig: str, dest: str) -> bool:
    domestic_prefixes = ("RJ", "RO")
    o_dom = orig.startswith(domestic_prefixes) if orig else True
    d_dom = dest.startswith(domestic_prefixes) if dest else True
    return not (o_dom and d_dom)


@app.get("/api/gates/{terminal}")
async def gates_feed(terminal: str) -> JSONResponse:
    term = terminal.lower()
    if term not in ("dom", "intl"):
        raise HTTPException(status_code=400, detail="terminal must be 'dom' or 'intl'")

    cache_key = f"gates:{term}"
    cached = _get_cached(cache_key)
    if cached:
        return JSONResponse(cached)

    flights = await _fetch_fr24_positions()

    # ※ FR24 API はスポット番号そのものを返さないため、
    # 空港周辺（低高度/地上）の便を抽出し、仮アサインまたは一覧として返す
    nearby: list[dict[str, Any]] = []
    for f in flights:
        alt = f.get("alt") or 0
        gspeed = f.get("gspeed") or 0
        orig = (f.get("orig_icao") or "").upper()
        dest = (f.get("dest_icao") or "").upper()
        is_intl = _is_intl_flight(orig, dest)
        if term == "intl" and not is_intl and orig and dest:
            continue
        if term == "dom" and is_intl and orig and dest:
            continue
        if alt <= 3500 or gspeed <= 60:
            nearby.append({
                "flight": f.get("flight") or f.get("callsign") or "N/A",
                "reg": f.get("reg") or "",
                "type": f.get("type") or "",
                "orig": orig,
                "dest": dest,
                "alt": alt,
                "gspeed": gspeed,
                "lat": f.get("lat"),
                "lon": f.get("lon"),
            })

    # 参考用の仮マッピング（実運用では自前DB/手動アサインで上書き推奨）
    pool = (
        ["53", "54", "55", "56", "57", "58", "59", "47"]
        if term == "intl"
        else ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"]
    )
    assignments: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(nearby[: len(pool)]):
        gate_id = pool[idx]
        status = "occupied" if (item["gspeed"] or 0) < 15 else "arriving"
        assignments[gate_id] = {
            "status": status,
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
    _set_cached(cache_key, payload)
    return JSONResponse(payload)
