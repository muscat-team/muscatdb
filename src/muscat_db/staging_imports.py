"""Read-only production discovery and versioned pipeline imports for persistent staging."""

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

from muscat_db import access_groups, database, jobs, photometry, product_record, ref_time, staging_access, transit_fit
from muscat_db._optimize_helper import DONE_MARKER
from muscat_db.access import NightVisibility
from muscat_db.product_visibility import ProductVisibility


SOURCE_DIR = {
    "transit_fit": "MUSCAT_STAGING_SOURCE_TIMER_DIR",
    "photometry": "MUSCAT_STAGING_SOURCE_PROSE_DIR",
    "ttv_fit": "MUSCAT_STAGING_SOURCE_TTV_DIR",
}
_DEST_DIR = {"transit_fit": "MUSCAT_TIMER_DIR", "photometry": "MUSCAT_PROSE_DIR", "ttv_fit": "MUSCAT_TTV_DIR"}


def _product_path(level, inst, date, target, run):
    root = Path(os.environ[SOURCE_DIR[level]]).resolve(strict=True)
    target_name = jobs.target_dir_name(target)
    if level == "ttv_fit":
        path = root / target_name / "_runs" / jobs.run_dir_name(run)
    else:
        if inst not in transit_fit.FIT_INSTRUMENTS or not photometry.valid_date(date):
            raise ValueError("Invalid observation")
        path = root / inst / date
        if level == "transit_fit":
            path /= target_name
        elif run:
            path = path / "_runs" / target_name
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
    try:
        config_data = yaml.safe_load(config.read_bytes())
    except yaml.YAMLError as exc:
        raise ValueError("Invalid fit configuration") from exc
    data = config_data.get("data") if isinstance(config_data, dict) else None
    if not isinstance(data, dict) or not data:
        raise ValueError("Fit has no input curves")
    paths = {Path(n) for n in ("fit.yaml", "sys.yaml")}
    for item in data.values():
        name = item.get("file") if isinstance(item, dict) else None
        if not isinstance(name, str) or Path(name).name != name or not name.lower().endswith(".csv"):
            raise ValueError("Fit refers to a light curve outside its directory")
        paths.add(Path(name))
    # Older timer summaries store t0 relative to the epoch in timer-fit.log.
    for name in (product_record.RECORD_NAME, "meta.yaml", "timer-fit.log"):
        if (source / name).exists():
            paths.add(Path(name))
    out = source / "out"
    if out.is_symlink() or not out.is_dir():
        raise ValueError("Fit has no output directory")
    if not (out / "summary.csv").is_file():
        log = source / "timer-fit.log"
        if not (out / "fit.png").is_file() or log.is_symlink() or not log.is_file():
            raise ValueError("Fit has no completed result")
        if DONE_MARKER not in jobs.tail(log):
            raise ValueError("Optimize-only fit has not finished")
    paths.update(Path("out") / p.name for p in out.iterdir() if p.is_file())
    return _stamps(source, paths)


def _stamps(source, paths):
    stamps = {}
    for rel in sorted(paths):
        s = (source / rel).lstat()
        if not stat.S_ISREG(s.st_mode):
            raise ValueError("Fit contains a linked or non-regular file")
        stamps[rel] = (s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns)
    return stamps


def _production_visibility(prod, src_db, user):
    if not access_groups.is_active(prod) or not prod.execute(
        "SELECT 1 FROM users WHERE username=?", (user,)
    ).fetchone():
        raise FileNotFoundError
    grants = access_groups.load_access_conn(prod, user)
    allowed = frozenset(g.proposal_id.upper() for g in grants.grants if g.is_proposal_only)
    denied = frozenset() if grants.is_admin else database.ScopedDenied(
        {""}, allowed, tuple(g for g in grants.grants if not g.is_proposal_only)
    )
    return grants, ProductVisibility(user, denied, NightVisibility(str(src_db), denied))


def production_input_visible(entry, user):
    """Legacy night and upload-target permissions depend on the full production catalog."""
    try:
        src_db = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
        with closing(sqlite3.connect(src_db.as_uri() + "?mode=ro", uri=True)) as prod:
            _, visibility = _production_visibility(prod, src_db, user)
            target = entry["target"]
            if entry["kind"] == "upload":
                return bool(target and visibility.nights.target_visible(target, user))
            return not visibility.nights.hidden(entry["instrument"], entry["obsdate"], target)
    except (KeyError, OSError, sqlite3.Error):
        return False


