"""Outbox worker. Run: python -m app.worker [--loop SECONDS]"""
from __future__ import annotations

import argparse
import json
import time

from . import db
from .config import Settings
from .integrations import build_crm
from .integrations.outbox import deliver_pending


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", type=float, default=0, help="poll every N seconds (0 = run once)")
    args = parser.parse_args()
    settings = Settings.from_env()
    crm = build_crm(settings)
    if crm is None:
        raise SystemExit("CRM_PROVIDER is 'none'; nothing to deliver")
    db.init_db(settings.database_path)
    while True:
        conn = db.connect(settings.database_path)
        try:
            print(json.dumps({"event": "outbox", **deliver_pending(conn, crm, settings.outbox_max_attempts)}))
        finally:
            conn.close()
        if not args.loop:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
