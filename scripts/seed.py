"""Create two demo firms with keys and a conflict list. Run: python -m scripts.seed

Keys are printed once and stored only as hashes. Demo data is fictional.
"""
from __future__ import annotations

from app import db
from app.config import Settings
from app.workflow.rules import normalize_name

FIRMS = [
    {
        "name": "Harbour & Finch LLP (demo)",
        "areas": ["personal_injury", "employment", "family", "real_estate", "wills_estates", "business"],
        "parties": [("Northwind Logistics Inc.", "client", "M-2031"), ("Derek Olsen", "adverse", "M-1877")],
    },
    {
        "name": "Lakeside Immigration Law (demo)",
        "areas": ["immigration"],
        "parties": [("Granite Foods Ltd.", "client", "L-0412")],
    },
]


def main() -> None:
    settings = Settings.from_env()
    db.init_db(settings.database_path)
    conn = db.connect(settings.database_path)
    for firm in FIRMS:
        tenant_id = db.create_tenant(conn, firm["name"], firm["areas"])
        repo = db.Repo(conn, tenant_id)
        for name, role, ref in firm["parties"]:
            repo.add_party(name, normalize_name(name), role, ref)
        print(f"\n{firm['name']}  ({tenant_id})")
        for role in ("intake", "staff", "admin"):
            print(f"  {role:<7} {db.create_api_key(conn, tenant_id, role, label='seed')}")
    conn.close()
    print(f"\nSeeded {settings.database_path}. Store these keys now; they cannot be shown again.")


if __name__ == "__main__":
    main()
