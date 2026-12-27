import json
import os
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

DESKTOP_FB_BASE_URL = os.getenv(
    "DESKTOP_FB_BASE_URL",
    "https://desktop-flightboard.onrender.com",
).rstrip("/")
FB_CACHE_TTL_SEC = int(os.getenv("FB_CACHE_TTL_SEC", "180"))
_fb_departures_cache: dict[str, Any] = {"ts": 0.0, "rows": []}


def _norm_flight(code: str) -> str:
    return (code or "").replace(" ", "").strip().upper()


def _fmt_jst_hm(ts: Any) -> str | None:
    if not ts:
        return None
    try:
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(
            timezone(timedelta(hours=9))
        )
        return dt.strftime("%H:%M")
    except (TypeError, ValueError, OSError):
        return None


def _fetch_desktop_fuk_departures() -> list[dict[str, Any]]:
    now = time.time()
    if _fb_departures_cache["rows"] and (now - _fb_departures_cache["ts"]) <= FB_CACHE_TTL_SEC:
        return _fb_departures_cache["rows"]

    query = urlencode({"airport": "FUK", "type": "departures"})
    url = f"{DESKTOP_FB_BASE_URL}/api/flights?{query}"

    try:
        with urlopen(url, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))

        raw_rows = payload if isinstance(payload, list) else payload.get("departures", [])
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

            rows.append({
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
            })

        # 空配列が返ったときは既存キャッシュがあれば守る
        if rows or not _fb_departures_cache["rows"]:
            _fb_departures_cache["ts"] = now
            _fb_departures_cache["rows"] = rows
        return _fb_departures_cache["rows"]
    except Exception:
        logger.exception("Failed to fetch desktop-flightboard departures from %s", url)
        return _fb_departures_cache["rows"]
