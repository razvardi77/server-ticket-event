"""Database commands, runnable inside the container:

    python -m openapi_server.db init       # migrate to head, then seed if empty
    python -m openapi_server.db upgrade    # migrations only
    python -m openapi_server.db reset      # DROP all data and re-seed (asks first)
"""

import sys
from pathlib import Path
from typing import Optional

from alembic import command
from alembic.config import Config

from openapi_server.db import database_url, get_engine, transaction
from openapi_server.db import seed as seed_module

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def alembic_config(url: Optional[str] = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", (url or database_url()).replace("%", "%%"))
    return cfg


def upgrade(url: Optional[str] = None) -> None:
    command.upgrade(alembic_config(url), "head")


def main(argv) -> int:
    cmd = argv[1] if len(argv) > 1 else "init"
    if cmd in ("init", "upgrade"):
        upgrade()
        print("Database schema is at head.")
    if cmd == "init":
        with transaction() as session:
            seeded = seed_module.seed_if_empty(session)
        print("Seeded demo data." if seeded else "Demo data already present.")
    elif cmd == "reset":
        if input("Delete ALL data and re-seed? Type 'yes': ") != "yes":
            return 1
        seed_module.reset(get_engine())
        print("Database reset to demo data.")
    elif cmd != "upgrade":
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
