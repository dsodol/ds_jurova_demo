"""Read-only integrations with public, keyless APIs.

  Nager.Date  https://date.nager.at   public holidays by country and subdivision
  GLEIF       https://api.gleif.org   global register of legal entities (LEI records)

Both are third parties we do not control, so every call has a short timeout,
one retry, a cache, and a caller that carries on without the answer. Only
organisation names and dates are ever sent; nothing about a person leaves.
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from ..schemas import BusinessDayCheck, EntityMatch

USER_AGENT = "intakeflow/0.2 (+https://github.com/dsodol/ds_jurova_demo)"


class PublicApiError(Exception):
    pass


class PublicApiClient:
    """GET-JSON client with timeout, bounded retry, TTL cache and call statistics."""

    def __init__(self, name: str, base_url: str, client: httpx.Client | None = None, timeout: float = 4.0,
                 retries: int = 1, ttl_seconds: float = 6 * 3600, max_cache: int = 500,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.name = name
        self.base_url = base_url
        self._client = client or httpx.Client(
            base_url=base_url, timeout=timeout, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._retries = retries
        self._ttl = ttl_seconds
        self._max_cache = max_cache
        self._sleep = sleep
        self._clock = clock
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self.stats: dict[str, Any] = {"name": name, "base_url": base_url, "calls": 0, "cache_hits": 0,
                                      "errors": 0, "last_ok": None, "last_ms": None, "last_at": None,
                                      "last_error": None}

    def get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        key = (path, tuple(sorted((params or {}).items())))
        with self._lock:
            hit = self._cache.get(key)
            if hit and self._clock() - hit[0] < self._ttl:
                self.stats["cache_hits"] += 1
                return hit[1]
        error = "unknown"
        for attempt in range(self._retries + 1):
            started = time.perf_counter()
            try:
                resp = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                error = f"transport error: {type(exc).__name__}"
            else:
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        error = "response was not JSON"
                    else:
                        self._record(True, started, None)
                        with self._lock:
                            if len(self._cache) >= self._max_cache:
                                self._cache.clear()
                            self._cache[key] = (self._clock(), data)
                        return data
                else:
                    error = f"http {resp.status_code}"
                    if resp.status_code != 429 and resp.status_code < 500:
                        self._record(False, started, error)
                        break  # a 4xx will not improve on retry
            self._record(False, started, error)
            if attempt < self._retries:
                self._sleep(0.3)
        raise PublicApiError(f"{self.name}: {error}")

    def _record(self, ok: bool, started: float, error: str | None) -> None:
        with self._lock:
            self.stats["calls"] += 1
            self.stats["errors"] += 0 if ok else 1
            self.stats["last_ok"] = ok
            self.stats["last_ms"] = int((time.perf_counter() - started) * 1000)
            self.stats["last_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.stats["last_error"] = error


class HolidayCalendar:
    """Business-day checks from Nager.Date's public-holiday calendar."""

    source = "Nager.Date"

    def __init__(self, api: PublicApiClient | None = None, country: str = "CA"):
        self.api = api or PublicApiClient("Nager.Date", "https://date.nager.at")
        self.country = country

    def _holiday_name(self, day: date, subdivision: str) -> str | None:
        holidays = self.api.get_json(f"/api/v3/PublicHolidays/{day.year}/{self.country}")
        if not isinstance(holidays, list):
            raise PublicApiError("Nager.Date: unexpected response shape")
        for h in holidays:
            applies = h.get("global") or subdivision in (h.get("counties") or [])
            if h.get("date") == day.isoformat() and "Public" in (h.get("types") or []) and applies:
                return h.get("name") or h.get("localName") or "public holiday"
        return None

    def _closed_reason(self, day: date, subdivision: str) -> str | None:
        if day.weekday() >= 5:
            return day.strftime("%A")
        return self._holiday_name(day, subdivision)

    def check(self, day: date, subdivision: str) -> BusinessDayCheck:
        reason = self._closed_reason(day, subdivision)
        next_open = day
        for _ in range(14):
            if self._closed_reason(next_open, subdivision) is None:
                break
            next_open += timedelta(days=1)
        return BusinessDayCheck(date=day, is_business_day=reason is None, reason=reason,
                                next_business_day=next_open, subdivision=subdivision, source=self.source)


class EntityRegistry:
    """Legal-entity lookup in the GLEIF LEI register."""

    source = "GLEIF"

    def __init__(self, api: PublicApiClient | None = None):
        self.api = api or PublicApiClient("GLEIF", "https://api.gleif.org")

    def lookup(self, name: str, limit: int = 3) -> list[EntityMatch]:
        body = self.api.get_json("/api/v1/lei-records",
                                 {"filter[entity.legalName]": name, "page[size]": str(limit)})
        try:
            matches = []
            for record in body["data"]:
                attrs = record["attributes"]
                entity = attrs["entity"]
                address = entity.get("legalAddress") or {}
                matches.append(EntityMatch(
                    lei=attrs["lei"],
                    legal_name=entity["legalName"]["name"],
                    jurisdiction=entity.get("jurisdiction"),
                    status=entity.get("status"),
                    city=address.get("city"),
                    country=address.get("country"),
                    registration_status=(attrs.get("registration") or {}).get("status"),
                    url=f"https://search.gleif.org/#/record/{attrs['lei']}",
                ))
            return matches
        except (KeyError, TypeError) as exc:
            raise PublicApiError(f"GLEIF: unexpected response shape ({exc!r})") from exc
