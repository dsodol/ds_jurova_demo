"""Enrichment from public APIs. Always optional: a failed lookup is reported, never fatal."""
from __future__ import annotations

import re
from datetime import date

from ..config import Settings
from ..integrations.public_apis import EntityRegistry, HolidayCalendar, PublicApiError
from ..schemas import BusinessDayCheck, EntityLookup
from .rules import normalize_name

# Only names that look like organisations are sent to the registry. Names of people never are.
_ORG_HINT = re.compile(
    r"\b(inc|ltd|corp|llp|llc|lp|plc|limited|incorporated|corporation|company|co|bank|group|holdings)\b\.?",
    re.IGNORECASE)
MAX_LOOKUPS = 3
SUBDIVISIONS = {"ON": "CA-ON"}


def looks_like_organisation(name: str) -> bool:
    return bool(_ORG_HINT.search(name))


class Enrichment:
    def __init__(self, registry: EntityRegistry | None = None, calendar: HolidayCalendar | None = None):
        self.registry = registry
        self.calendar = calendar

    def entity_lookups(self, names: list[str]) -> list[EntityLookup]:
        if self.registry is None:
            return []
        lookups = []
        for name in [n for n in names if looks_like_organisation(n)][:MAX_LOOKUPS]:
            try:
                matches = self.registry.lookup(name)
            except PublicApiError as exc:
                lookups.append(EntityLookup(query=name, error=str(exc)))
                continue
            # The registry filter is a loose text match; keep records that plausibly are this party.
            wanted = set(normalize_name(name).split())
            kept = [m for m in matches if wanted <= set(normalize_name(m.legal_name).split())]
            lookups.append(EntityLookup(query=name, matches=kept))
        return lookups

    def business_day(self, day: date, jurisdiction: str) -> tuple[BusinessDayCheck | None, str | None]:
        subdivision = SUBDIVISIONS.get(jurisdiction)
        if self.calendar is None or subdivision is None:
            return None, None
        try:
            return self.calendar.check(day, subdivision), None
        except PublicApiError as exc:
            return None, str(exc)

    def stats(self) -> list[dict]:
        return [part.api.stats for part in (self.calendar, self.registry) if part is not None]


def build_enrichment(settings: Settings) -> Enrichment | None:
    if not settings.enrichment_enabled:
        return None
    return Enrichment(registry=EntityRegistry(), calendar=HolidayCalendar())