def _pin_entries(entries, depth=0):
    if entries is None or depth > 4:
        return None
    result = []
    for original in entries:
        if not isinstance(original, dict):
            return None
        entry = dict(original)
        kind = entry.get("kind")
        if kind == "upload":
            entry["staging_source"] = True
        elif kind == "product":
            pin = entry.get("pinned")
            if pin is None and entry.get("level") == "photometry" and not entry.get("run_id"):
                entry["staging_source"] = True
            else:
                if pin is None:
                    try:
                        _, path = _product_path(entry["level"], entry["instrument"], entry["obsdate"],
                                                entry["target"], entry["run_id"])
                        prior = None if (path / product_record.RECORD_NAME).is_symlink() else product_record.read_record(path)
                    except (FileNotFoundError, ValueError, KeyError):
                        prior = None
                    if prior and prior["level"] != entry["level"]:
                        prior = None
                    pin = {"maker": product_record.maker(prior or {}), "inputs": (prior or {}).get("inputs")}
                entry["pinned"] = {**pin, "inputs": _pin_entries(pin.get("inputs"), depth + 1)}
        result.append(entry)
    return result


def _source_access(src_db: Path, inst: str, date: str, target: str, user: str, *, frames=False):
    with closing(sqlite3.connect(src_db.as_uri() + "?mode=ro", uri=True)) as prod:
        prod.execute("BEGIN")
        grants, visibility = _production_visibility(prod, src_db, user)
        visible, params = grants.sql_visible()
        rows = prod.execute(
            f"SELECT * FROM summaries WHERE instrument=? AND obsdate=? AND object=? AND ({visible})",
            (inst, date, target, *params),
        )
        fields = [col[0] for col in rows.description]
        summaries = [dict(zip(fields, row)) for row in rows]
        if not summaries and inst not in ("external", "_"):
            raise FileNotFoundError
        frame_rows = []
        if frames:
            prod.row_factory = sqlite3.Row
            frame_rows = [dict(r) for r in prod.execute(
                f"SELECT * FROM frames WHERE instrument=? AND obsdate=? AND object=? AND ({visible})",
                (inst, date, target, *params),
            )]
        return summaries, visibility, frame_rows


def _authorized_record(source, visibility, level="transit_fit", legacy=None):
    if (source / product_record.RECORD_NAME).is_symlink():
        raise FileNotFoundError
    record = None if legacy is not None else product_record.read_record(source)
    if record is None:
        if legacy is None and visibility.denied:
            raise FileNotFoundError
        record = product_record.build_record(level, author=None, inputs=legacy, backfilled=True,
                                             created_at="unknown", note="Imported without a production manifest")
    if record.get("level") != level:
        raise FileNotFoundError
    record = {**record, "inputs": _pin_entries(record.get("inputs"))}
    if visibility.denied and not visibility.record_visible(record):
        raise FileNotFoundError
    return record


def _legacy_input(level, inst, date, target, run):
    if level == "photometry" and not run:
        return [{"kind": "product", "level": level, "instrument": inst, "obsdate": date,
                 "target": target, "run_id": "", "staging_source": True}]
    return None


def _files(level, source, inst, target, run):
    if level == "transit_fit":
        return _snapshot_files(source)
    if level == "ttv_fit":
        paths = {Path(p.name) for p in source.iterdir() if p.is_file()
                 and p.suffix.lower() in {".csv", ".gz", ".json", ".yaml", ".ini", ".png", ".pdf", ".txt"}}
        if not (source / "samples.csv.gz").is_file():
            raise FileNotFoundError
        inputs = source / "_input"
        if inputs.is_symlink():
            raise ValueError("Linked input directory")
        if inputs.is_dir():
            paths.update(Path("_input") / n for n in ("data.csv", "config.ini") if (inputs / n).is_file())
        return _stamps(source, paths)
    prefix = jobs.target_dir_name(target) + "_" + inst + "_"
    paths = {Path(p.name) for p in source.iterdir() if p.is_file() and p.name.startswith(prefix)
             and p.suffix.lower() in {".csv", ".png", ".gif", ".json", ".npz"}}
    if not any(p.suffix == ".csv" for p in paths):
        raise FileNotFoundError
    if run:
        paths.update(Path(n) for n in (photometry._RUN_META_NAME, product_record.RECORD_NAME)
                     if (source / n).is_file())
    return _stamps(source, paths)


