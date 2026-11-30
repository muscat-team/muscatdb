"""Versioned imports of completed transit fits into persistent staging."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile

import yaml

from muscat_db import access_groups, database, jobs, photometry, product_record, transit_fit
from muscat_db.access import NightVisibility
from muscat_db.product_visibility import ProductVisibility


def _source_run(inst: str, date: str, target: str, run: str) -> tuple[Path, Path]:
    if inst not in transit_fit.FIT_INSTRUMENTS or not photometry.valid_date(date):
        raise ValueError("Invalid observation")
    root = Path(os.environ["MUSCAT_STAGING_SOURCE_TIMER_DIR"]).resolve(strict=True)
    path = root / inst / date / jobs.target_dir_name(target)
    if run:
        path /= jobs.run_dir_name(run)
    if path.resolve() != path or not path.is_dir():
        raise FileNotFoundError
    return root, path


def _snapshot_files(source: Path) -> dict[Path, tuple[int, int, int, int]]:
    """Only copy inputs named by timer and the selected run's output files."""
    config = source / "fit.yaml"
    if config.is_symlink() or not config.is_file():
        raise ValueError("Missing fit configuration")
    data = (yaml.safe_load(config.read_bytes()) or {}).get("data") or {}
    paths = {Path(n) for n in ("fit.yaml", "sys.yaml", "_product.json")}
    for item in data.values():
        name = item["file"]
        if Path(name).name != name or not name.lower().endswith(".csv"):
            raise ValueError("Fit refers to a light curve outside its directory")
        paths.add(Path(name))
    if not data:
        raise ValueError("Fit has no input curves")
    if (source / "meta.yaml").exists():
        paths.add(Path("meta.yaml"))
    out = source / "out"
    if out.is_symlink() or not out.is_dir() or not (out / "summary.csv").is_file():
        raise ValueError("Fit has no completed summary")
    paths.update(Path("out") / p.name for p in out.iterdir() if p.is_file())
    stamps = {}
    for rel in sorted(paths):
        s = (source / rel).lstat()
        if not stat.S_ISREG(s.st_mode):
            raise ValueError("Fit contains a linked or non-regular file")
        stamps[rel] = (s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns)
    return stamps


def _portable_inputs(entries: list | None) -> bool:
    """A staging record can resolve pinned frame provenance without upstream runs."""
    if entries is None:
        return True  # The product's maker and admins alone can open it.
    return isinstance(entries, list) and all(
        isinstance(e, dict) and (e.get("kind") in ("frames", "manual") or
            (e.get("kind") == "product" and isinstance(e.get("pinned"), dict)
             and _portable_inputs(e["pinned"].get("inputs"))))
        for e in entries
    )


def _source_access(src_db: Path, inst: str, date: str, target: str, user: str):
    with closing(sqlite3.connect(src_db.as_uri() + "?mode=ro", uri=True)) as prod:
        prod.execute("BEGIN")
        if not access_groups.is_active(prod) or not prod.execute(
            "SELECT 1 FROM users WHERE username=?", (user,)
        ).fetchone():
            raise FileNotFoundError
        grants = access_groups.load_access_conn(prod, user)
        visible, params = grants.sql_visible()
        rows = prod.execute(
            f"SELECT * FROM summaries WHERE instrument=? AND obsdate=? AND object=? AND ({visible})",
            (inst, date, target, *params),
        )
        fields = [col[0] for col in rows.description]
        summaries = [dict(zip(fields, row)) for row in rows]
        if not summaries:
            raise FileNotFoundError
        allowed = frozenset(g.proposal_id.upper() for g in grants.grants if g.is_proposal_only)
        # Only record visibility is evaluated here. A scoped viewer must
        # evaluate even a proposal absent from the current catalog.
        denied = frozenset() if grants.is_admin else database.ScopedDenied(
            {""}, allowed, tuple(g for g in grants.grants if not g.is_proposal_only)
        )
        visibility = ProductVisibility(user, denied, NightVisibility(str(src_db), denied))
        return summaries, visibility


def _authorized_record(source: Path, visibility: ProductVisibility) -> dict:
    if (source / product_record.RECORD_NAME).is_symlink():
        raise FileNotFoundError
    record = product_record.read_record(source)
    if not record or record.get("level") != "transit_fit" or not _portable_inputs(record.get("inputs")):
        raise FileNotFoundError
    if visibility.denied and not visibility.record_visible(record):
        raise FileNotFoundError
    return record


