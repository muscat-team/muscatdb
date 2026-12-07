"""Mirror production grants into persistent staging's existing access tables."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from muscat_db import access_groups, database
from muscat_db.access import _observed_ids

_REFRESH_KEY = "staging_access_refreshed_at"
MAX_AGE = 3600
# Copy only the fields used for decisions. Account settings can contain tokens.
_TABLES = {
    "groups": "name, builtin",
    "group_members": "groupname, username",
    "group_exclusions": "groupname, username",
    "group_grants": "id, groupname, proposal_id, instrument, target, date_from, date_to, target_key, target_key_version",
}


def configured() -> bool:
    return bool(os.environ.get("MUSCAT_STAGING_SOURCE_DB"))


def initialize() -> None:
    """Publish a new private staging catalog without replacing an existing file."""
    destination = Path(os.environ["MUSCAT_DB_PATH"]).absolute()
    Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as work:
        new = Path(work) / "stage.db"
        with database.get_conn(str(new)) as stage:
            database._apply_schema(stage)
            stage.execute("INSERT INTO db_meta VALUES ('persistent_staging', '1')")
            stage.commit()
        new.chmod(0o600)
        os.link(new, destination)


def mirror() -> None:
    """Read one production snapshot, then atomically replace staging grants."""
    source = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
    destination = Path(os.environ["MUSCAT_DB_PATH"]).resolve(strict=True)
    if source.samefile(destination):
        raise ValueError("Production and staging databases must be separate files")
    with closing(sqlite3.connect(destination.as_uri() + "?mode=rw", uri=True)) as stage:
        if stage.execute("SELECT value FROM db_meta WHERE key='persistent_staging'").fetchone() != ("1",):
            raise ValueError("Destination must be initialized with access init-staging")
        # Serialize refreshes before reading production. An older snapshot can
        # never overwrite one read by a competing refresh.
        stage.execute("BEGIN IMMEDIATE")
        started = time.time()
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as prod:
            prod.execute("BEGIN")
            if not access_groups.is_active(prod):
                raise ValueError("Production access groups must be initialized")
            proposal_ids = sorted(_observed_ids(prod))
            users = prod.execute("SELECT username, email, is_admin, scoped FROM users").fetchall()
            stage.execute("UPDATE users SET email=NULL, is_admin=0, scoped=1")
            stage.executemany(
                "INSERT INTO users(username, email, is_admin, scoped) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(username) DO UPDATE SET email=excluded.email, "
                "is_admin=excluded.is_admin, scoped=excluded.scoped", users,
            )
            for table, fields in _TABLES.items():
                rows = prod.execute(f"SELECT {fields} FROM {table}")
                stage.execute(f"DELETE FROM {table}")
                placeholders = ", ".join("?" for _ in rows.description)
                stage.executemany(f"INSERT INTO {table} ({fields}) VALUES ({placeholders})", rows)
        stage.executemany("INSERT OR REPLACE INTO db_meta(key, value) VALUES (?, ?)", [
            (_REFRESH_KEY, str(started)),
            ("staging_production_proposals", json.dumps(proposal_ids)),
            ("staging_access_users", json.dumps([row[0] for row in users])),
        ])
        stage.commit()


def remaining_access(user: str | None) -> float:
    """Seconds left before this mirrored identity must be revalidated."""
    if not user:
        return 0.0
    try:
        with database.get_conn(database.db_path(), readonly=True) as conn:
            meta = dict(conn.execute(
                "SELECT key, value FROM db_meta WHERE key IN (?, 'staging_access_users')", (_REFRESH_KEY,)
            ))
        age = time.time() - float(meta[_REFRESH_KEY])
        if 0 <= age < MAX_AGE and user in json.loads(meta["staging_access_users"]):
            return MAX_AGE - age
        return 0.0
    except (KeyError, TypeError, ValueError, sqlite3.Error, database.CatalogUnavailableError):
        return 0.0


def production_observations(user: str, target: str) -> list[dict]:
    """Look up nights using the identity and grants in one read-only source snapshot."""
    source = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as prod:
        prod.execute("BEGIN")
        if not access_groups.is_active(prod) or not prod.execute(
            "SELECT 1 FROM users WHERE username=?", (user,)
        ).fetchone():
            return []
        visible, params = access_groups.load_access_conn(prod, user).sql_visible()
        prod.row_factory = sqlite3.Row
        return [dict(row) for row in prod.execute(
            f"SELECT DISTINCT instrument, obsdate, object FROM summaries "
            f"WHERE object = ? COLLATE NOCASE AND ({visible}) ORDER BY obsdate DESC, instrument, object",
            (target.strip(), *params),
        )]
