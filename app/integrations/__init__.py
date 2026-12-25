from __future__ import annotations

from ..config import Settings
from .base import CRMAdapter, CRMError


def build_crm(settings: Settings) -> CRMAdapter | None:
    if settings.crm_provider == "none":
        return None
    if settings.crm_provider == "clio":
        from .clio import ClioLikeAdapter

        return ClioLikeAdapter(base_url=settings.crm_base_url, token=settings.crm_token)
    raise ValueError(f"unknown CRM_PROVIDER: {settings.crm_provider}")


__all__ = ["CRMAdapter", "CRMError", "build_crm"]