def available_fits(user: str, inst: str, date: str, target: str) -> list[str]:
    src_db = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
    _, visibility = _source_access(src_db, inst, date, target, user)
    _, base = _source_run(inst, date, target, "")
    runs = []
    for directory in [base, *sorted(base.iterdir())]:
        if directory.is_symlink() or not directory.is_dir():
            continue
        try:
            _authorized_record(directory, visibility)
        except FileNotFoundError:
            continue
        if not (directory / "out").is_symlink() and (directory / "out/summary.csv").is_file():
            runs.append("" if directory == base else directory.name)
    return runs


def import_fit(user: str, inst: str, date: str, target: str, run: str) -> str:
    """Return the staging run id. Existing imports and local edits are never overwritten."""
    root, source = _source_run(inst, date, target, run)
    dest_root = Path(os.environ["MUSCAT_TIMER_DIR"]).resolve(strict=True)
    src_db = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
    stage_db = Path(os.environ["MUSCAT_DB_PATH"]).resolve(strict=True)
    if (root.is_relative_to(dest_root) or dest_root.is_relative_to(root)
            or src_db.samefile(stage_db)):
        raise ValueError("Production and staging paths overlap")
    target_dir = dest_root / inst / date / jobs.target_dir_name(target)
    if target_dir.resolve() != target_dir:
        raise ValueError("Staging path contains a link")
    _, visibility = _source_access(src_db, inst, date, target, user)
    record = _authorized_record(source, visibility)

    with tempfile.TemporaryDirectory(dir=dest_root) as scratch:
        copy = Path(scratch) / "fit"
        copy.mkdir()
        stamps = _snapshot_files(source)
        files = {}
        for rel in stamps:
            dest = copy / rel
            dest.parent.mkdir(exist_ok=True)
            digest = hashlib.sha256()
            with (source / rel).open("rb") as reader, dest.open("wb") as writer:
                while chunk := reader.read(1024 * 1024):
                    digest.update(chunk)
                    writer.write(chunk)
            files[str(rel)] = digest.hexdigest()
        if stamps != _snapshot_files(source) or product_record.read_record(copy) != record:
            raise ValueError("Production fit changed during import. Retry the import.")
        # A large copy may outlive a grant. Check the copied manifest again
        # against current production grants before making it discoverable.
        summaries, visibility = _source_access(src_db, inst, date, target, user)
        _authorized_record(copy, visibility)
        columns = [c for c in summaries[0] if c != "id"]
        fingerprint = hashlib.sha256(json.dumps([run, files], sort_keys=True).encode()).hexdigest()
        name = f"production-{fingerprint[:20]}"
        marker = "production-import.json"
        manifest = {"run": run, "sha256": fingerprint, "files": files}
        (copy / marker).write_text(json.dumps(manifest, sort_keys=True))
        with closing(sqlite3.connect(stage_db.as_uri() + "?mode=rw", uri=True)) as stage:
            stage.execute("BEGIN IMMEDIATE")
            if stage.execute("SELECT value FROM db_meta WHERE key='persistent_staging'").fetchone() != ("1",):
                raise ValueError("Destination is not a persistent staging catalog")
            # Use the same observing configuration as the summaries rollup.
            # Retrying a revised night replaces its counts once.
            for row in summaries:
                stage.execute(
                    "DELETE FROM summaries WHERE instrument=? AND obsdate=? AND ccd=? AND object=? "
                    "AND ROUND(exptime,1) IS ROUND(?,1) AND read_mode IS ? AND telescope IS ? AND proposal_id=?",
                    tuple(row[key] for key in ("instrument", "obsdate", "ccd", "object", "exptime",
                                               "read_mode", "telescope", "proposal_id")),
                )
            marks = ",".join("?" for _ in columns)
            stage.executemany(
                f"INSERT INTO summaries ({','.join(columns)}) VALUES ({marks})",
                [tuple(row[c] for c in columns) for row in summaries],
            )
            target_dir.mkdir(parents=True, exist_ok=True)
            dest = target_dir / name
            created = False
            if dest.exists():
                if dest.is_symlink() or not (dest / marker).is_file() or json.loads((dest / marker).read_bytes()) != manifest:
                    raise ValueError("A local fit already uses the import directory")
            else:
                copy.rename(dest)
                created = True
            try:
                stage.create_aggregate("coord_repr", 2, database.CoordRepr)
                database._replace_target_rows(stage, {target})
                stage.commit()
            except BaseException:
                if created:
                    dest.rename(copy)
                raise
        database.clear_all_caches()
        return name
