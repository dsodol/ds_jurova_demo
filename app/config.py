"""Environment-driven settings. One code path, three environments (dev, staging, prod)."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    env: str = "dev"  # dev | test | staging | prod
    database_path: str = "intakeflow.db"
    llm_provider: str = "mock"  # mock | anthropic
    anthropic_model: str = "claude-sonnet-5-6"
    max_step_attempts: int = 3
    crm_provider: str = "none"  # none | clio
    crm_base_url: str = ""
    crm_token: str = ""
    outbox_max_attempts: int = 5
    low_confidence_threshold: float = 0.6
    rate_limit_per_minute: int = 30
    agent_enabled: bool = True  # the investigator: a bounded tool-using agent before the conflict check
    llm_daily_intake_budget: int = 0  # cap on workflow runs per UTC day on a paid model (0 = no cap)
    enrichment_enabled: bool = True  # public-API lookups (Nager.Date, GLEIF)
    demo_mode: bool = False  # public demo: seeded firm, published key, built-in mock CRM
    demo_key: str = "ifk_public_demo_key"
    port: int = 8000
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if self.env == "prod" and self.llm_provider == "mock":
            raise ValueError("refusing to start: prod must not run on the mock LLM")
        if self.env == "prod" and self.demo_mode:
            raise ValueError("refusing to start: demo mode publishes an API key and must not run in prod")
        if self.crm_provider == "clio" and not self.crm_base_url:
            raise ValueError("CRM_PROVIDER=clio requires CRM_BASE_URL")
        if self.env == "prod" and self.crm_base_url and not self.crm_base_url.startswith("https://"):
            raise ValueError("refusing to start: prod CRM_BASE_URL must use https")

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        demo = e("DEMO_MODE", "0").lower() in {"1", "on", "true"}
        return cls(
            env=e("APP_ENV", "dev"),
            database_path=e("DATABASE_PATH", "intakeflow.db"),
            llm_provider=e("LLM_PROVIDER", "mock"),
            anthropic_model=e("ANTHROPIC_MODEL", "claude-sonnet-5-6"),
            max_step_attempts=int(e("MAX_STEP_ATTEMPTS", "3")),
            crm_provider=e("CRM_PROVIDER", "none"),
            crm_base_url=e("CRM_BASE_URL", ""),
            crm_token=e("CRM_TOKEN", ""),
            outbox_max_attempts=int(e("OUTBOX_MAX_ATTEMPTS", "5")),
            low_confidence_threshold=float(e("LOW_CONFIDENCE_THRESHOLD", "0.6")),
            rate_limit_per_minute=int(e("RATE_LIMIT_PER_MINUTE", "30")),
            agent_enabled=e("AGENT", "on").lower() not in {"off", "0", "false"},
            # A public demo is capped by default, so adding a model key to it cannot run up a bill.
            llm_daily_intake_budget=int(e("LLM_DAILY_INTAKE_BUDGET", "150" if demo else "0")),
            enrichment_enabled=e("ENRICHMENT", "on").lower() not in {"off", "0", "false"},
            demo_mode=demo,
            demo_key=e("DEMO_KEY", "ifk_public_demo_key"),
            port=int(e("PORT", "8000")),
            log_level=e("LOG_LEVEL", "INFO"),
        )