def available_products(user, inst, date, target, level="transit_fit"):
    src_db = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
    _, visibility, _ = _source_access(src_db, inst, date, target, user)
    if level == "ttv_fit":
        root = Path(os.environ["MUSCAT_STAGING_SOURCE_TTV_DIR"]).resolve(strict=True)
        named = root / jobs.target_dir_name(target) / "_runs"
        names = []
    else:
        _, base = _product_path(level, inst, date, target, "")
        named = base if level == "transit_fit" else base / "_runs" / jobs.target_dir_name(target)
        names = [""]
    if named.resolve() == named and named.is_dir():
        names.extend(d.name for d in sorted(named.iterdir()) if d.is_dir() and not d.is_symlink())
    runs = []
    for run in names:
        try:
            _, directory = _product_path(level, inst, date, target, run)
            legacy = _legacy_input(level, inst, date, target, run)
            _authorized_record(directory, visibility, level, legacy)
            _files(level, directory, inst, target, run)
        except (ValueError, FileNotFoundError):
            continue
        runs.append(run)
    return runs


def _translate_timing_selection(directory, fit_runs):
    meta = directory / "meta.yaml"
    if not meta.is_file():
        return
    settings = yaml.safe_load(meta.read_bytes()) or {}
    snapshot = (settings.get("options") or {}).get("input_snapshot") or {}
    checked = snapshot.get("checked_datasets")
    if not isinstance(checked, dict):
        return
    translated = {}
    for (inst, date, target, run), local in fit_runs.items():
        # Web jobs can keep spaces in their target. Orphan fits use the directory spelling.
        compact = jobs.target_dir_name(target)
        local_key = "|".join((compact, inst, date, local))
        for spelling in {target, compact}:
            source_key = "|".join((spelling, inst, date, run))
            for key, value in checked.items():
                if key == source_key or key.startswith(source_key + "|"):
                    translated[local_key + key[len(source_key):]] = value
                elif key == "-".join((spelling, inst, date, run)):
                    translated[local_key] = value
    snapshot["checked_datasets"] = translated
    snapshot["imported_selection"] = True
    meta.write_text(yaml.safe_dump(settings))


