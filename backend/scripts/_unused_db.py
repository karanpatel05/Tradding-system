"""Import first in a research script: its app imports load ``app.db.base``, which it never
uses. Give them an address that is never opened, unless the caller named a harmless one, so
a real database in the shell or in backend/.env can't stop the script (ADR-0029)."""
import os
import tempfile

from app.real_db import real_database

if not os.environ.get("DATABASE_URL") or real_database(os.environ["DATABASE_URL"]):
    os.environ["DATABASE_URL"] = (f"sqlite+aiosqlite:///{tempfile.gettempdir()}/"
                                  f"trading-script-unused-{os.getpid()}.sqlite")