def import_product(user, inst, date, target, run, level="transit_fit", *, fit_runs=None):
    """Publish a versioned product under the normal pipeline's staging directory."""
    root, source = _product_path(level, inst, date, target, run)
    dest_root = Path(os.environ[_DEST_DIR[level]]).resolve(strict=True)
    src_db = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
    stage_db = Path(os.environ["MUSCAT_DB_PATH"]).resolve(strict=True)
    if (root.is_relative_to(dest_root) or dest_root.is_relative_to(root)
            or src_db.samefile(stage_db)):
        raise ValueError("Production and staging paths overlap")
    target_dir = dest_root / inst / date / jobs.target_dir_name(target)
    if level == "photometry":
        target_dir = dest_root / inst / date / "_runs" / jobs.target_dir_name(target)
    elif level == "ttv_fit":
        target_dir = dest_root / jobs.target_dir_name(target) / "_runs"
    if target_dir.resolve() != target_dir:
        raise ValueError("Staging path contains a link")
    _, visibility, _ = _source_access(src_db, inst, date, target, user)
    legacy = _legacy_input(level, inst, date, target, run)
    record = _authorized_record(source, visibility, level, legacy)

    with tempfile.TemporaryDirectory(dir=dest_root) as scratch:
        copy = Path(scratch) / "fit"
        copy.mkdir()
        stamps = _files(level, source, inst, target, run)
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
        if stamps != _files(level, source, inst, target, run) or _authorized_record(copy, visibility, level, legacy) != record:
            raise ValueError("Production fit changed during import. Retry the import.")
        # A large copy may outlive a grant. Check the copied manifest again
        # against current production grants before making it discoverable.
        summaries, visibility, frame_rows = _source_access(src_db, inst, date, target, user, frames=level == "photometry")
        if _authorized_record(copy, visibility, level, legacy) != record:
            raise ValueError("Production provenance changed. Retry the import.")
        columns = [c for c in (summaries[0] if summaries else {}) if c != "id"]
        (copy / "_product.json").write_text(json.dumps(record, sort_keys=True))
        files["_product.json"] = hashlib.sha256((copy / "_product.json").read_bytes()).hexdigest()
        if fit_runs is not None and "meta.yaml" in files:
            _translate_timing_selection(copy, fit_runs)
            files["meta.yaml"] = hashlib.sha256((copy / "meta.yaml").read_bytes()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps([run, files], sort_keys=True).encode()).hexdigest()
        name = f"production-{fingerprint[:20]}"
        if level == "ttv_fit":
            name = jobs.slugify_run_name(name)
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
            if summaries:
                stage.executemany(
                    f"INSERT INTO summaries ({','.join(columns)}) VALUES ({marks})",
                    [tuple(row[c] for c in columns) for row in summaries],
                )
            if frame_rows:
                fields = [k for k in frame_rows[0] if k != "id"]
                stage.executemany("DELETE FROM frames WHERE instrument=? AND obsdate=? AND ccd=? AND filename=? AND proposal_id=?",
                                  [(r["instrument"], r["obsdate"], r["ccd"], r["filename"], r["proposal_id"]) for r in frame_rows])
                stage.executemany(f"INSERT INTO frames ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                                  [tuple(r[k] for k in fields) for r in frame_rows])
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
        if level == "transit_fit":
            transit_fit.invalidate_orphan_fits()
        database.clear_all_caches()
        return name

def observations(user, target):
    nights = staging_access.production_observations(user, target)
    if "MUSCAT_STAGING_SOURCE_TIMER_DIR" in os.environ:
        external = Path(os.environ["MUSCAT_STAGING_SOURCE_TIMER_DIR"]) / "external"
        if external.is_dir():
            for night in sorted(external.iterdir()):
                if photometry.valid_date(night.name) and (night / jobs.target_dir_name(target)).is_dir():
                    if available_products(user, "external", night.name, target):
                        nights.append({"instrument": "external", "obsdate": night.name, "object": target})
    return nights


def timing_fits(user, target):
    fits = []
    for night in observations(user, target):
        inst, date, obj = night["instrument"], night["obsdate"], night["object"]
        try:
            runs = available_products(user, inst, date, obj)
        except FileNotFoundError:
            continue
        for run in runs:
            _, source = _product_path("transit_fit", inst, date, obj, run)
            if (source / "out/summary.csv").is_file() and transit_fit._detect_run_type(source) == "full":
                fits.append((inst, date, obj, run))
    return fits


def staging_frames_available(inst, date, target, user):
    """Require all catalogued target frames to be authorized, staged and on disk."""
    where = "instrument=? AND obsdate=? AND replace(object,' ','')=? COLLATE NOCASE"
    query = f"SELECT ccd,filename,proposal_id FROM frames WHERE {where}"
    args = (inst, date, jobs.target_dir_name(target))
    try:
        src_db = Path(os.environ["MUSCAT_STAGING_SOURCE_DB"]).resolve(strict=True)
        with closing(sqlite3.connect(src_db.as_uri() + "?mode=ro", uri=True)) as prod:
            prod.execute("BEGIN")
            grants, _ = _production_visibility(prod, src_db, user)
            visible, params = grants.sql_visible()
            if prod.execute(f"SELECT 1 FROM frames WHERE {where} AND NOT ({visible}) LIMIT 1",
                            (*args, *params)).fetchone():
                return False
            expected = set(prod.execute(query, args))
        with database.get_conn(readonly=True) as stage:
            staged = set(stage.execute(query, args))
        raw = photometry.raw_data_dir(inst, date)
        return bool(expected and expected == staged and all(
            ref_time.find_frame_file(raw, Path(name).name) for _, name, _ in expected
        ))
    except (KeyError, OSError, sqlite3.Error, database.CatalogUnavailableError):
        return False


def raw_inputs_available(inst, date, target, run, user):
    if inst not in photometry.INSTRUMENTS or not photometry.valid_date(date) or not run.startswith("production-"):
        return None
    if not (photometry.run_output_dir(inst, date, target, run) / "production-import.json").is_file():
        return None
    return staging_frames_available(inst, date, target, user)
