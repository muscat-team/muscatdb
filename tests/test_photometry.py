"""Tests for the photometry module and routes.

Filesystem-touching tests build a synthetic prose output dir under a temp
``MUSCAT_PROSE_DIR`` so they don't depend on the live ``/ut2`` mount. One
optional test exercises the real example reduction when it is present.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from muscat_db import jobs, photometry as phot

# Mirrors the real example dir: TOI-6715 / muscat4 / 250512, bands gp rp ip zs.
INST = "muscat4"
DATE = "250512"
TARGET = "TOI-6715"
BANDS = ["gp", "rp", "ip", "zs"]
REAL_EXAMPLE = Path.home() / "ql" / "prose" / "muscat4" / "250512"


def _make_outputs(base: Path) -> Path:
    """Create a synthetic prose output dir and return it."""
    rdir = base / INST / DATE
    rdir.mkdir(parents=True)
    stem = f"{TARGET}_{INST}_{DATE}"
    # multi-band summary plots + archive + log
    for suf in ("_lightcurves.png", "_systematics.png", "_stacks.png", "_raw_flux.png"):
        (rdir / (stem + suf)).write_bytes(b"\x89PNG\r\n")
    (rdir / (stem + ".npz")).write_bytes(b"npz")
    (rdir / "2026-06-11T22:35:53.901155.log").write_text("log\n")
    # per-band products
    for b in BANDS:
        bstem = f"{TARGET}_{INST}_{b}_{DATE}"
        (rdir / (bstem + "_ref.png")).write_bytes(b"\x89PNG\r\n")
        (rdir / (bstem + "_apertures.png")).write_bytes(b"\x89PNG\r\n")
        (rdir / (bstem + "_cutouts.png")).write_bytes(b"\x89PNG\r\n")
        (rdir / (bstem + "_alignment.png")).write_bytes(b"\x89PNG\r\n")
        (rdir / (bstem + "_band_covariates.png")).write_bytes(b"\x89PNG\r\n")
        (rdir / (bstem + ".gif")).write_bytes(b"GIF89a")
        (rdir / (bstem + ".csv")).write_text(
            "BJD_TDB,Flux,Flux_Err\n2460807.84,1.0001,0.0019\n2460807.85,0.9998,0.0020\n"
        )
    return rdir


def _make_run_outputs(base: Path, run_id: str, *, inst: str = INST, date: str = DATE, target: str = TARGET) -> Path:
    """Create synthetic prose outputs inside a named photometry run dir."""
    rdir = base / inst / date / "_runs" / target.replace(" ", "") / run_id
    rdir.mkdir(parents=True)
    stem = f"{target}_{inst}_{date}"
    (rdir / (stem + "_lightcurves.png")).write_bytes(b"\x89PNG\r\n")
    (rdir / (stem + ".npz")).write_bytes(b"npz")
    (rdir / "_webrun_meta.json").write_text(
        '{"run_id":"' + run_id + '","run_name":"' + run_id.split("-")[-1] + '","site":"","mode":""}'
    )
    bstem = f"{target}_{inst}_gp_{date}"
    (rdir / (bstem + ".csv")).write_text("BJD_TDB,Flux\n1,1\n")
    return rdir


@pytest.fixture
def prose_dir(tmp_path, monkeypatch):
    base = tmp_path / "prose"
    base.mkdir()
    monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))

    raw_base = tmp_path / "data"
    raw_base.mkdir()
    monkeypatch.setenv("MUSCAT_DATA_DIR", str(raw_base))

    _make_outputs(base)
    return base


# ── config / paths ───────────────────────────────────────────────────────────

class TestPaths:
    def test_output_base_env_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        assert phot.output_base() == tmp_path

    def test_results_dir(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        assert phot.results_dir(INST, DATE) == tmp_path / INST / DATE

    def test_job_env_omits_core_pinning_by_default(self, monkeypatch):
        """Unset must add no override -- not assert a clean environment,
        since some hosts already set an ambient OMP_NUM_THREADS themselves."""
        monkeypatch.setattr(jobs, "_JOB_MAX_THREADS", None)
        env = phot._job_env()
        assert env.get("OMP_NUM_THREADS") == os.environ.get("OMP_NUM_THREADS")

    def test_job_env_applies_core_pinning_when_configured(self, monkeypatch):
        """Architecture issue #51, 2.4: every spawned pipeline subprocess must
        see the configured thread cap, not just jobs.core_pinning_env() in
        isolation."""
        monkeypatch.setattr(jobs, "_JOB_MAX_THREADS", 6)
        env = phot._job_env()
        assert env["OMP_NUM_THREADS"] == "6"
        assert env["MKL_NUM_THREADS"] == "6"
        assert env["OPENBLAS_NUM_THREADS"] == "6"

    def test_photometry_run_id_omits_default_sinistro_mode(self):
        assert phot.build_run_id("sinistro", "lsc", "central_2k_2x2", "default") == "lsc-default"
        assert phot.build_run_id("sinistro", "lsc", "full_frame", "default") == "lsc-full_frame-default"
        assert phot.build_run_id("muscat4", "", "", "default") == "default"

    def test_photometry_run_id_includes_telescope(self):
        assert (
            phot.build_run_id("sinistro", "lsc", "central_2k_2x2", "default", telescope="1m0-05")
            == "lsc-tel05-default"
        )
        assert (
            phot.build_run_id("sinistro", "lsc", "full_frame", "default", telescope="1m0-05")
            == "lsc-tel05-full_frame-default"
        )
        # Telescope is ignored (forced blank) for non-sinistro instruments.
        assert phot.build_run_id("muscat4", "", "", "default", telescope="1m0-05") == "default"

    def test_raw_data_dir_uses_common_root_and_instrument_subdir(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_DATA_DIR", str(tmp_path))
        assert phot.raw_data_dir(INST, DATE) == tmp_path / "MuSCAT4" / DATE

    def test_valid_date(self):
        assert phot.valid_date("250512")
        assert not phot.valid_date("2505")
        assert not phot.valid_date("abcdef")
        assert not phot.valid_date("")


# ── output discovery ─────────────────────────────────────────────────────────

class TestListOutputs:
    def test_classifies_all_products(self, prose_dir):
        out = phot.list_outputs(INST, DATE, TARGET)
        assert out["has_any"]
        assert set(out["summary"]) == {"lightcurves", "raw_flux", "covariates", "stacks"}
        assert out["summary"]["lightcurves"]["file"] == f"{TARGET}_{INST}_{DATE}_lightcurves.png"
        assert out["summary"]["lightcurves"]["version"].isdigit()
        assert out["summary"]["raw_flux"]["file"] == f"{TARGET}_{INST}_{DATE}_raw_flux.png"
        assert out["npz"] == f"{TARGET}_{INST}_{DATE}.npz"
        assert out["log"].endswith(".log")

    def test_list_outputs_reads_named_run_dir(self, prose_dir):
        _make_run_outputs(prose_dir, "default")
        out = phot.list_outputs(INST, DATE, TARGET, run_id="default")
        assert out["has_any"]
        assert out["summary"]["lightcurves"]["file"] == f"{TARGET}_{INST}_{DATE}_lightcurves.png"

    def test_list_outputs_reads_band_scoped_summary_products(self, prose_dir):
        import time
        rdir = prose_dir / INST / DATE / "_runs" / TARGET.replace(" ", "") / "subset"
        rdir.mkdir(parents=True)
        stem = f"{TARGET}_{INST}_gp_zs_{DATE}"
        (rdir / f"{TARGET}_{INST}_gp_{DATE}_lightcurves.png").write_bytes(b"\x89PNG\r\n")
        time.sleep(0.01)  # Ensure band-set file has newer mtime
        (rdir / f"{stem}_lightcurves.png").write_bytes(b"\x89PNG\r\n")
        (rdir / f"{stem}_raw_flux.png").write_bytes(b"\x89PNG\r\n")
        (rdir / f"{stem}_covariates.png").write_bytes(b"\x89PNG\r\n")
        (rdir / f"{stem}_stacks.png").write_bytes(b"\x89PNG\r\n")
        (rdir / f"{stem}.npz").write_bytes(b"npz")

        out = phot.list_outputs(INST, DATE, TARGET, run_id="subset")

        assert set(out["summary"]) == {"lightcurves", "raw_flux", "covariates", "stacks"}
        # Only the newest lightcurves file (band-set-scoped) should appear in summary_items
        assert {item["file"] for item in out["summary_items"] if item["key"] == "lightcurves"} == {
            f"{stem}_lightcurves.png",
        }
        assert out["npz"] == f"{stem}.npz"

    def test_list_photometry_runs_includes_legacy_and_named(self, prose_dir):
        _make_run_outputs(prose_dir, "default")
        runs, run_outputs = phot.list_photometry_runs(INST, DATE, TARGET)
        assert {r.run_id for r in runs} == {"", "default"}
        assert any(r.is_legacy and r.run_name == "legacy" for r in runs)
        assert None in run_outputs and "default" in run_outputs

    def test_discovers_masters_for_muscat(self, prose_dir, tmp_path):
        raw_base = tmp_path / "data"
        mdir = raw_base / "MuSCAT" / f"{DATE}_calibrated"
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / "master_flat_gp.png").write_bytes(b"\x89PNG\r\n")
        (mdir / "master_bias.png").write_bytes(b"\x89PNG\r\n")

        rdir = prose_dir / "muscat" / DATE
        rdir.mkdir(parents=True, exist_ok=True)
        stem = f"{TARGET}_muscat_{DATE}"
        (rdir / (stem + "_lightcurves.png")).write_bytes(b"\x89PNG\r\n")

        out = phot.list_outputs("muscat", DATE, TARGET)
        assert out["has_any"]
        assert out["masters"] == ["master_bias.png", "master_flat_gp.png"]


    def test_bands_ordered_and_complete(self, prose_dir):
        out = phot.list_outputs(INST, DATE, TARGET)
        assert list(out["bands"]) == BANDS  # canonical order gp, rp, ip, zs
        gp = out["bands"]["gp"]
        assert set(gp) == {"ref", "apertures", "cutouts", "alignment", "covariates", "gif", "csv"}
        assert gp["csv"]["file"] == f"{TARGET}_{INST}_gp_{DATE}.csv"

    def test_band_covariates_stay_per_band(self, prose_dir):
        # prose2 writes <target>_<inst>_<band>_<date>_band_covariates.png. The
        # band-set summary regex also matches that stem, so the file must land
        # in its band's products and never replace the multi-band summary.
        out = phot.list_outputs(INST, DATE, TARGET)
        for b in BANDS:
            assert out["bands"][b]["covariates"]["file"] == (
                f"{TARGET}_{INST}_{b}_{DATE}_band_covariates.png"
            )
        assert out["summary"]["covariates"]["file"] == f"{TARGET}_{INST}_{DATE}_systematics.png"

    def test_classifies_underscored_band_names(self, monkeypatch, tmp_path):
        # Narrow-band / Johnson filters embed underscores in the band token
        # (g_narrow, Na_D, z_s); discovery must not split them on the date.
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "muscat2" / "250424"
        rdir.mkdir(parents=True)
        for band in ("g_narrow", "Na_D", "z_s"):
            bstem = f"TOI07147.01_muscat2_{band}_250424"
            (rdir / (bstem + ".csv")).write_text("BJD_TDB,Flux\n1,1\n")
            (rdir / (bstem + "_ref.png")).write_bytes(b"\x89PNG\r\n")
        out = phot.list_outputs("muscat2", "250424", "TOI07147.01")
        assert out["has_any"]
        assert set(out["bands"]) == {"g_narrow", "Na_D", "z_s"}
        assert set(out["bands"]["Na_D"]) == {"csv", "ref"}
        assert phot.discovered_targets("muscat2", "250424") == ["TOI07147.01"]

    def test_bands_ordered_canonically_including_narrowbands(self, monkeypatch, tmp_path):
        # Bands are discovered in filename order but must be presented
        # canonically: broadband (gp, rp, ip, zs) then narrowband (g_narrow,
        # Na_D, i_narrow, z_narrow), regardless of the order they are found in.
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "muscat2" / "250424"
        rdir.mkdir(parents=True)
        # Write in a deliberately scrambled order.
        for band in ("z_narrow", "ip", "Na_D", "gp", "i_narrow", "zs", "g_narrow", "rp"):
            bstem = f"TOI-1234_muscat2_{band}_250424"
            (rdir / (bstem + ".csv")).write_text("BJD_TDB,Flux\n1,1\n")
        out = phot.list_outputs("muscat2", "250424", "TOI-1234")
        assert list(out["bands"]) == [
            "gp",
            "rp",
            "ip",
            "zs",
            "g_narrow",
            "Na_D",
            "i_narrow",
            "z_narrow",
        ]

    def test_classifies_sinistro_site_token(self, monkeypatch, tmp_path):
        # Sinistro reduced with --site embeds the site between inst and the
        # band/date: <target>_sinistro_<site>_<date> (summary) and
        # <target>_sinistro_<site>_<band>_<date> (per-band). The site token must
        # not be mistaken for a band, and summary plots/npz must still classify.
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "240101"
        rdir.mkdir(parents=True)
        sstem = "TOI-1234_sinistro_coj_240101"
        for suf in ("_lightcurves.png", "_covariates.png", "_stacks.png"):
            (rdir / (sstem + suf)).write_bytes(b"\x89PNG\r\n")
        (rdir / (sstem + ".npz")).write_bytes(b"npz")
        for band in ("R", "V", "B"):
            bstem = f"TOI-1234_sinistro_coj_{band}_240101"
            (rdir / (bstem + ".csv")).write_text("BJD_TDB,Flux\n1,1\n")
            (rdir / (bstem + "_ref.png")).write_bytes(b"\x89PNG\r\n")

        out = phot.list_outputs("sinistro", "240101", "TOI-1234")
        assert out["has_any"]
        assert set(out["summary"]) == {"lightcurves", "covariates", "stacks"}
        assert out["summary"]["lightcurves"]["file"] == f"{sstem}_lightcurves.png"
        assert out["npz"] == f"{sstem}.npz"
        # Band token is just the filter, not "<site>_<band>".
        assert set(out["bands"]) == {"R", "V", "B"}
        assert out["bands"]["R"]["csv"]["file"] == "TOI-1234_sinistro_coj_R_240101.csv"
        assert phot.discovered_targets("sinistro", "240101") == ["TOI-1234"]

    def test_sinistro_without_site_still_classifies(self, monkeypatch, tmp_path):
        # Legacy / unfiltered sinistro runs have no site token; the optional
        # site slot must not break the older naming.
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "240101"
        rdir.mkdir(parents=True)
        (rdir / "TOI-1234_sinistro_240101_lightcurves.png").write_bytes(b"\x89PNG\r\n")
        (rdir / "TOI-1234_sinistro_R_240101.csv").write_text("BJD_TDB,Flux\n1,1\n")

        out = phot.list_outputs("sinistro", "240101", "TOI-1234")
        assert set(out["summary"]) == {"lightcurves"}
        assert set(out["bands"]) == {"R"}

    def test_multi_site_detects_and_filters(self, monkeypatch, tmp_path):
        # A single sinistro date+target can hold two sites with identical bands.
        # list_outputs must surface both sites and show one at a time (not a
        # newest-wins mix). Mirrors $HOME/ql/prose/sinistro/250710.
        import os
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "250710"
        rdir.mkdir(parents=True)
        bands = ("gp", "zs")
        # Write cpt first (older), then lsc (newer) so newest-wins would pick lsc.
        for i, site in enumerate(("cpt", "lsc")):
            sstem = f"HIP67522_sinistro_{site}_250710"
            for suf in ("_lightcurves.png", "_covariates.png", "_stacks.png"):
                (rdir / (sstem + suf)).write_bytes(b"\x89PNG\r\n")
            (rdir / (sstem + ".npz")).write_bytes(b"npz")
            for b in bands:
                bstem = f"HIP67522_sinistro_{site}_{b}_250710"
                (rdir / (bstem + ".csv")).write_text("BJD_TDB,Flux\n1,1\n")
                (rdir / (bstem + "_ref.png")).write_bytes(b"\x89PNG\r\n")
            # bump mtimes so lsc (i=1) is strictly newer than cpt (i=0)
            for p in rdir.glob(f"HIP67522_sinistro_{site}_*"):
                os.utime(p, (1_000_000 + i, 1_000_000 + i))

        # Both sites detected; default view is the newest reduction (lsc).
        out = phot.list_outputs("sinistro", "250710", "HIP67522")
        assert out["sites"] == ["cpt", "lsc"]
        assert out["site"] == "lsc"
        assert out["npz"] == "HIP67522_sinistro_lsc_250710.npz"
        assert set(out["bands"]) == {"gp", "zs"}
        assert out["bands"]["gp"]["csv"]["file"] == "HIP67522_sinistro_lsc_gp_250710.csv"

        # Explicit site selection shows only that site's products.
        out_cpt = phot.list_outputs("sinistro", "250710", "HIP67522", site="cpt")
        assert out_cpt["site"] == "cpt"
        assert out_cpt["sites"] == ["cpt", "lsc"]
        assert out_cpt["npz"] == "HIP67522_sinistro_cpt_250710.npz"
        assert out_cpt["bands"]["zs"]["csv"]["file"] == "HIP67522_sinistro_cpt_zs_250710.csv"
        assert phot.discovered_targets("sinistro", "250710") == ["HIP67522"]

    def test_multi_telescope_detects_and_filters(self, monkeypatch, tmp_path):
        # A single sinistro site+date can hold products from more than one
        # physical 1m telescope (e.g. lsc has units 04, 05, 09). The telescope
        # token sits right after the site token in the filename.
        import os
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "250710"
        rdir.mkdir(parents=True)
        bands = ("gp", "zs")
        # Write tel04 first (older), then tel05 (newer) so newest-wins would
        # pick tel05 by default.
        for i, tel in enumerate(("tel04", "tel05")):
            sstem = f"HIP67522_sinistro_lsc_{tel}_250710"
            for suf in ("_lightcurves.png", "_covariates.png", "_stacks.png"):
                (rdir / (sstem + suf)).write_bytes(b"\x89PNG\r\n")
            (rdir / (sstem + ".npz")).write_bytes(b"npz")
            for b in bands:
                bstem = f"HIP67522_sinistro_lsc_{tel}_{b}_250710"
                (rdir / (bstem + ".csv")).write_text("BJD_TDB,Flux\n1,1\n")
                (rdir / (bstem + "_ref.png")).write_bytes(b"\x89PNG\r\n")
            for p in rdir.glob(f"HIP67522_sinistro_lsc_{tel}_*"):
                os.utime(p, (1_000_000 + i, 1_000_000 + i))

        out = phot.list_outputs("sinistro", "250710", "HIP67522")
        assert out["site"] == "lsc"
        assert out["telescopes"] == ["1m0-04", "1m0-05"]
        assert out["telescope"] == "1m0-05"
        assert out["npz"] == "HIP67522_sinistro_lsc_tel05_250710.npz"
        assert out["bands"]["gp"]["csv"]["file"] == "HIP67522_sinistro_lsc_tel05_gp_250710.csv"

        out_04 = phot.list_outputs("sinistro", "250710", "HIP67522", telescope="1m0-04")
        assert out_04["telescope"] == "1m0-04"
        assert out_04["npz"] == "HIP67522_sinistro_lsc_tel04_250710.npz"
        assert out_04["bands"]["zs"]["csv"]["file"] == "HIP67522_sinistro_lsc_tel04_zs_250710.csv"

    def test_telescope_without_site_still_classifies(self, monkeypatch, tmp_path):
        # A telescope token can appear without a site token (prose's --telescope
        # without --site).
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "240101"
        rdir.mkdir(parents=True)
        (rdir / "TOI-1234_sinistro_tel09_240101_lightcurves.png").write_bytes(b"\x89PNG\r\n")
        (rdir / "TOI-1234_sinistro_tel09_R_240101.csv").write_text("BJD_TDB,Flux\n1,1\n")

        out = phot.list_outputs("sinistro", "240101", "TOI-1234")
        assert out["site"] is None
        assert out["telescopes"] == ["1m0-09"]
        assert out["telescope"] == "1m0-09"
        assert set(out["summary"]) == {"lightcurves"}
        assert set(out["bands"]) == {"R"}

    def test_single_site_has_no_chips(self, monkeypatch, tmp_path):
        # One site only -> sites has a single entry so the template shows no chips.
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "250710"
        rdir.mkdir(parents=True)
        sstem = "HIP67522_sinistro_lsc_250710"
        (rdir / (sstem + "_lightcurves.png")).write_bytes(b"\x89PNG\r\n")
        (rdir / "HIP67522_sinistro_lsc_gp_250710.csv").write_text("BJD_TDB,Flux\n1,1\n")
        out = phot.list_outputs("sinistro", "250710", "HIP67522")
        assert out["sites"] == ["lsc"]
        assert set(out["bands"]) == {"gp"}

    def test_multi_mode_detects_and_filters(self, monkeypatch, tmp_path):
        # prose appends ``_full`` for full_frame; central_2k_2x2 has no token.
        # Both modes on one site+date must surface as two modes and filter
        # independently without mistaking ``_full`` for a band/suffix.
        import os
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "250710"
        rdir.mkdir(parents=True)
        # token "" -> central_2k_2x2 (older); "_full" -> full_frame (newer)
        for i, token in enumerate(("", "_full")):
            sstem = f"HIP67522_sinistro_lsc_250710{token}"
            bstem = f"HIP67522_sinistro_lsc_gp_250710{token}"
            files = [
                rdir / (sstem + "_lightcurves.png"),
                rdir / (sstem + ".npz"),
                rdir / (bstem + ".csv"),
                rdir / (bstem + "_ref.png"),
            ]
            for f in files:
                f.write_bytes(b"x")
                os.utime(f, (1_000_000 + i, 1_000_000 + i))  # _full (i=1) newest

        # Both modes detected; default view is the newest reduction (full_frame).
        out = phot.list_outputs("sinistro", "250710", "HIP67522")
        assert out["modes"] == ["central_2k_2x2", "full_frame"]
        assert out["mode"] == "full_frame"
        assert out["npz"] == "HIP67522_sinistro_lsc_250710_full.npz"
        assert out["bands"]["gp"]["csv"]["file"] == "HIP67522_sinistro_lsc_gp_250710_full.csv"
        assert out["bands"]["gp"]["csv"]["file"].count("full") == 1

        # Explicit mode selection shows only that mode's products.
        out_2x2 = phot.list_outputs("sinistro", "250710", "HIP67522", mode="central_2k_2x2")
        assert out_2x2["mode"] == "central_2k_2x2"
        assert out_2x2["npz"] == "HIP67522_sinistro_lsc_250710.npz"
        assert out_2x2["bands"]["gp"]["csv"]["file"] == "HIP67522_sinistro_lsc_gp_250710.csv"
        # central_2k_2x2 must not pick up the _full products.
        assert "full" not in out_2x2["bands"]["gp"]["csv"]["file"]

    def test_single_mode_has_no_chips(self, monkeypatch, tmp_path):
        # Only 2x2 present -> modes has one entry so the template shows no chips.
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "250710"
        rdir.mkdir(parents=True)
        (rdir / "HIP67522_sinistro_lsc_250710_lightcurves.png").write_bytes(b"\x89PNG\r\n")
        (rdir / "HIP67522_sinistro_lsc_gp_250710.csv").write_text("BJD_TDB,Flux\n1,1\n")
        out = phot.list_outputs("sinistro", "250710", "HIP67522")
        assert out["modes"] == ["central_2k_2x2"]
        assert set(out["bands"]) == {"gp"}

    def test_classifies_ref_header(self, prose_dir):
        # prose writes the reference frame header as a <stem>_ref_header.txt
        # sidecar; it is discovered for the "view ref header" link.
        rdir = prose_dir / INST / DATE
        (rdir / f"{TARGET}_{INST}_{DATE}_ref_header.txt").write_text("SIMPLE = T\nEXPTIME = 30.0\n")
        out = phot.list_outputs(INST, DATE, TARGET)
        assert out["ref_header"] == f"{TARGET}_{INST}_{DATE}_ref_header.txt"

    def test_classifies_ref_selection(self, prose_dir):
        # --ref_select quality writes a <stem>_ref_selection.txt audit sidecar;
        # it is discovered for the "view ref selection" link.
        rdir = prose_dir / INST / DATE
        (rdir / f"{TARGET}_{INST}_{DATE}_ref_selection.txt").write_text("method: quality\n")
        out = phot.list_outputs(INST, DATE, TARGET)
        assert out["ref_selection"] == f"{TARGET}_{INST}_{DATE}_ref_selection.txt"

    def test_ref_header_follows_selected_site(self, monkeypatch, tmp_path):
        # The ref header is per-reduction, so it must track the selected site.
        base = tmp_path / "prose"
        base.mkdir()
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))
        rdir = base / "sinistro" / "250710"
        rdir.mkdir(parents=True)
        for site in ("cpt", "lsc"):
            stem = f"HIP67522_sinistro_{site}_250710"
            (rdir / (stem + "_ref_header.txt")).write_text(f"SITEID = {site}\n")
            (rdir / f"HIP67522_sinistro_{site}_gp_250710.csv").write_text("BJD_TDB,Flux\n1,1\n")
        assert phot.list_outputs("sinistro", "250710", "HIP67522", site="cpt")["ref_header"] \
            == "HIP67522_sinistro_cpt_250710_ref_header.txt"
        assert phot.list_outputs("sinistro", "250710", "HIP67522", site="lsc")["ref_header"] \
            == "HIP67522_sinistro_lsc_250710_ref_header.txt"

    def test_missing_dir_returns_empty(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        out = phot.list_outputs(INST, "999999", TARGET)
        assert out["has_any"] is False
        assert out["bands"] == {}

    def test_does_not_match_other_target(self, prose_dir):
        out = phot.list_outputs(INST, DATE, "TOI-9999")
        assert out["has_any"] is False

    def test_discovered_targets(self, prose_dir):
        assert phot.discovered_targets(INST, DATE) == [TARGET]

    def test_output_dates(self, prose_dir):
        assert phot.output_dates(INST) == [DATE]

    def test_csv_preview(self, prose_dir):
        csv_path = prose_dir / INST / DATE / f"{TARGET}_{INST}_gp_{DATE}.csv"
        headers, rows = phot.csv_preview(csv_path, n=8)
        assert headers == ["BJD_TDB", "Flux", "Flux_Err"]
        assert len(rows) == 2
        assert rows[0][1] == "1.0001"

    def test_lightcurve_time_range_spans_all_band_csvs(self, tmp_path):
        a = tmp_path / "a.csv"
        b = tmp_path / "b.csv"
        a.write_text("BJD_TDB,Flux\n2460807.80,1\n2460807.90,1\n")
        b.write_text("Flux,BJD_TDB\n1,2460807.75\n1,nan\n1,\n1,2460807.85\n")
        assert phot.lightcurve_time_range([a, b]) == (2460807.75, 2460807.90)

    def test_lightcurve_time_range_none_without_usable_times(self, tmp_path):
        no_col = tmp_path / "no_col.csv"
        no_col.write_text("Flux,Err\n1,0.1\n")
        single = tmp_path / "single.csv"
        single.write_text("BJD_TDB,Flux\n2460807.80,1\n")
        assert phot.lightcurve_time_range([no_col]) is None
        # a zero-width span has nothing to drag across
        assert phot.lightcurve_time_range([single]) is None
        assert phot.lightcurve_time_range([tmp_path / "missing.csv"]) is None
        assert phot.lightcurve_time_range([]) is None

    def test_get_photometry_status_none(self, prose_dir):
        status = phot.get_photometry_status(INST, DATE, "UnknownTarget")
        assert status == "none"

    def test_get_photometry_status_full_from_csv(self, prose_dir):
        rdir = prose_dir / INST / DATE
        bstem = f"{TARGET}_{INST}_gp_{DATE}"
        (rdir / (bstem + ".csv")).write_text(
            "BJD_TDB,Flux,Flux_Err\n" + "\n".join("2460807.84,1.0001,0.0019" for _ in range(20))
        )
        status = phot.get_photometry_status(INST, DATE, TARGET)
        assert status == "full"

    def test_get_photometry_status_test_run(self, prose_dir):
        rdir = prose_dir / INST / DATE
        for lf in rdir.glob("*.log"):
            lf.unlink()
        (rdir / "run.log").write_text(f"Running reduction for {TARGET}\n--test_run option enabled\n")
        status = phot.get_photometry_status(INST, DATE, TARGET)
        assert status == "test"

    def test_get_photometry_status_detects_run_scoped_only(self, prose_dir):
        """Regression: photometry written *only* to a
        ``_runs/<target>/<run_id>/`` subdir (no legacy dir) must still be
        detected. Aggregating only the legacy dir made the Targets/target pages
        report 'none' for every modern run-scoped reduction."""
        target = "RUN-ONLY"  # not seeded in the legacy dir by the fixture
        rdir = _make_run_outputs(prose_dir, "default", target=target)
        bstem = f"{target}_{INST}_gp_{DATE}"
        (rdir / (bstem + ".csv")).write_text(
            "BJD_TDB,Flux,Flux_Err\n" + "\n".join("2460807.84,1.0001,0.0019" for _ in range(20))
        )
        assert phot.get_photometry_status(INST, DATE, target) == "full"

    def test_get_photometry_status_full_wins_across_runs(self, prose_dir):
        """A full run anywhere makes the target full even if another run is only a
        stub, and the result is not clobbered by run iteration order."""
        target = "MULTI-RUN"
        # A stub run (short CSV, no full log) plus a full run (long CSV).
        stub = _make_run_outputs(prose_dir, "stub", target=target)
        (stub / "run.log").write_text("--test_run option enabled\n")
        full = _make_run_outputs(prose_dir, "full", target=target)
        bstem = f"{target}_{INST}_gp_{DATE}"
        (full / (bstem + ".csv")).write_text(
            "BJD_TDB,Flux,Flux_Err\n" + "\n".join("2460807.84,1.0001,0.0019" for _ in range(20))
        )
        assert phot.get_photometry_status(INST, DATE, target) == "full"


# ── safe file serving ────────────────────────────────────────────────────────

class TestSafeArtifactPath:
    def test_valid_file(self, prose_dir):
        name = f"{TARGET}_{INST}_{DATE}_lightcurves.png"
        p = phot.safe_artifact_path(INST, DATE, name)
        assert p is not None and p.is_file()

    def test_rejects_traversal(self, prose_dir):
        assert phot.safe_artifact_path(INST, DATE, "../../etc/passwd") is None
        assert phot.safe_artifact_path(INST, DATE, "..") is None

    def test_rejects_slash(self, prose_dir):
        assert phot.safe_artifact_path(INST, DATE, "sub/file.png") is None

    def test_rejects_bad_extension(self, prose_dir):
        (prose_dir / INST / DATE / "evil.sh").write_text("#!/bin/sh\n")
        assert phot.safe_artifact_path(INST, DATE, "evil.sh") is None

    def test_rejects_bad_instrument(self, prose_dir):
        name = f"{TARGET}_{INST}_{DATE}_stacks.png"
        assert phot.safe_artifact_path("nope", DATE, name) is None

    def test_rejects_bad_date(self, prose_dir):
        assert phot.safe_artifact_path(INST, "bad", "x.png") is None

    def test_missing_file_returns_none(self, prose_dir):
        assert phot.safe_artifact_path(INST, DATE, "absent.png") is None


# ── command building ─────────────────────────────────────────────────────────

class TestCommand:
    def test_test_run_command(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        monkeypatch.delenv("MUSCAT_PROSE_PYTHON", raising=False)
        cmd = phot.build_command(INST, DATE, TARGET, test_run=True)
        assert "--test_run" in cmd
        assert "--overwrite" in cmd
        # Invocation prefix (console script vs. `-m`) is covered precisely by
        # TestCommand.test_conda_env_python_used_by_default below; this test
        # only cares about the argument list.
        i = cmd.index("--target_name")
        assert cmd[i + 1] == TARGET
        j = cmd.index("--results_dir")
        assert cmd[j + 1] == str(tmp_path / INST / DATE)

    def test_explicit_python_used(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        monkeypatch.setenv("MUSCAT_PROSE_PYTHON", "/opt/env/bin/python")
        cmd = phot.build_command(INST, DATE, TARGET)
        assert cmd[0] == "/opt/env/bin/python"
        assert "uv" not in cmd

    def test_conda_env_python_used_by_default(self, monkeypatch, tmp_path):
        # Fabricate a conda install with an env named "prose".
        base = tmp_path / "miniconda3"
        envpy = base / "envs" / "prose" / "bin" / "python"
        envpy.parent.mkdir(parents=True)
        envpy.write_text("")
        envpy.chmod(0o755)
        monkeypatch.delenv("MUSCAT_PROSE_PYTHON", raising=False)
        monkeypatch.setenv("CONDA_EXE", str(base / "bin" / "conda"))
        monkeypatch.setenv("MUSCAT_PROSE_CONDA_ENV", "prose")
        cmd = phot.build_command(INST, DATE, TARGET)
        assert cmd[0] == str(envpy)
        assert cmd[1:3] == ["-m", "prose.scripts.run_photometry"]
        assert "uv" not in cmd

    def test_console_script_preferred_over_module_invocation(self, monkeypatch, tmp_path):
        # A conda env with the `photometry` console script installed (prose2's
        # `[project.scripts]` entry point) must be used directly, so a pinned
        # non-editable install (#101) governs what runs instead of `-m`
        # re-deriving the module path.
        base = tmp_path / "miniconda3"
        env_bin = base / "envs" / "prose" / "bin"
        env_bin.mkdir(parents=True)
        envpy = env_bin / "python"
        envpy.write_text("")
        envpy.chmod(0o755)
        photometry_bin = env_bin / "photometry"
        photometry_bin.write_text("")
        photometry_bin.chmod(0o755)
        monkeypatch.delenv("MUSCAT_PROSE_PYTHON", raising=False)
        monkeypatch.setenv("CONDA_EXE", str(base / "bin" / "conda"))
        monkeypatch.setenv("MUSCAT_PROSE_CONDA_ENV", "prose")
        cmd = phot.build_command(INST, DATE, TARGET)
        assert cmd[0] == str(photometry_bin)
        assert "-m" not in cmd
        assert "uv" not in cmd

    def test_command_str_full_run_has_no_test_run(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        s = phot.command_str(INST, DATE, TARGET, test_run=False)
        assert "--test_run" not in s
        assert "--target_name TOI-6715" in s


class TestRunOptions:
    def test_defaults_emit_minimal_command(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET, {}, test_run=False)
        # default numerics are NOT echoed
        for flag in ("--gif_stride", "--max_num_stars", "--cutout_size",
                     "--display_stack_nframes",
                     "--ccd_trim", "--edge_margin", "--bin_size_minutes", "--ref_band",
                     "--ref_select", "--ref_select_top_k",
                     "--aper_radii", "--no_gif", "--use_barycorrpy"):
            assert flag not in cmd
        assert "--avoid_nearby_star" in cmd
        assert cmd[cmd.index("--bands") + 1:cmd.index("--bands") + 5] == BANDS

    def test_options_are_passed_through(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        opts = {
            "bands": ["gp", "rp"],
            "ref_band": "gp",
            "refid": "3",
            "ref_select": "quality",
            "ref_select_top_k": "3",
            "aper_radii": "10,20,2",
            "annulus": "25,40",
            "aper_unit": "fwhm",
            "max_num_stars": "6",
            "min_star_separation": "12",
            "ccd_trim": "5,5",
            "edge_margin": "20",
            "make_gif": False,
            "use_barycorrpy": True,
            "gif_stride": "50",
            "nan_imputation_method": "median",
        }
        cmd = phot.build_command(INST, DATE, TARGET, opts, test_run=False)
        s = " ".join(cmd)
        assert cmd[cmd.index("--bands") + 1:cmd.index("--bands") + 3] == ["gp", "rp"]
        assert "--ref_band gp" in s
        assert "--refid 3" in s
        assert "--ref_select quality" in s
        assert "--ref_select_top_k 3" in s
        assert "--aper_radii 10,20,2" in s
        assert "--annulus 25,40" in s
        assert "--aper_unit fwhm" in s
        assert "--max_num_stars 6" in s
        assert "--ccd_trim 5,5" in s
        assert "--edge_margin 20" in s
        assert "--gif" not in cmd
        assert "--use_barycorrpy" in cmd
        assert "--gif_stride 50" in s
        assert "--nan-imputation-method median" in s

    def test_display_stack_nframes_emitted_only_when_changed(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        # changed from the default -> emitted (string from the GUI is coerced)
        cmd = phot.build_command(
            INST, DATE, TARGET, {"display_stack_nframes": "30"}, test_run=False
        )
        assert "--display_stack_nframes 30" in " ".join(cmd)
        # single-frame request (1) is a change from the default and is emitted
        cmd_one = phot.build_command(
            INST, DATE, TARGET, {"display_stack_nframes": "1"}, test_run=False
        )
        assert "--display_stack_nframes 1" in " ".join(cmd_one)
        # default value and blank are both omitted (pipeline keeps its default)
        default = str(phot.RUN_DEFAULTS["display_stack_nframes"])
        cmd_def = phot.build_command(
            INST, DATE, TARGET, {"display_stack_nframes": default}, test_run=False
        )
        assert "--display_stack_nframes" not in cmd_def
        cmd_blank = phot.build_command(
            INST, DATE, TARGET, {"display_stack_nframes": ""}, test_run=False
        )
        assert "--display_stack_nframes" not in cmd_blank

    def test_sig_flux_and_poly_deg_emitted_only_when_changed(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        # disabled by default -> nothing emitted
        cmd = phot.build_command(INST, DATE, TARGET, {}, test_run=False)
        assert "--sig_flux" not in cmd and "--flux_poly_deg" not in cmd
        # enabling flux clipping emits both sigma and the default degree
        cmd = phot.build_command(
            INST, DATE, TARGET, {"sig_flux": "5.0"}, test_run=False
        )
        assert "--sig_flux 5.0" in " ".join(cmd)
        assert "--flux_poly_deg" not in cmd
        # a non-default degree is emitted
        cmd = phot.build_command(
            INST, DATE, TARGET,
            {"sig_flux": "5.0", "flux_poly_deg": "3"},
            test_run=False,
        )
        assert "--sig_flux 5.0" in " ".join(cmd)
        assert "--flux_poly_deg 3" in " ".join(cmd)
        # explicit default degree is omitted (pipeline keeps its default)
        cmd = phot.build_command(
            INST, DATE, TARGET,
            {"sig_flux": "5.0", "flux_poly_deg": str(phot.RUN_DEFAULTS["flux_poly_deg"])},
            test_run=False,
        )
        assert "--flux_poly_deg" not in cmd

    def test_normalize_run_options_accepts_sig_flux(self):
        o = phot.normalize_run_options({"sig_flux": "5.0", "flux_poly_deg": "3"})
        assert o["sig_flux"] == 5.0
        assert o["flux_poly_deg"] == 3
        o = phot.normalize_run_options({})
        assert o["sig_flux"] is None
        assert o["flux_poly_deg"] == 2

    def test_validate_run_options_rejects_negative_poly_deg(self):
        base = phot.normalize_run_options({"bands": ["gp"]})
        assert phot.validate_run_options({**base, "flux_poly_deg": -1}) is not None
        assert phot.validate_run_options({**base, "flux_poly_deg": "abc"}) is not None
        assert phot.validate_run_options({**base, "flux_poly_deg": 2}) is None

    def test_ref_select_quality_default_top_k_not_echoed(self, monkeypatch, tmp_path):
        # ref_select_top_k left at the RUN_DEFAULTS value should not be echoed
        # even when ref_select=quality is (mirrors the numeric-override-only-
        # when-changed convention used elsewhere in build_command).
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST, DATE, TARGET,
            {"ref_select": "quality", "ref_select_top_k": phot.RUN_DEFAULTS["ref_select_top_k"]},
            test_run=False,
        )
        assert "--ref_select quality" in " ".join(cmd)
        assert "--ref_select_top_k" not in cmd

    def test_ref_select_position_never_echoed_even_with_custom_top_k(self, monkeypatch, tmp_path):
        # ref_select=position (default strategy) should never emit either flag,
        # even if ref_select_top_k was changed -- top_k is meaningless without
        # quality mode.
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST, DATE, TARGET, {"ref_select": "position", "ref_select_top_k": "9"}, test_run=False
        )
        assert "--ref_select" not in cmd
        assert "--ref_select_top_k" not in cmd

    def test_edge_margin_zero_is_emitted_to_disable(self, monkeypatch, tmp_path):
        # 0 is a meaningful value (disable edge exclusion), distinct from the
        # blank auto default, so it must be passed through explicitly.
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET, {"edge_margin": "0"}, test_run=False)
        assert "--edge_margin 0" in " ".join(cmd)

    def test_plot_gaia_sources_default_on(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        # checked by default -> emit the flag
        cmd = phot.build_command(INST, DATE, TARGET, {})
        assert "--plot_gaia_sources" in cmd
        # unchecked -> no flag emitted (pipeline default is False)
        cmd = phot.build_command(INST, DATE, TARGET, {"plot_gaia_sources": False})
        assert "--plot_gaia_sources" not in cmd

    def test_avoid_comparison_ids_passed_through(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET,
                                 {"avoid_comparison_ids": "5,7,12"}, test_run=False)
        s = " ".join(cmd)
        assert "--avoid_cids" in s
        assert " --avoid_cids 5 7 12" in s or "--avoid_cids 5 7 12 " in s

    def test_empty_avoid_comparison_ids_emits_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET,
                                 {"avoid_comparison_ids": ""}, test_run=False)
        assert "--avoid_cids" not in cmd

    def test_exclude_after_jd_passed_through(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET,
                                 {"exclude_after_jd": "2460423.10,2460423.60"}, test_run=False)
        s = " ".join(cmd)
        assert "--exclude_after_jd 2460423.10 2460423.60" in s

    def test_exclude_before_jd_passed_through(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET,
                                 {"exclude_before_jd": "2460423.20"}, test_run=False)
        s = " ".join(cmd)
        assert "--exclude_before_jd 2460423.20" in s

    def test_empty_exclude_jd_emits_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET,
                                 {"exclude_after_jd": "", "exclude_before_jd": ""}, test_run=False)
        assert "--exclude_after_jd" not in cmd
        assert "--exclude_before_jd" not in cmd

    def test_avoid_nearby_star_blank_uses_auto_flag(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST,
            DATE,
            TARGET,
            {"avoid_nearby_star_mode": "auto", "avoid_nearby_star": ""},
            test_run=False,
        )
        idx = cmd.index("--avoid_nearby_star")
        assert idx == len(cmd) - 1 or cmd[idx + 1].startswith("--")

    def test_avoid_nearby_star_custom_arcsec_is_emitted(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST,
            DATE,
            TARGET,
            {"avoid_nearby_star_mode": "custom", "avoid_nearby_star": "4.5"},
            test_run=False,
        )
        assert "--avoid_nearby_star 4.5" in " ".join(cmd)

    def test_avoid_nearby_star_off_emits_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST,
            DATE,
            TARGET,
            {"avoid_nearby_star_mode": "off", "avoid_nearby_star": "4.5"},
            test_run=False,
        )
        assert "--avoid_nearby_star" not in cmd

    def test_avoid_nearby_star_legacy_checkbox_migrates_to_auto(self):
        opts = phot.normalize_run_options({"bands": ["gp"], "avoid_nearby_stars": True, "avoid_nearby_star": ""})
        assert opts["avoid_nearby_star_mode"] == "auto"

    def test_avoid_nearby_star_legacy_checkbox_migrates_to_custom(self):
        opts = phot.normalize_run_options({"bands": ["gp"], "avoid_nearby_stars": True, "avoid_nearby_star": "4.5"})
        assert opts["avoid_nearby_star_mode"] == "custom"

    def test_centroid_method_default_not_echoed(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET, {}, test_run=False)
        assert "--centroid_method" not in cmd

    def test_centroid_method_non_default_is_emitted(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET, {"centroid_method": "com"}, test_run=False)
        assert "--centroid_method com" in " ".join(cmd)

    def test_validate_requires_band(self):
        assert phot.validate_run_options(phot.normalize_run_options({"bands": []}))

    def test_validate_rejects_sinistro_reference_band_for_multiband(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp", "rp"], "ref_band": "gp"}),
            inst="sinistro",
        )
        assert err and "multi-band reductions on multi-site instruments" in err.lower()

    def test_validate_rejects_sbig_reference_band_for_multiband(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp", "rp"], "ref_band": "gp"}),
            inst="sbig",
        )
        assert err and "multi-band reductions on multi-site instruments" in err.lower()

    def test_validate_allows_sinistro_reference_band_for_single_band(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "ref_band": "gp", "avoid_comparison_ids": "5"}),
            inst="sinistro",
        )
        assert err is None

    def test_validate_rejects_unknown_nan_imputation_method(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "nan_imputation_method": "bogus"})
        )
        assert err and "nan imputation method" in err.lower()

    def test_validate_rejects_unknown_centroid_method(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "centroid_method": "bogus"})
        )
        assert err and "centroid method" in err.lower()

    def test_validate_accepts_known_centroid_methods(self):
        for method in phot.CENTROID_METHODS:
            err = phot.validate_run_options(
                phot.normalize_run_options({"bands": ["gp"], "centroid_method": method})
            )
            assert err is None

    def test_validate_rejects_reference_band_not_selected(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "ref_band": "zs"}),
            inst="sinistro",
        )
        assert err and "one of the selected bands" in err.lower()

    def test_validate_rejects_bad_ref_select(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "ref_select": "best"})
        )
        assert err and all(m in err.lower() for m in ("position", "quality", "time"))

    def test_star_detection_defaults_are_20(self):
        # 20/20 avoids spurious non-star detections (trails) and gives more
        # comparison stars; mirrors prose2's --max_num_stars/--min_star_area.
        assert phot.RUN_DEFAULTS["max_num_stars"] == 20
        assert phot.RUN_DEFAULTS["min_star_area"] == 20

    def test_star_detection_defaults_not_echoed(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(INST, DATE, TARGET, {}, test_run=False)
        assert "--max_num_stars" not in cmd
        assert "--min_star_area" not in cmd

    def test_previous_star_detection_defaults_are_now_echoed(self, monkeypatch, tmp_path):
        # 10 used to be the default; it is now an explicit override.
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST, DATE, TARGET, {"max_num_stars": 10, "min_star_area": 10}, test_run=False
        )
        assert cmd[cmd.index("--max_num_stars") + 1] == "10"
        assert cmd[cmd.index("--min_star_area") + 1] == "10"

    def test_ref_select_time_emits_flag_with_ref_time(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST, DATE, TARGET,
            {"ref_select": "time", "ref_time": "2022-05-08T02:24:08"}, test_run=False,
        )
        assert cmd[cmd.index("--ref_select") + 1] == "time"
        assert cmd[cmd.index("--ref_time") + 1] == "2022-05-08T02:24:08"
        assert "--refid" not in cmd
        assert "--ref_select_top_k" not in cmd

    def test_ref_time_not_emitted_unless_time_mode(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST, DATE, TARGET,
            {"ref_select": "position", "ref_time": "2022-05-08T02:24:08"}, test_run=False,
        )
        assert "--ref_time" not in cmd

    def test_refid_not_emitted_in_time_mode(self, monkeypatch, tmp_path):
        # a stale refid left in the form must not reach the CLI (prose2 rejects it)
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
        cmd = phot.build_command(
            INST, DATE, TARGET,
            {"ref_select": "time", "ref_time": "02:24:08", "refid": "1214"}, test_run=False,
        )
        assert "--refid" not in cmd

    def test_validate_ref_select_time_requires_ref_time(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "ref_select": "time"})
        )
        assert err and "reference time" in err.lower()

    def test_validate_ref_select_time_rejects_unparseable_ref_time(self):
        err = phot.validate_run_options(
            phot.normalize_run_options(
                {"bands": ["gp"], "ref_select": "time", "ref_time": "soon"}
            )
        )
        assert err and "reference time" in err.lower()

    def test_validate_ref_select_time_rejects_reference_band(self):
        err = phot.validate_run_options(
            phot.normalize_run_options(
                {"bands": ["gp", "rp"], "ref_select": "time",
                 "ref_time": "02:24", "ref_band": "gp"}
            )
        )
        assert err and "reference band" in err.lower()

    def test_validate_ref_select_time_accepts_ref_time(self):
        for value in ("02:24:08", "2022-05-08T02:24:08", "2459707.6001"):
            err = phot.validate_run_options(
                phot.normalize_run_options(
                    {"bands": ["gp", "rp"], "ref_select": "time", "ref_time": value}
                )
            )
            assert err is None, value

    def test_validate_rejects_non_positive_ref_select_top_k(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "ref_select_top_k": "0"})
        )
        assert err and "top-k" in err.lower()

    def test_validate_avoid_ids_require_reference_band(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "avoid_comparison_ids": "5"})
        )
        assert err and "requires a reference band" in err.lower()

    def test_validate_avoid_nearby_star_must_be_positive(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "avoid_nearby_star_mode": "custom", "avoid_nearby_star": "0"})
        )
        assert err and "> 0 arcsec" in err

    def test_validate_avoid_nearby_star_must_be_numeric(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "avoid_nearby_star_mode": "custom", "avoid_nearby_star": "abc"})
        )
        assert err and "must be a number" in err

    def test_validate_avoid_nearby_star_custom_requires_value(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"bands": ["gp"], "avoid_nearby_star_mode": "custom", "avoid_nearby_star": ""})
        )
        assert err and "required in custom mode" in err.lower()

    def test_validate_aper_requires_annulus(self):
        opts = phot.normalize_run_options({"bands": ["gp"], "aper_radii": "10,20,2"})
        err = phot.validate_run_options(opts)
        assert err and "annulus" in err

    def test_validate_annulus_requires_aper(self):
        opts = phot.normalize_run_options({"bands": ["gp"], "annulus": "25,40"})
        err = phot.validate_run_options(opts)
        assert err and "aperture radii" in err

    def test_validate_cutout_size_too_small(self):
        opts = phot.normalize_run_options({"bands": ["gp"], "aper_radii": "10,20,2", "annulus": "25,40", "cutout_size": 35})
        err = phot.validate_run_options(opts)
        assert err and "cutout size (35) is too small" in err and "minimum is 85" in err

    def test_validate_fwhm_unit_requires_aper_radii(self):
        opts = phot.normalize_run_options({"bands": ["gp"], "aper_unit": "fwhm"})
        err = phot.validate_run_options(opts)
        assert err and "fwhm" in err.lower() and "aperture radii" in err.lower()

    def test_validate_bad_aper_format(self):
        err = phot.validate_run_options(
            phot.normalize_run_options({"aper_radii": "abc", "annulus": "25,40"})
        )
        assert err and "MIN,MAX,DR" in err

    def test_validate_ok(self):
        assert phot.validate_run_options(phot.normalize_run_options({})) is None


# ── job runner ───────────────────────────────────────────────────────────────

class TestStartRun:
    def test_rejects_unknown_instrument(self):
        r = phot.start_run("nope", DATE, TARGET)
        assert r["ok"] is False

    def test_rejects_bad_date(self):
        r = phot.start_run(INST, "bad", TARGET)
        assert r["ok"] is False

    def test_rejects_missing_raw_data(self, monkeypatch, tmp_path):
        # Point both output and raw data at empty temp dirs.
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "out"))
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS
        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(tmp_path / "raw"))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)
        r = phot.start_run(INST, DATE, TARGET)
        assert r["ok"] is False
        assert "raw data not found" in r["error"]

    def test_overwrite_false_refuses_existing_products_without_deleting(
        self, monkeypatch, tmp_path
    ):
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS

        raw_root = tmp_path / "raw"
        (raw_root / DATE).mkdir(parents=True)
        out_root = tmp_path / "out"
        rdir = out_root / INST / DATE / "_runs" / TARGET.replace(" ", "") / "default"
        rdir.mkdir(parents=True)
        stale_csv = rdir / f"{TARGET}_{INST}_gp_{DATE}.csv"
        stale_png = rdir / f"{TARGET}_{INST}_{DATE}_lightcurves.png"
        stale_csv.write_text("old\n")
        stale_png.write_bytes(b"old")

        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(raw_root))
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(out_root))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)
        monkeypatch.setattr(phot.subprocess, "Popen", lambda *_a, **_k: pytest.fail("pipeline should not launch"))

        result = phot.start_run(
            INST,
            DATE,
            TARGET,
            options={"run_name": "", "overwrite": False},
            test_run=True,
        )

        assert result["ok"] is False
        assert "already exist" in result["error"]
        assert stale_csv.read_text() == "old\n"
        assert stale_png.read_bytes() == b"old"

    def test_overwrite_true_deletes_previous_products_before_launch(
        self, monkeypatch, tmp_path
    ):
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS

        class FakeProc:
            pid = os.getpid()

            def poll(self):
                return None

        class Store:
            def save(self, **_kwargs):
                pass

            def delete(self, _key):
                pass

        raw_root = tmp_path / "raw"
        (raw_root / DATE).mkdir(parents=True)
        out_root = tmp_path / "out"
        rdir = out_root / INST / DATE / "_runs" / TARGET.replace(" ", "") / "default"
        rdir.mkdir(parents=True)
        old_files = [
            rdir / f"{TARGET}_{INST}_gp_{DATE}.csv",
            rdir / f"{TARGET}_{INST}_{DATE}.npz",
            rdir / f"{TARGET}_{INST}_{DATE}_ref_header.txt",
        ]
        for p in old_files:
            p.write_text("old\n")
        other_target = out_root / INST / DATE / f"Other_{INST}_{DATE}.npz"
        other_target.write_text("keep\n")

        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(raw_root))
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(out_root))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)
        monkeypatch.setattr(phot, "get_job_store", lambda: Store())
        monkeypatch.setattr(phot.subprocess, "Popen", lambda *_a, **_k: FakeProc())

        with phot._LOCK:
            phot._JOBS.clear()
        try:
            result = phot.start_run(
                INST,
                DATE,
                TARGET,
                options={"run_name": "", "overwrite": True},
                test_run=True,
            )
            assert result["ok"] is True
            assert all(not p.exists() for p in old_files)
            assert other_target.read_text() == "keep\n"
            assert phot._run_log_path(rdir, INST, DATE, TARGET, "default").is_file()
        finally:
            with phot._LOCK:
                for job in phot._JOBS.values():
                    try:
                        job.logf.close()
                    except OSError:
                        pass
                phot._JOBS.clear()

    def test_launches_with_run_output_dir_as_cwd(self, monkeypatch, tmp_path):
        """The subprocess cwd is the job's own run dir, not the prose2 checkout
        (#101): `_prose_prefix()` now resolves the installed console script
        directly, so nothing needs cwd for `sys.path` injection any more, and a
        pinned engine install no longer depends on where a job happens to run.
        """
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS

        class FakeProc:
            pid = os.getpid()

            def poll(self):
                return None

        raw_root = tmp_path / "raw"
        (raw_root / DATE).mkdir(parents=True)
        out_root = tmp_path / "out"

        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(raw_root))
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(out_root))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)

        captured = {}

        def fake_popen(*_args, **kwargs):
            captured.update(kwargs)
            return FakeProc()

        monkeypatch.setattr(phot.subprocess, "Popen", fake_popen)

        with phot._LOCK:
            phot._JOBS.clear()
        try:
            result = phot.start_run(
                INST, DATE, TARGET,
                options={"run_name": "", "overwrite": True},
                test_run=True,
            )
            assert result["ok"] is True, result
            expected_rdir = phot.run_output_dir(INST, DATE, TARGET, result["run_id"])
            assert captured["cwd"] == str(expected_rdir)
        finally:
            with phot._LOCK:
                phot._JOBS.clear()

    def test_job_status_none_when_not_started(self):
        s = phot.job_status(INST, "111111", "Nobody")
        assert s["state"] == "none"

    def test_existing_full_job_reused_before_capacity_queue(self, monkeypatch, tmp_path):
        """Same-key running jobs must not be converted to pending rows just
        because the full-job queue is at capacity."""
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS

        class RunningProc:
            pid = 12345

            def poll(self):
                return None

        class NoQueueStore:
            def enqueue(self, **_kwargs):
                pytest.fail("same-key running job must be reused, not queued")

        raw_root = tmp_path / "raw"
        (raw_root / DATE).mkdir(parents=True)
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "out"))
        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(raw_root))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)
        monkeypatch.setattr(phot, "_count_running_full", lambda: 1)
        monkeypatch.setattr(phot, "get_job_store", lambda: NoQueueStore())

        log_path = tmp_path / "running.log"
        logf = log_path.open("w")
        key = phot.job_key(INST, DATE, TARGET, "default")
        with phot._LOCK:
            phot._JOBS.clear()
            phot._JOBS[key] = phot.Job(
                key=key,
                inst=INST,
                date=DATE,
                target=TARGET,
                cmd=["prose"],
                proc=RunningProc(),
                logf=logf,
                log_path=log_path,
                run_type="full",
                run_id="default",
                run_name="default",
            )
        try:
            result = phot.start_run(
                INST, DATE, TARGET, options={"overwrite": False}, test_run=False
            )
            assert result == {
                "ok": True,
                "key": key,
                "already_running": True,
                "run_id": "default",
            }
        finally:
            logf.close()
            with phot._LOCK:
                phot._JOBS.clear()

    def _patch_raw_dir(self, monkeypatch, tmp_path):
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS

        raw_root = tmp_path / "raw"
        (raw_root / DATE).mkdir(parents=True)
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "out"))
        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(raw_root))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)

    def test_overwrite_true_does_not_restart_live_in_memory_job(self, monkeypatch, tmp_path):
        """A second launch for a live key is rejected even with overwrite=True."""

        class RunningProc:
            pid = 12345

            def poll(self):
                return None

        self._patch_raw_dir(monkeypatch, tmp_path)
        monkeypatch.setattr(
            phot.jobs, "terminate_pg",
            lambda *_a, **_k: pytest.fail("a live job must not be terminated by a relaunch"),
        )
        log_path = tmp_path / "running.log"
        logf = log_path.open("w")
        key = phot.job_key(INST, DATE, TARGET, "default")
        with phot._LOCK:
            phot._JOBS.clear()
            phot._JOBS[key] = phot.Job(
                key=key, inst=INST, date=DATE, target=TARGET, cmd=["prose"],
                proc=RunningProc(), logf=logf, log_path=log_path,
                run_type="full", run_id="default", run_name="default",
            )
        try:
            result = phot.start_run(
                INST, DATE, TARGET, options={"overwrite": True}, test_run=False
            )
            assert result == {
                "ok": True, "key": key, "already_running": True, "run_id": "default",
            }
            assert phot._JOBS[key].proc.poll() is None
        finally:
            logf.close()
            with phot._LOCK:
                phot._JOBS.clear()

    def test_overwrite_true_does_not_wipe_run_held_by_another_process(self, monkeypatch, tmp_path):
        """A live photometry.pid (job launched by another server process) blocks
        the relaunch and leaves the run directory untouched."""
        self._patch_raw_dir(monkeypatch, tmp_path)
        rdir = phot.run_output_dir(INST, DATE, TARGET, "default")
        rdir.mkdir(parents=True)
        product = rdir / "keep_me.csv"
        product.write_text("x")
        (rdir / phot._PID_FILE_NAME).write_text(str(os.getpid()))
        real_popen = phot.subprocess.Popen

        def guarded_popen(cmd, *a, **k):
            if "--target_name" in cmd:
                pytest.fail("must not launch a second pipeline")
            return real_popen(cmd, *a, **k)

        monkeypatch.setattr(phot.subprocess, "Popen", guarded_popen)
        with phot._LOCK:
            phot._JOBS.clear()
        result = phot.start_run(
            INST, DATE, TARGET, options={"overwrite": True}, test_run=False
        )
        key = phot.job_key(INST, DATE, TARGET, "default")
        assert result == {"ok": True, "key": key, "already_running": True, "run_id": "default"}
        assert product.read_text() == "x"

    def test_full_runs_refused_when_cap_is_zero(self, monkeypatch, tmp_path):
        """A zero cap must refuse, not queue.

        With MUSCAT_MAX_FULL_JOBS=0 no slot can ever be claimed, so falling
        through to the queue would leave the job pending forever with nothing to
        drain it. A staging instance sets 0 to stay off the shared host.
        """
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS

        def must_not_launch(*_args, **_kwargs):
            pytest.fail("a disabled full run must not spawn a pipeline")

        class NoQueueStore:
            def enqueue(self, **_kwargs):
                pytest.fail("a disabled full run must be refused, not queued")

            def claim_slot(self, *_a, **_k):
                return False

        raw_root = tmp_path / "raw"
        (raw_root / DATE).mkdir(parents=True)
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "out"))
        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(raw_root))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)
        monkeypatch.setattr(phot, "_MAX_FULL_JOBS", 0)
        monkeypatch.setattr(phot, "get_job_store", lambda: NoQueueStore())
        monkeypatch.setattr("subprocess.Popen", must_not_launch)

        with phot._LOCK:
            phot._JOBS.clear()
        try:
            result = phot.start_run(
                INST, DATE, TARGET, options={"overwrite": False}, test_run=False
            )
            assert result["ok"] is False
            assert "MUSCAT_MAX_FULL_JOBS=0" in result["error"]
        finally:
            with phot._LOCK:
                phot._JOBS.clear()

    def test_test_runs_are_capped(self, monkeypatch, tmp_path):
        """Test runs take no durable slot, so they need their own ceiling.

        Without it a caller can vary the run key (target / run name) to spawn
        unbounded detached pipelines on the shared host.
        """
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS

        class RunningProc:
            pid = 4321

            def poll(self):
                return None

        def must_not_launch(*_args, **_kwargs):
            pytest.fail("a capped test run must not spawn a pipeline")

        raw_root = tmp_path / "raw"
        (raw_root / DATE).mkdir(parents=True)
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "out"))
        patched = dict(INSTRUMENTS)
        patched[INST] = replace(INSTRUMENTS[INST], data_subdir=str(raw_root))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)
        monkeypatch.setattr(phot, "_MAX_TEST_JOBS", 2)
        monkeypatch.setattr("subprocess.Popen", must_not_launch)

        log_path = tmp_path / "running.log"
        logf = log_path.open("w")
        try:
            with phot._LOCK:
                phot._JOBS.clear()
                for i in range(2):  # two test runs already in flight
                    key = phot.job_key(INST, DATE, f"T{i}", "default")
                    phot._JOBS[key] = phot.Job(
                        key=key, inst=INST, date=DATE, target=f"T{i}",
                        cmd=["prose"], proc=RunningProc(), logf=logf, log_path=log_path,
                        run_type="test", run_id="default", run_name="default",
                    )
            result = phot.start_run(
                INST, DATE, TARGET, options={"overwrite": False}, test_run=True
            )
            assert result["ok"] is False
            assert "test runs are already in progress" in result["error"]
        finally:
            logf.close()
            with phot._LOCK:
                phot._JOBS.clear()

    def test_job_status_reports_persisted_error_when_job_gone(
        self, monkeypatch, tmp_path
    ):
        """A run popped from _JOBS (watchdog kill, server restart) must still
        report its persisted terminal state plus log tail, not a silent 'none'."""
        with phot._LOCK:
            phot._JOBS.clear()

        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        phot._run_log_path(rdir, INST, DATE, TARGET).write_text(
            "$ python -m prose.scripts.run_photometry\n"
            "Traceback (most recent call last):\n"
            "RuntimeError: pipeline blew up\n"
        )
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)

        jobs = [{
            "key": f"photometry:{INST}/{DATE}/{TARGET}",
            "type": "photometry",
            "inst": INST,
            "date": DATE,
            "target": TARGET,
            "state": "error",
            "returncode": -1,
            "elapsed": 12,
            "started_at": 1.0,
            "error_desc": "watchdog: no log output for 25m",
            "run_type": "full",
            "params": "",
        }]
        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: jobs)

        s = phot.job_status(INST, DATE, TARGET)
        assert s["state"] == "error"
        assert s["error_desc"] == "watchdog: no log output for 25m"
        assert "pipeline blew up" in s["log"]

    def test_terminal_state_treats_partial_failure_log_as_error(self, tmp_path):
        log = tmp_path / "_webrun.log"
        log.write_text(
            "2026-06-18 15:06:36,352 - ERROR: photometry PARTIAL FAILURE: "
            "2/4 bands reduced (156s elapsed); failed/skipped=['gp', 'rp']\n"
        )

        assert phot._terminal_job_state(0, False, log) == "error"

    def test_sync_jobs_does_not_rescan_persisted_done_logs(
        self, monkeypatch, tmp_path
    ):
        with phot._LOCK:
            phot._JOBS.clear()

        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        phot._run_log_path(rdir, INST, DATE, TARGET).write_text(
            "$ python -m prose.scripts.run_photometry\n"
            "2026-06-18 15:06:36,352 - ERROR: photometry PARTIAL FAILURE: "
            "2/4 bands reduced (156s elapsed); failed/skipped=['gp', 'rp']\n"
        )
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)

        jobs = [
            {
                "key": f"photometry:{INST}/{DATE}/{TARGET}",
                "type": "photometry",
                "inst": INST,
                "date": DATE,
                "target": TARGET,
                "state": "done",
                "returncode": 0,
                "elapsed": 156,
                "started_at": 1.0,
                "error_desc": "",
                "run_type": "test",
                "params": "",
            }
        ]
        saved = []

        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: jobs)
        monkeypatch.setattr(
            "muscat_db.database.save_job",
            lambda **kwargs: saved.append(kwargs),
        )

        phot.sync_jobs()

        # Terminal logs are classified when the tracked job transitions. A
        # status reconciliation must not rescan every historical done row.
        assert saved == []

    def test_sync_jobs_uses_target_specific_partial_failure_log(
        self, monkeypatch, tmp_path
    ):
        with phot._LOCK:
            phot._JOBS.clear()

        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        phot._run_log_path(rdir, INST, DATE, "Other Target").write_text(
            "ERROR: photometry PARTIAL FAILURE\n"
        )
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)
        jobs = [{
            "key": f"photometry:{INST}/{DATE}/{TARGET}",
            "type": "photometry",
            "inst": INST,
            "date": DATE,
            "target": TARGET,
            "state": "done",
            "returncode": 0,
            "elapsed": 10,
            "started_at": 1.0,
            "error_desc": "",
            "run_type": "test",
            "params": "",
        }]
        saved = []
        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: jobs)
        monkeypatch.setattr(
            "muscat_db.database.save_job", lambda **kwargs: saved.append(kwargs)
        )

        phot.sync_jobs()

        assert saved == []

    def test_cancel_no_job(self):
        r = phot.cancel_run(INST, "222222", "Nobody")
        assert r["ok"] is False

    def test_cancel_running_job(self, monkeypatch, tmp_path):
        # Launch a harmless long-running process as the "pipeline" and cancel it.
        monkeypatch.setenv("MUSCAT_DB_PATH", str(tmp_path / "muscat.db"))
        monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "out"))
        monkeypatch.setenv("MUSCAT_PROSE_PYTHON", "/bin/sh")
        # build_command is mocked below, so the pipeline cwd only needs to be a
        # real directory. Point it at tmp_path so the test is hermetic and does
        # not require the ext_tools/prose2 checkout (absent off-host / on CI).
        monkeypatch.setenv("MUSCAT_PROSE_PROJECT", str(tmp_path))
        from dataclasses import replace
        from muscat_db.instruments import INSTRUMENTS as _INST
        raw = tmp_path / "raw" / DATE
        raw.mkdir(parents=True)
        patched = dict(_INST)
        patched[INST] = replace(_INST[INST], data_subdir=str(tmp_path / "raw"))
        monkeypatch.setattr("muscat_db.photometry.INSTRUMENTS", patched)

        # Replace build_command so the "pipeline" is just `sleep 60`.
        monkeypatch.setattr(
            phot, "build_command",
            lambda *a, **k: ["/bin/sh", "-c", "sleep 60"],
        )
        res = phot.start_run(INST, DATE, TARGET, test_run=True)
        assert res["ok"], res
        run_id = res["run_id"]
        assert phot.job_status(INST, DATE, TARGET, run_id)["state"] in ("running", "cancelling")
        assert phot.job_status(INST, DATE, TARGET)["state"] == "none"

        cancel = phot.cancel_run(INST, DATE, TARGET, run_id)
        assert cancel["ok"] is True

        # The process should terminate; status becomes 'cancelled'.
        import time as _t
        deadline = _t.time() + 10
        state = None
        while _t.time() < deadline:
            state = phot.job_status(INST, DATE, TARGET, run_id)["state"]
            if state == "cancelled":
                break
            _t.sleep(0.2)
        assert state == "cancelled"


class _FakeProc:
    """Minimal stand-in for subprocess.Popen with a controllable poll()."""

    def __init__(self, rc: int | None = None):
        self._rc = rc
        self.pid = os.getpid()

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        return self._rc


class TestFinalizeGrace:
    """The tracked parent process can exit while prose's multiprocessing workers
    keep appending to the log. job_status must stay non-terminal (finalizing)
    while the log grows, then go terminal once the log is quiescent — so the
    photometry page's live log does not freeze at parent-exit."""

    @staticmethod
    def _clear_jobs():
        with phot._LOCK:
            for job in phot._JOBS.values():
                job.logf.close()
            phot._JOBS.clear()

    def _make_job(self, monkeypatch, tmp_path):
        self._clear_jobs()
        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        log = phot._run_log_path(rdir, INST, DATE, TARGET)
        log.write_text("$ run_photometry\nINFO: started\n")
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)
        proc = _FakeProc(rc=None)
        key = phot.job_key(INST, DATE, TARGET)
        job = phot.Job(
            key=key, inst=INST, date=DATE, target=TARGET,
            cmd=["x"], proc=proc, logf=open(log, "a"),
            log_path=log, run_type="full",
        )
        with phot._LOCK:
            phot._JOBS[key] = job
        return job, proc, log

    def test_stays_finalizing_while_log_grows_then_terminal(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_S", 1)  # speed up the window
        _job, proc, log = self._make_job(monkeypatch, tmp_path)
        try:
            # Parent still alive -> running.
            assert phot.job_status(INST, DATE, TARGET)["state"] == "running"

            # Parent exits 0 but a worker just appended -> finalizing, not done,
            # and the freshly written line is visible in the live log.
            proc._rc = 0
            with open(log, "a") as f:
                f.write("INFO: wrote TOI-6715_apertures.png\n")
            s = phot.job_status(INST, DATE, TARGET)
            assert s["state"] == "finalizing"
            assert "_apertures.png" in s["log"]

            # A further worker line keeps it finalizing (log still growing).
            with open(log, "a") as f:
                f.write("INFO: wrote lightcurve.csv\n")
            assert phot.job_status(INST, DATE, TARGET)["state"] == "finalizing"

            # Log goes quiescent past the grace window -> terminal done, with the
            # full trailing output preserved.
            import time as _t
            _t.sleep(1.2)
            s = phot.job_status(INST, DATE, TARGET)
            assert s["state"] == "done"
            assert "lightcurve.csv" in s["log"]
        finally:
            self._clear_jobs()

    def test_terminal_marker_shortens_finalize_window(self, monkeypatch, tmp_path):
        """Once prose logs a terminal result line, the finalize window shrinks to
        the short terminal grace even when the default is large — so a successful
        short run reloads quickly instead of waiting out the conservative window."""
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_S", 600)  # huge default
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_TERMINAL_S", 1)
        _job, proc, log = self._make_job(monkeypatch, tmp_path)
        try:
            proc._rc = 0
            # A non-terminal worker line + huge default -> still finalizing.
            with open(log, "a") as f:
                f.write("INFO: wrote apertures.png\n")
            assert phot.job_status(INST, DATE, TARGET)["state"] == "finalizing"

            # The terminal result line shrinks the window; freshly written so
            # still finalizing for now.
            with open(log, "a") as f:
                f.write("INFO: photometry SUCCEEDED: 1/1 bands (9s elapsed)\n")
            assert phot.job_status(INST, DATE, TARGET)["state"] == "finalizing"

            # Past the short terminal window -> terminal done despite the 600s
            # default that would otherwise still hold.
            import time as _t
            _t.sleep(1.2)
            assert phot.job_status(INST, DATE, TARGET)["state"] == "done"
        finally:
            self._clear_jobs()

    def test_partial_failure_marker_shortens_finalize_window(
        self, monkeypatch, tmp_path
    ):
        """A PARTIAL FAILURE result line is equally terminal and must shorten the
        window too; the run then resolves to 'error' (partial run)."""
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_S", 600)
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_TERMINAL_S", 1)
        _job, proc, log = self._make_job(monkeypatch, tmp_path)
        try:
            proc._rc = 0
            with open(log, "a") as f:
                f.write("WARNING: photometry PARTIAL FAILURE: 1/2 bands reduced\n")
            assert phot.job_status(INST, DATE, TARGET)["state"] == "finalizing"
            import time as _t
            _t.sleep(1.2)
            assert phot.job_status(INST, DATE, TARGET)["state"] == "error"
        finally:
            self._clear_jobs()

    def test_cancelled_job_finalizes_immediately(self, monkeypatch, tmp_path):
        # A large grace window proves Cancel bypasses the finalize gate even
        # while the log still looks fresh.
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_S", 600)
        job, proc, log = self._make_job(monkeypatch, tmp_path)
        try:
            job.cancelled = True
            proc._rc = -15
            with open(log, "a") as f:
                f.write("INFO: still writing during cancel\n")
            assert phot.job_status(INST, DATE, TARGET)["state"] == "cancelled"
        finally:
            self._clear_jobs()

    def test_sync_jobs_persists_finalizing_as_running(self, monkeypatch, tmp_path):
        """While finalizing, sync_jobs must persist the DB row as 'running' so the
        Jobs page (which reads state from the DB) stays consistent with the
        photometry page instead of flipping to a terminal state early."""
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_S", 600)
        _job, proc, log = self._make_job(monkeypatch, tmp_path)
        proc._rc = 0
        with open(log, "a") as f:
            f.write("INFO: wrote something\n")  # fresh mtime -> finalizing
        saved: list[dict] = []
        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: [])
        monkeypatch.setattr(
            "muscat_db.database.save_job", lambda **kw: saved.append(kw)
        )
        try:
            phot.sync_jobs()
            phot_saves = [s for s in saved if s.get("target") == TARGET]
            assert phot_saves, "expected the finalizing job to be persisted"
            assert phot_saves[-1]["state"] == "running"
            assert phot_saves[-1]["returncode"] is None
        finally:
            self._clear_jobs()


# Line prose2 logs when it reaches no Gaia service and has no cached catalog.
NO_GAIA_LINE = (
    "2026-11-25 23:31:16 - WARNING: Gaia query unavailable (GaiaCatalog) and no "
    "cache; using FWHM-only geometry\n"
)
SUCCESS_LINE = "2026-11-25 23:34:03 - INFO: photometry SUCCEEDED: 4/4 bands (1796s elapsed)\n"


class TestReducedWithoutGaia:
    """A run that lost Gaia still logs SUCCEEDED; it stays done but carries a
    warning instead of reading as a normal success (#502)."""

    def _finished_job(self, monkeypatch, tmp_path, log_text):
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_S", 0)
        monkeypatch.setattr(phot, "_FINALIZE_GRACE_TERMINAL_S", 0)
        _job, proc, log = TestFinalizeGrace._make_job(self, monkeypatch, tmp_path)
        with open(log, "a") as f:
            f.write(log_text)
        proc._rc = 0
        os.utime(log, (1.0, 1.0))  # quiescent: the job is terminal
        return log

    _clear_jobs = staticmethod(TestFinalizeGrace._clear_jobs)

    def _sync(self, monkeypatch, db_rows=()):
        saved: list[dict] = []
        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: list(db_rows))
        monkeypatch.setattr("muscat_db.database.save_job", lambda **kw: saved.append(kw))
        monkeypatch.setattr("muscat_db.database.refresh_target_status", lambda *a: None)
        phot.sync_jobs()
        return [s for s in saved if s.get("target") == TARGET]

    def test_done_run_without_gaia_is_saved_with_the_warning(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path, NO_GAIA_LINE + "INFO: more\n" * 2000 + SUCCESS_LINE)
        try:
            saves = self._sync(monkeypatch)
            assert saves[-1]["state"] == "done"
            assert saves[-1]["error_desc"] == phot.NO_GAIA_WARNING
        finally:
            self._clear_jobs()

    def test_multiline_gaia_error_keeps_the_warning(self, monkeypatch, tmp_path):
        # prose2 logs the service exception inside the line, and its text can
        # contain newlines, which split the line before the no-cache suffix.
        multiline = (
            "2026-11-25 23:31:16 - WARNING: Gaia query unavailable (Error 500:\n"
            "<p>The Gaia Science Archive is temporarily unavailable.</p>) and no "
            "cache; using FWHM-only geometry\n"
        )
        self._finished_job(monkeypatch, tmp_path, multiline + SUCCESS_LINE)
        try:
            saves = self._sync(monkeypatch)
            assert saves[-1]["state"] == "done"
            assert saves[-1]["error_desc"] == phot.NO_GAIA_WARNING
        finally:
            self._clear_jobs()

    def test_run_with_cached_gaia_has_no_warning(self, monkeypatch, tmp_path):
        cached = (
            "WARNING: Gaia query unavailable (GaiaCatalog); using cached result "
            "/cache/gaia.parquet\n"
        )
        self._finished_job(monkeypatch, tmp_path, cached + SUCCESS_LINE)
        try:
            saves = self._sync(monkeypatch)
            assert saves[-1]["state"] == "done"
            assert saves[-1]["error_desc"] == ""
        finally:
            self._clear_jobs()

    def test_clean_run_has_no_warning(self, monkeypatch, tmp_path):
        # Gaia answered or the cache hit silently: no Gaia line in the log at all.
        self._finished_job(monkeypatch, tmp_path, "INFO: reference frame chosen\n" + SUCCESS_LINE)
        try:
            saves = self._sync(monkeypatch)
            assert saves[-1]["state"] == "done"
            assert saves[-1]["error_desc"] == ""
        finally:
            self._clear_jobs()

    def test_rerun_with_gaia_clears_an_earlier_warning(self, monkeypatch, tmp_path):
        # The rerun's own row still carries the earlier run's warning.
        self._finished_job(monkeypatch, tmp_path, SUCCESS_LINE)
        earlier = dict(
            key=f"photometry:{INST}/{DATE}/{TARGET}", type="photometry", inst=INST,
            date=DATE, target=TARGET, state="running", returncode=None, elapsed=10,
            started_at=1.0, error_desc=phot.NO_GAIA_WARNING, run_type="full", params="",
        )
        try:
            saves = self._sync(monkeypatch, [earlier])
            assert saves[-1]["state"] == "done"
            assert saves[-1]["error_desc"] == ""
        finally:
            self._clear_jobs()

    def test_status_of_a_finished_run_reports_the_warning(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path, NO_GAIA_LINE + SUCCESS_LINE)
        try:
            s = phot.job_status(INST, DATE, TARGET)
            assert s["state"] == "done"
            assert s["warnings"] == [phot.NO_GAIA_WARNING]
            assert s["error_desc"] == ""
        finally:
            self._clear_jobs()

    @pytest.mark.parametrize("stored", ["", phot.NO_GAIA_WARNING])
    def test_status_of_a_persisted_run_reports_the_warning(self, monkeypatch, tmp_path, stored):
        self._clear_jobs()
        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        log = phot._run_log_path(rdir, INST, DATE, TARGET)
        log.write_text(NO_GAIA_LINE + SUCCESS_LINE)
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)
        row = dict(
            key=f"photometry:{INST}/{DATE}/{TARGET}", type="photometry", inst=INST,
            date=DATE, target=TARGET, state="done", returncode=0, elapsed=10,
            started_at=1.0, error_desc=stored, run_type="full", params="",
        )
        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: [row])
        s = phot.job_status(INST, DATE, TARGET)
        assert s["state"] == "done"
        assert s["warnings"] == [phot.NO_GAIA_WARNING]
        assert s["error_desc"] == ""
        if not stored:
            log.write_text(SUCCESS_LINE)
            assert phot.job_status(INST, DATE, TARGET)["warnings"] == []

    def test_lost_parent_success_keeps_the_warning(self, monkeypatch, tmp_path):
        self._clear_jobs()
        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        phot._run_log_path(rdir, INST, DATE, TARGET).write_text(NO_GAIA_LINE + SUCCESS_LINE)
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)
        row = dict(
            key=f"photometry:{INST}/{DATE}/{TARGET}", type="photometry", inst=INST,
            date=DATE, target=TARGET, state="running", returncode=None, elapsed=10,
            started_at=1.0, error_desc="", run_type="full", params="",
        )
        saves = self._sync(monkeypatch, [row])
        assert saves[-1]["state"] == "done"
        assert saves[-1]["error_desc"] == phot.NO_GAIA_WARNING

    def test_lost_parent_clean_success_has_no_warning(self, monkeypatch, tmp_path):
        # Any error_desc on a done row is shown as a warning, so this save must
        # store nothing for a clean run.
        self._clear_jobs()
        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        phot._run_log_path(rdir, INST, DATE, TARGET).write_text(SUCCESS_LINE)
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)
        row = dict(
            key=f"photometry:{INST}/{DATE}/{TARGET}", type="photometry", inst=INST,
            date=DATE, target=TARGET, state="running", returncode=None, elapsed=10,
            started_at=1.0, error_desc="", run_type="full", params="",
        )
        saves = self._sync(monkeypatch, [row])
        assert saves[-1]["state"] == "done"
        assert saves[-1]["error_desc"] == ""


PARTIAL_LINE = (
    "2026-12-02 15:35:05 - ERROR: photometry PARTIAL FAILURE: 3/4 bands reduced "
    "(172s elapsed); failed/skipped=['zs']\n"
)
ZS_REASON = "target not located, set --tID"


def _band_record(outcome="usable", reason=None):
    return dict(
        outcome=outcome, target_index=2 if outcome == "usable" else None,
        identification_method="wcs_match" if outcome == "usable" else None,
        comparison_stars=[1, 3] if outcome == "usable" else None,
        aperture_index=None, aperture_radius_px=None, failure_reason=reason,
    )


def _write_band_outcomes(rdir, failed=("zs",), target=TARGET, version=1):
    bands = {
        band: _band_record("failed", ZS_REASON) if band in failed else _band_record()
        for band in ("gp", "rp", "ip", "zs")
    }
    record = dict(version=version, target=target, test_run=False, bands=bands)
    (rdir / "band_outcomes.json").write_text(json.dumps(record))


class TestPartialRun:
    """A run that reduced some bands finishes as done with a warning naming the
    failed bands, read from prose2's band_outcomes.json (#452)."""

    WARNING = f"3 of 4 bands reduced. zs: {ZS_REASON}"

    _clear_jobs = staticmethod(TestFinalizeGrace._clear_jobs)
    _sync = TestReducedWithoutGaia._sync

    def _finished_job(self, monkeypatch, tmp_path, log_text=PARTIAL_LINE, **record):
        log = TestReducedWithoutGaia._finished_job(self, monkeypatch, tmp_path, log_text)
        phot._JOBS[phot.job_key(INST, DATE, TARGET)].proc._rc = 3
        if record.pop("write", True):
            _write_band_outcomes(log.parent, **record)

    def _lost_parent_row(self, monkeypatch, tmp_path, log_text=PARTIAL_LINE):
        self._clear_jobs()
        rdir = tmp_path / INST / DATE
        rdir.mkdir(parents=True)
        phot._run_log_path(rdir, INST, DATE, TARGET).write_text(log_text)
        monkeypatch.setattr(phot, "results_dir", lambda inst, date: rdir)
        monkeypatch.setattr(phot, "_detect_process_running", lambda rdir: False)
        row = dict(
            key=f"photometry:{INST}/{DATE}/{TARGET}", type="photometry", inst=INST,
            date=DATE, target=TARGET, state="running", returncode=None, elapsed=10,
            started_at=1.0, error_desc="", run_type="full", params="",
        )
        return rdir, row

    def test_partial_run_is_saved_as_done_with_the_failed_band(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path)
        try:
            saves = self._sync(monkeypatch)
            assert (saves[-1]["state"], saves[-1]["returncode"]) == ("done", 3)
            assert saves[-1]["error_desc"] == self.WARNING
        finally:
            self._clear_jobs()

    def test_status_reports_the_failed_band_as_a_warning(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path)
        try:
            s = phot.job_status(INST, DATE, TARGET)
            assert s["state"] == "done"
            assert s["warnings"] == [self.WARNING]
            assert s["error_desc"] == ""
        finally:
            self._clear_jobs()

    def test_run_with_no_usable_band_stays_an_error(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path, failed=("gp", "rp", "ip", "zs"))
        try:
            saves = self._sync(monkeypatch)
            assert saves[-1]["state"] == "error"
            assert "PARTIAL FAILURE" in saves[-1]["error_desc"]
        finally:
            self._clear_jobs()

    @pytest.mark.parametrize("record", [dict(write=False), dict(target="Other"), dict(version=2)])
    def test_partial_log_without_a_matching_record_stays_an_error(self, monkeypatch, tmp_path, record):
        # No record (older prose2), another target's record in a shared legacy
        # directory, or a record format this code does not know.
        self._finished_job(monkeypatch, tmp_path, **record)
        try:
            assert phot.job_status(INST, DATE, TARGET)["state"] == "error"
            assert self._sync(monkeypatch)[-1]["state"] == "error"
        finally:
            self._clear_jobs()

    def test_record_is_ignored_when_the_log_reports_no_partial_failure(self, monkeypatch, tmp_path):
        # A crashed run also leaves a record with failed bands, but logs no result line.
        self._finished_job(monkeypatch, tmp_path, "Traceback (most recent call last):\n")
        phot._JOBS[phot.job_key(INST, DATE, TARGET)].proc._rc = 1
        try:
            assert self._sync(monkeypatch)[-1]["state"] == "error"
        finally:
            self._clear_jobs()

    def test_partial_run_without_gaia_keeps_both_warnings(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path, NO_GAIA_LINE + PARTIAL_LINE)
        try:
            saves = self._sync(monkeypatch)
            assert saves[-1]["error_desc"] == f"{self.WARNING}. {phot.NO_GAIA_WARNING}"
        finally:
            self._clear_jobs()

    def _record_read_once(self, monkeypatch):
        # The record is there for the first read and gone for any later one.
        answers = iter([self.WARNING])
        monkeypatch.setattr(phot, "_partial_warning", lambda *a: next(answers, ""))

    def test_saved_row_uses_the_read_that_decided_the_state(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path, NO_GAIA_LINE + PARTIAL_LINE)
        self._record_read_once(monkeypatch)
        try:
            saves = self._sync(monkeypatch)
            assert saves[-1]["state"] == "done"
            assert saves[-1]["error_desc"] == f"{self.WARNING}. {phot.NO_GAIA_WARNING}"
        finally:
            self._clear_jobs()

    def test_status_uses_the_read_that_decided_the_state(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path)
        self._record_read_once(monkeypatch)
        try:
            for _poll in range(2):
                s = phot.job_status(INST, DATE, TARGET)
                assert (s["state"], s["returncode"]) == ("done", 3)
                assert s["warnings"] == [self.WARNING]
                assert s["error_desc"] == ""
        finally:
            self._clear_jobs()

    def test_status_then_save_agree_when_the_record_is_gone(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path)
        self._record_read_once(monkeypatch)
        try:
            assert phot.job_status(INST, DATE, TARGET)["warnings"] == [self.WARNING]
            saves = self._sync(monkeypatch)
            assert (saves[-1]["state"], saves[-1]["error_desc"]) == ("done", self.WARNING)
        finally:
            self._clear_jobs()

    def test_finished_error_job_is_not_read_again(self, monkeypatch, tmp_path):
        self._finished_job(monkeypatch, tmp_path, write=False)
        reads = []
        monkeypatch.setattr(phot, "_partial_warning", lambda *a: reads.append(a) or "")
        try:
            for _poll in range(3):
                assert phot.job_status(INST, DATE, TARGET)["state"] == "error"
            assert len(reads) == 1
        finally:
            self._clear_jobs()

    def test_lost_parent_record_lost_after_the_decision_keeps_both_warnings(self, monkeypatch, tmp_path):
        _rdir, row = self._lost_parent_row(monkeypatch, tmp_path, NO_GAIA_LINE + PARTIAL_LINE)
        self._record_read_once(monkeypatch)
        saves = self._sync(monkeypatch, [row])
        assert saves[-1]["state"] == "done"
        assert saves[-1]["error_desc"] == f"{self.WARNING}. {phot.NO_GAIA_WARNING}"

    def test_lost_parent_partial_run_is_done_with_the_warning(self, monkeypatch, tmp_path):
        rdir, row = self._lost_parent_row(monkeypatch, tmp_path)
        _write_band_outcomes(rdir)
        saves = self._sync(monkeypatch, [row])
        assert (saves[-1]["state"], saves[-1]["returncode"]) == ("done", 3)
        assert saves[-1]["error_desc"] == self.WARNING

    def test_lost_parent_partial_run_without_a_record_is_not_done(self, monkeypatch, tmp_path):
        _rdir, row = self._lost_parent_row(monkeypatch, tmp_path)
        saves = self._sync(monkeypatch, [row])
        assert all(s["state"] != "done" for s in saves)


# ── routes (FastAPI TestClient) ──────────────────────────────────────────────

class TestRoutes:
    @pytest.fixture
    def client(self, prose_dir, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        # Empty DB so selector queries succeed without obslog data. Using the
        # client as a context manager fires the startup event that creates the
        # schema (frames/summaries/targets tables).
        db = tmp_path / "muscat.db"
        monkeypatch.setenv("MUSCAT_DB_PATH", str(db))
        from muscat_db.web import app
        with TestClient(app) as c:
            yield c

    def test_photometry_page_lists_outputs(self, client):
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        assert r.status_code == 200
        assert f"{TARGET}_{INST}_{DATE}_lightcurves.png" in r.text
        assert "Per-band products" in r.text
        assert "MuscatRouteState.rememberPhotometry" in r.text

    def test_photometry_page_resolves_unique_normalized_target(
        self, client, prose_dir, tmp_path,
    ):
        import sqlite3

        raw_target = "TOI-179b_231015 J025710-560913"
        inst = "muscat4"
        date = "231015"
        stem = f"{raw_target.replace(' ', '')}_{inst}_{date}"
        result_dir = prose_dir / inst / date
        result_dir.mkdir(parents=True)
        (result_dir / f"{stem}_lightcurves.png").write_bytes(b"\x89PNG\r\n")

        with sqlite3.connect(tmp_path / "muscat.db") as conn:
            conn.execute(
                "INSERT INTO frames (instrument,obsdate,ccd,filename,object) "
                "VALUES (?,?,?,?,?)",
                (inst, date, 1, "frame.fits", raw_target),
            )
            conn.execute(
                "INSERT INTO summaries (instrument,obsdate,ccd,object,nframes) "
                "VALUES (?,?,?,?,?)",
                (inst, date, 1, raw_target, 1),
            )

        response = client.get(
            "/photometry",
            params={"inst": inst, "date": date, "target": "TOI179"},
        )

        assert response.status_code == 200
        assert '<option value="TOI179" selected>' in response.text
        assert f"{stem}_lightcurves.png" in response.text

    def test_photometry_target_resolution_refuses_ambiguous_alias(self):
        from muscat_db.web import _resolve_dataset_target

        candidates = [
            "TOI-179b_231015 J025710-560913",
            "TOI-179.01",
        ]

        assert _resolve_dataset_target("TOI179", candidates) == "TOI179"
        assert _resolve_dataset_target(candidates[0], candidates) == candidates[0]

    def test_photometry_page_canonicalizes_space_only_target_alias(
        self, client, prose_dir, tmp_path,
    ):
        import sqlite3

        raw_target = "HIP 67522"
        compact_target = "HIP67522"
        inst = "muscat4"
        date = "260511"
        result_dir = prose_dir / inst / date
        result_dir.mkdir(parents=True)
        (result_dir / f"{compact_target}_{inst}_{date}_lightcurves.png").write_bytes(
            b"\x89PNG\r\n",
        )
        with sqlite3.connect(tmp_path / "muscat.db") as conn:
            conn.execute(
                "INSERT INTO summaries (instrument,obsdate,ccd,object,nframes) "
                "VALUES (?,?,?,?,?)",
                (inst, date, 1, raw_target, 1),
            )

        legacy = client.get(
            "/photometry",
            params={"inst": inst, "date": date, "target": raw_target},
            follow_redirects=False,
        )
        assert legacy.status_code == 307
        assert legacy.headers["location"].endswith(
            "/photometry?inst=muscat4&date=260511&target=HIP67522"
        )

        canonical = client.get(
            "/photometry",
            params={"inst": inst, "date": date, "target": compact_target},
        )
        assert canonical.status_code == 200
        assert canonical.text.count('<option value="HIP67522" selected>') == 1
        assert '<option value="HIP 67522"' not in canonical.text
        assert f"{compact_target}_{inst}_{date}_lightcurves.png" in canonical.text

    def test_photometry_page_versions_artifact_urls(self, client):
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        assert r.status_code == 200
        name = f"{TARGET}_{INST}_{DATE}_lightcurves.png"
        assert f"/api/photometry/file/{INST}/{DATE}/{name}?v=" in r.text

    def test_photometry_page_versions_named_run_urls(self, client, prose_dir):
        _make_run_outputs(prose_dir, "default")
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}&run=default")
        assert r.status_code == 200
        name = f"{TARGET}_{INST}_{DATE}_lightcurves.png"
        assert f"/api/photometry/file/{INST}/{DATE}/{TARGET}/run/default/{name}?v=" in r.text
        assert "- default" in r.text

    def test_photometry_page_hides_other_runs_on_test_run(self, client, prose_dir):
        rdir = _make_run_outputs(prose_dir, "my_test")
        rdir.joinpath("_webrun_meta.json").write_text(
            '{"run_id":"my_test","run_name":"my_test","site":"","mode":"","run_type":"test"}'
        )
        _make_run_outputs(prose_dir, "other_run")
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}&run=my_test")
        assert r.status_code == 200
        assert "my_test" in r.text
        assert "run=other_run" not in r.text
        assert "run=__legacy__" not in r.text

    def test_run_file_route_serves_named_run_artifact(self, client, prose_dir):
        _make_run_outputs(prose_dir, "default")
        name = f"{TARGET}_{INST}_{DATE}_lightcurves.png"
        r = client.get(f"/api/photometry/file/{INST}/{DATE}/{TARGET}/run/default/{name}")
        assert r.status_code == 200

    def test_ref_header_link_and_inline_serving(self, client, prose_dir):
        # The "view ref header" link appears when the sidecar exists and the file
        # route serves it inline as text (so target=_blank opens it in a tab).
        name = f"{TARGET}_{INST}_{DATE}_ref_header.txt"
        (prose_dir / INST / DATE / name).write_text("SIMPLE = T\nEXPTIME = 30.0\nFILTER = gp\n")
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        assert "view ref header" in r.text
        assert name in r.text
        fr = client.get(f"/api/photometry/file/{INST}/{DATE}/{name}")
        assert fr.status_code == 200
        assert fr.headers["content-type"].startswith("text/plain")
        assert "attachment" not in (fr.headers.get("content-disposition") or "")
        assert "EXPTIME" in fr.text

    def test_photometry_page_empty_selectors(self, client):
        r = client.get("/photometry")
        assert r.status_code == 200
        assert "select an instrument" in r.text.lower() or "Pick an instrument" in r.text

    def test_file_route_serves_png(self, client):
        name = f"{TARGET}_{INST}_{DATE}_stacks.png"
        r = client.get(f"/api/photometry/file/{INST}/{DATE}/{name}")
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "private, no-cache"

    def test_file_route_serves_master_calibration(self, client, tmp_path, monkeypatch):
        raw_base = tmp_path / "data"
        monkeypatch.setenv("MUSCAT_DATA_DIR", str(raw_base))
        mdir = raw_base / "MuSCAT" / f"{DATE}_calibrated"
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / "master_bias.png").write_bytes(b"\x89PNG\r\n")

        r = client.get(f"/api/photometry/file/muscat/{DATE}/master_bias.png")
        assert r.status_code == 200

    def test_file_route_rejects_bad_ext(self, client):
        r = client.get(f"/api/photometry/file/{INST}/{DATE}/evil.sh")
        assert r.status_code == 404

    def test_status_route(self, client):
        r = client.get(f"/api/photometry/status?inst={INST}&date=111111&target=Nobody")
        assert r.status_code == 200
        assert r.json()["state"] == "none"

    def test_status_batch_route(self, client):
        r = client.post("/api/photometry/status-batch", json={
            "jobs": [
                {"inst": INST, "date": "111111", "target": "Nobody", "run": ""},
                {"inst": "muscat2", "date": "220521", "target": "TOI04030.01", "run": "default"},
            ]
        })
        assert r.status_code == 200
        data = r.json()
        assert "jobs" in data
        assert len(data["jobs"]) == 2
        assert data["jobs"][0]["state"] == "none"
        assert data["jobs"][1]["state"] == "none"
        assert data["jobs"][0]["inst"] == INST
        assert data["jobs"][1]["inst"] == "muscat2"

    def test_status_batch_route_rejects_bad_input(self, client):
        r = client.post("/api/photometry/status-batch", json={"jobs": "not_a_list"})
        assert r.status_code == 400
        assert "must be a list" in r.json()["error"]

    def test_status_batch_route_rejects_oversized_batch(self, client):
        r = client.post("/api/photometry/status-batch", json={"jobs": [{}] * 101})
        assert r.status_code == 400
        assert "at most 100" in r.json()["error"]

    def test_status_batch_route_handles_non_object_entry(self, client):
        r = client.post("/api/photometry/status-batch", json={"jobs": [None]})
        assert r.status_code == 200
        assert r.json()["jobs"] == [{"error": "each job must be an object"}]

    def test_status_batch_route_rejects_long_fields(self, client):
        r = client.post("/api/photometry/status-batch", json={
            "jobs": [{"inst": INST, "date": DATE, "target": "x" * 257}],
        })
        assert r.status_code == 200
        assert r.json()["jobs"] == [{"error": "job fields are too long"}]

    def test_status_batch_route_missing_fields(self, client):
        r = client.post("/api/photometry/status-batch", json={
            "jobs": [{"inst": INST}]
        })
        assert r.status_code == 200
        data = r.json()
        assert "error" in data["jobs"][0]

    def test_run_route_rejects_missing_raw(self, client, tmp_path, monkeypatch):
        # raw data dir for date 111111 won't exist
        r = client.post("/api/photometry/run", json={
            "inst": INST, "date": "111111", "target": TARGET, "test_run": True,
        })
        assert r.status_code == 400
        assert r.json()["ok"] is False

    def test_command_route_echoes_options(self, client):
        r = client.post("/api/photometry/command", json={
            "inst": INST, "date": DATE, "target": TARGET, "test_run": False,
            "options": {"bands": ["gp"], "use_barycorrpy": True, "max_num_stars": 7},
        })
        assert r.status_code == 200
        body = r.json()
        assert body["error"] is None
        assert "--use_barycorrpy" in body["command"]
        assert "--max_num_stars 7" in body["command"]

    def test_command_route_echoes_ref_select_quality(self, client):
        r = client.post("/api/photometry/command", json={
            "inst": INST, "date": DATE, "target": TARGET, "test_run": False,
            "options": {"bands": ["gp"], "ref_select": "quality", "ref_select_top_k": 3},
        })
        assert r.status_code == 200
        body = r.json()
        assert body["error"] is None
        assert "--ref_select quality" in body["command"]
        assert "--ref_select_top_k 3" in body["command"]

    def test_command_route_reports_validation_error(self, client):
        r = client.post("/api/photometry/command", json={
            "inst": INST, "date": DATE, "target": TARGET,
            "options": {"aper_radii": "10,20,2"},  # missing annulus
        })
        assert r.status_code == 200
        assert "annulus" in r.json()["error"]

    def test_command_route_reports_fwhm_validation_error(self, client):
        r = client.post("/api/photometry/command", json={
            "inst": INST, "date": DATE, "target": TARGET,
            "options": {"aper_unit": "fwhm"},  # missing aper_radii
        })
        assert r.status_code == 200
        assert "fwhm" in r.json()["error"].lower()

    def test_page_has_options_form(self, client):
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        assert r.status_code == 200
        for token in ("opt-ref_band", "opt-ref_select", "opt-ref_select_top_k",
                      "opt-aper_radii", "opt-max_num_stars",
                      "opt-use_barycorrpy", "Pipeline options"):
            assert token in r.text

    def test_page_offers_time_reference_selection_and_new_defaults(self, client):
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        assert r.status_code == 200
        assert '<option value="time"' in r.text
        for token in ('id="opt-ref_time"', 'id="ref-time-slider"', 'id="ref-time-popup"'):
            assert token in r.text
        assert 'id="opt-max_num_stars" value="20"' in r.text
        assert 'id="opt-min_star_area" value="20"' in r.text

    def test_photometry_page_sinistro_dynamic_selectors(self, client, tmp_path):
        # Site/mode run dropdowns are obslog-derived and shown only when the
        # obslog offers more than one choice for that target+date. Here two sites
        # share a single mode: the Site dropdown appears (cpt, lsc) while the
        # single-choice Mode dropdown is hidden, and values absent from the
        # obslog (other sites, full_frame) are never offered.
        import sqlite3
        db = tmp_path / "muscat.db"
        conn = sqlite3.connect(db)
        conn.executemany(
            """INSERT INTO frames (instrument, obsdate, ccd, filename, object, read_mode)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                ("sinistro", "250710", 0, "cpt1m010-fa14-20250710-0082-e91", "HIP67522", "central_2k_2x2"),
                ("sinistro", "250710", 0, "lsc1m009-fa15-20250710-0083-e91", "HIP67522", "central_2k_2x2"),
            ],
        )
        conn.commit()
        conn.close()

        r = client.get("/photometry?inst=sinistro&date=250710&target=HIP67522")
        assert r.status_code == 200
        html = r.text
        # two sites -> Site dropdown shown with exactly the obslog sites
        assert 'id="opt-site"' in html
        assert 'value="cpt"' in html
        assert 'value="lsc"' in html
        assert 'value="coj"' not in html
        # one mode -> Mode dropdown hidden; full_frame never offered
        assert 'id="opt-mode"' not in html
        assert 'value="full_frame"' not in html

    def test_photometry_url_filter_seeds_sinistro_option(self, client, tmp_path):
        """A Sinistro telescope selected in the URL remains selected after reload."""
        import sqlite3
        conn = sqlite3.connect(tmp_path / "muscat.db")
        conn.executemany(
            """INSERT INTO frames (instrument, obsdate, ccd, filename, object, read_mode)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                ("sinistro", "250710", 0, "lsc1m005-fa15-20250710-0082-e91", "HIP67522", "central_2k_2x2"),
                ("sinistro", "250710", 0, "lsc1m009-fa15-20250710-0083-e91", "HIP67522", "central_2k_2x2"),
            ],
        )
        conn.commit()
        conn.close()

        r = client.get(
            "/photometry?inst=sinistro&date=250710&target=HIP67522"
            "&site=lsc&telescope=1m0-05&mode=central_2k_2x2"
        )
        assert r.status_code == 200
        assert '<option value="1m0-05" selected>1m0-05</option>' in r.text

    def _insert_two_sites(self, tmp_path):
        import sqlite3
        conn = sqlite3.connect(tmp_path / "muscat.db")
        conn.executemany(
            """INSERT INTO frames (instrument, obsdate, ccd, filename, object, read_mode)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                ("sinistro", "250710", 0, "cpt1m010-fa14-20250710-0082-e91", "HIP67522", "central_2k_2x2"),
                ("sinistro", "250710", 0, "lsc1m009-fa15-20250710-0083-e91", "HIP67522", "central_2k_2x2"),
            ],
        )
        conn.commit()
        conn.close()

    def test_sinistro_run_blocked_without_site_when_multi_site(self, client, tmp_path):
        # Two sites + no site chosen -> the run is refused (400) so prose never
        # silently merges frames from different telescopes.
        self._insert_two_sites(tmp_path)
        r = client.post("/api/photometry/run", json={
            "inst": "sinistro", "date": "250710", "target": "HIP67522",
            "test_run": True, "options": {"bands": ["gp"]},
        })
        assert r.status_code == 400
        assert "select a site" in r.json()["error"].lower()

    def test_sinistro_command_blocks_then_allows_with_site(self, client, tmp_path):
        # The command preview reports the block (which disables the run buttons)
        # until a site is selected, then clears.
        self._insert_two_sites(tmp_path)
        body = {"inst": "sinistro", "date": "250710", "target": "HIP67522", "test_run": False}
        r = client.post("/api/photometry/command", json={**body, "options": {"bands": ["gp"]}})
        assert "select a site" in (r.json()["error"] or "").lower()
        r = client.post("/api/photometry/command", json={**body, "options": {"bands": ["gp"], "site": "lsc"}})
        assert r.json()["error"] is None

    def test_sinistro_command_blocks_multiband_reference_band_even_with_site(self, client, tmp_path):
        self._insert_two_sites(tmp_path)
        r = client.post("/api/photometry/command", json={
            "inst": "sinistro", "date": "250710", "target": "HIP67522",
            "test_run": False,
            "options": {"bands": ["gp", "rp"], "site": "lsc", "ref_band": "gp"},
        })
        assert "multi-band reductions on multi-site instruments" in (r.json()["error"] or "").lower()

    def test_sinistro_command_allows_single_band_ref_and_avoid_ids(self, client, tmp_path):
        self._insert_two_sites(tmp_path)
        r = client.post("/api/photometry/command", json={
            "inst": "sinistro", "date": "250710", "target": "HIP67522",
            "test_run": False,
            "options": {"bands": ["gp"], "site": "lsc", "ref_band": "gp", "avoid_comparison_ids": "5,7"},
        })
        data = r.json()
        assert data["error"] is None
        assert "--ref_band gp" in data["command"]
        assert "--avoid_cids 5 7" in data["command"]

    def test_sinistro_single_site_not_blocked(self, client, tmp_path):
        import sqlite3
        conn = sqlite3.connect(tmp_path / "muscat.db")
        conn.execute(
            """INSERT INTO frames (instrument, obsdate, ccd, filename, object, read_mode)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("sinistro", "250710", 0, "lsc1m009-fa15-20250710-0083-e91", "HIP67522", "central_2k_2x2"),
        )
        conn.commit()
        conn.close()
        r = client.post("/api/photometry/command", json={
            "inst": "sinistro", "date": "250710", "target": "HIP67522",
            "test_run": False, "options": {"bands": ["gp"]},
        })
        assert r.json()["error"] is None

    def test_page_has_run_and_cancel_buttons(self, client):
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        html = r.text
        assert 'id="run-test-btn"' in html
        assert 'id="run-full-btn"' in html
        assert 'id="cancel-btn"' in html
        assert "▶ Run Full Reduction (all frames)" in html

    def test_cancel_route_no_job(self, client):
        r = client.post("/api/photometry/cancel", json={
            "inst": INST, "date": "222222", "target": "Nobody",
        })
        assert r.status_code == 400
        assert r.json()["ok"] is False

    def test_summary_is_sortable_single_column(self, client):
        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        html = r.text
        # single-column sortable summary container
        assert 'fig-grid col sortable" data-sort-key="summary"' in html
        # default order: light curve, then raw flux, then covariates, then stacks
        i_lc = html.index('data-fig-id="lightcurves:')
        i_rf = html.index('data-fig-id="raw_flux:')
        i_sy = html.index('data-fig-id="covariates:')
        i_st = html.index('data-fig-id="stacks:')
        assert i_lc < i_rf < i_sy < i_st
        # drag affordance + per-band grids are sortable too
        assert "drag-handle" in html
        assert 'fig-grid col sortable" data-sort-key="band"' in html

    def test_photometry_page_shows_broadband(self, client):
        db_path = os.environ["MUSCAT_DB_PATH"]
        import sqlite3
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO frames (instrument, obsdate, ccd, filename, object, filter) VALUES (?, ?, ?, ?, ?, ?)",
            (INST, DATE, 0, "file1.fits", TARGET, "gp")
        )
        conn.commit()
        conn.close()

        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        assert r.status_code == 200
        assert "(broadband)" in r.text
        assert "(narrowband)" not in r.text

    def test_photometry_page_shows_narrowband(self, client):
        db_path = os.environ["MUSCAT_DB_PATH"]
        import sqlite3
        conn = sqlite3.connect(db_path)
        conn.execute("DELETE FROM frames")
        conn.execute(
            "INSERT INTO frames (instrument, obsdate, ccd, filename, object, filter) VALUES (?, ?, ?, ?, ?, ?)",
            (INST, DATE, 0, "file1.fits", TARGET, "g_narrow")
        )
        conn.commit()
        conn.close()

        r = client.get(f"/photometry?inst={INST}&date={DATE}&target={TARGET}")
        assert r.status_code == 200
        assert "(narrowband)" in r.text
        assert "(broadband)" not in r.text

    def test_index_page(self, client):
        r = client.get("/targets")
        assert r.status_code == 200
        assert "MuSCAT + LCO database (Last updated on" in r.text

    def test_logs_page(self, client):
        r = client.get("/obs")
        assert r.status_code == 200
        assert "Observations" in r.text
        assert "Instruments" in r.text
        assert "Data Summary" in r.text

    def test_transit_fit_page(self, client):
        r = client.get("/transit-fit")
        assert r.status_code == 200
        assert "Transit Fit" in r.text
        assert "Instrument" in r.text
        assert "Transit Fitting Pipeline" in r.text

    def test_transit_fit_page_with_lightcurves(self, client, tmp_path, mocker):
        dummy_csv = tmp_path / "dummy_muscat3_250717.csv"
        dummy_csv.write_text("dummy data")
        
        mocker.patch("muscat_db.transit_fit.get_csv_lightcurves", return_value=[dummy_csv])
        mocker.patch("muscat_db.transit_fit.get_fit_outputs", return_value=None)
        mocker.patch("muscat_db.transit_fit.get_target_parameters", return_value={})
        mocker.patch("muscat_db.web._get_dates", return_value=[])
        mocker.patch("muscat_db.web._get_objects", return_value=[])
        mocker.patch("muscat_db.photometry.discovered_targets", return_value=[])
        
        r = client.get("/transit-fit?inst=muscat3&date=250717&target=dummy")
        assert r.status_code == 200
        assert "dummy_muscat3_250717.csv" in r.text
        assert "Created:" in r.text
        assert "MuscatRouteState.rememberTransitFit" in r.text

    def test_transit_fit_page_deduplicates_space_only_target_aliases(
        self, client, tmp_path, mocker,
    ):
        csv_path = tmp_path / "HIP67522_muscat4_gp_260511.csv"
        csv_path.write_text("BJD_TDB,Flux\n1,1\n")
        mocker.patch("muscat_db.web._get_dates", return_value=[])
        mocker.patch("muscat_db.web._get_objects", return_value=["HIP 67522"])
        mocker.patch("muscat_db.photometry.discovered_targets", return_value=["HIP67522"])
        get_csvs = mocker.patch(
            "muscat_db.transit_fit.get_csv_lightcurves",
            return_value=[csv_path],
        )
        mocker.patch("muscat_db.transit_fit.list_fit_runs", return_value=[])
        mocker.patch("muscat_db.transit_fit.get_fit_outputs", return_value=None)
        mocker.patch("muscat_db.transit_fit.get_target_parameters", return_value={})

        canonical = client.get(
            "/transit-fit",
            params={"inst": "muscat4", "date": "260511", "target": "HIP67522"},
        )

        assert canonical.status_code == 200
        assert canonical.text.count('<option value="HIP67522" selected>') == 1
        assert '<option value="HIP 67522"' not in canonical.text
        get_csvs.assert_called_once_with("muscat4", "260511", "HIP67522")

        legacy = client.get(
            "/transit-fit",
            params={"inst": "muscat4", "date": "260511", "target": "HIP 67522"},
            follow_redirects=False,
        )
        assert legacy.status_code == 307
        assert legacy.headers["location"].endswith(
            "/transit-fit?inst=muscat4&date=260511&target=HIP67522"
        )

    def test_transit_fit_sinistro_site_mode_chips(self, client, tmp_path, mocker):
        import os
        # two sites (cpt, lsc); lsc also has a full_frame variant.
        specs = [
            ("HIP67522_sinistro_cpt_gp_250710.csv", 100),
            ("HIP67522_sinistro_lsc_gp_250710.csv", 200),
            ("HIP67522_sinistro_lsc_gp_250710_full.csv", 300),
        ]
        paths = []
        for name, t in specs:
            p = tmp_path / name
            p.write_text("BJD_TDB,Flux,Flux_Err\n1,1,0.1\n")
            os.utime(p, (1_000_000 + t, 1_000_000 + t))
            paths.append(p)
        mocker.patch("muscat_db.transit_fit.get_csv_lightcurves", return_value=paths)
        mocker.patch("muscat_db.transit_fit.get_fit_outputs", return_value=None)
        mocker.patch("muscat_db.transit_fit.list_fit_runs", return_value=[])
        mocker.patch("muscat_db.transit_fit.get_target_parameters", return_value={})
        mocker.patch("muscat_db.web._get_dates", return_value=[])
        mocker.patch("muscat_db.web._get_objects", return_value=[])
        mocker.patch("muscat_db.photometry.discovered_targets", return_value=[])

        # Default view is "all": both site chips with an All option, mixing the
        # site/mode is allowed so every lightcurve is shown for selection.
        r = client.get("/transit-fit?inst=sinistro&date=250710&target=HIP67522")
        assert r.status_code == 200
        assert "Site:" in r.text and ">all</a>" in r.text and ">cpt</a>" in r.text and ">lsc</a>" in r.text
        assert "Mode:" in r.text and ">full_frame</a>" in r.text
        assert "HIP67522_sinistro_lsc_gp_250710_full.csv" in r.text
        assert "HIP67522_sinistro_cpt_gp_250710.csv" in r.text  # all sites shown by default

        # explicit site+mode narrows the displayed lightcurves
        r2 = client.get("/transit-fit?inst=sinistro&date=250710&target=HIP67522&site=lsc&mode=central_2k_2x2")
        assert 'data-csv-name="HIP67522_sinistro_lsc_gp_250710.csv"' in r2.text
        assert "HIP67522_sinistro_lsc_gp_250710_full.csv" not in r2.text
        assert "HIP67522_sinistro_cpt_gp_250710.csv" not in r2.text

    def test_transit_fit_file_rejects_bad_target(self, client):
        r = client.get("/api/transit-fit/file/muscat3/250717/evil..target/timer-fit.log")
        assert r.status_code == 400

    @pytest.mark.parametrize("filename", ["fit.yaml", "sys.yaml"])
    def test_transit_fit_yaml_opens_as_plain_text(self, client, monkeypatch, tmp_path, filename):
        """Fit configuration links are for inspection; only explicit download links save files."""
        monkeypatch.setenv("MUSCAT_TIMER_DIR", str(tmp_path))
        rdir = tmp_path / "muscat3" / "250717" / "TOI-1234" / "lsc-default"
        rdir.mkdir(parents=True)
        (rdir / filename).write_text("key: value\n")

        response = client.get(
            f"/api/transit-fit/file/muscat3/250717/TOI-1234/run/lsc-default/{filename}"
        )

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert "attachment" not in (response.headers.get("content-disposition") or "")

    def test_transit_fit_log_rejects_bad_target(self, client):
        r = client.get("/api/jobs/log/transit_fit/muscat3/250717/evil..target")
        assert r.status_code == 404

    def test_transit_fit_query_archive_success(self, client, mocker):
        import httpx

        mock_response = httpx.Response(
            200,
            content=b'[{"pl_name": "WASP-104 b", "st_teff": 5475.0, "st_tefferr1": 127.0, "st_tefferr2": -127.0}]',
            request=httpx.Request("GET", "https://example.invalid"),
        )
        mocker.patch("muscat_db.web._async_get", return_value=mock_response)

        r = client.get("/api/transit-fit/query-archive?target=WASP-104")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "WASP-104 b"
        assert data["params"]["teff"] == 5475.0

    def test_transit_fit_query_archive_toi_uses_exact_tic_crossmatch(
        self, client, monkeypatch, tmp_path,
    ):
        """TOI-179 must resolve to HD 18599 b, never prefix-match TOI-1798."""
        import httpx
        from muscat_db import web

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "TOIs.csv").write_text(
            "toi,planet name,tic id\n"
            "179.01,TOI-179.01,207141131\n",
        )
        (data_dir / "nexsci_ps.csv").write_text(
            "pl_name,pl_letter,hostname,hd_name,hip_name,tic_id,gaia_id,gaia_dr3_id,default_flag\n"
            "TOI-1798.01,b,TOI-1798,,,TIC 198153540,Gaia 1,Gaia 1,1\n"
            "HD 18599 b,b,HD 18599,HD 18599,HIP 13754,TIC 207141131,Gaia 2,Gaia 2,1\n",
        )
        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")
        monkeypatch.setattr(web, "_target_tic_id", lambda target, datasets=None: "207141131")

        async def false_prefix_response(url, **kwargs):
            return httpx.Response(
                200,
                json=[{"pl_name": "TOI-1798.01", "hostname": "TOI-1798"}],
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(web, "_async_get", false_prefix_response)

        response = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-179", "source": "nasa"},
        )

        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert response.json()["pl_name"] == "HD 18599 b"

    def test_transit_fit_query_archive_rejects_numeric_prefix_match(
        self, client, monkeypatch, tmp_path,
    ):
        import httpx
        from muscat_db import web

        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")
        monkeypatch.setattr(web, "_target_tic_id", lambda target, datasets=None: "")

        async def false_prefix_response(url, **kwargs):
            return httpx.Response(
                200,
                json=[{"pl_name": "TOI-1798.01", "hostname": "TOI-1798"}],
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(web, "_async_get", false_prefix_response)

        response = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-179", "source": "nasa"},
        )

        assert response.status_code == 200
        assert response.json()["ok"] is False
        assert "No parameters found" in response.json()["error"]

    def test_transit_fit_query_archive_escapes_adql_literals(self, client, mocker):
        import httpx

        seen_queries = []

        async def side_effect(url, **kwargs):
            from urllib.parse import parse_qs, urlparse
            seen_queries.append(parse_qs(urlparse(url).query).get("query", [""])[0])
            return httpx.Response(200, content=b"[]", request=httpx.Request("GET", url))

        mocker.patch("muscat_db.web._async_get", side_effect=side_effect)

        r = client.get("/api/transit-fit/query-archive", params={"target": "WASP-104' OR 'x'='x"})
        assert r.status_code == 200
        assert seen_queries
        assert "WASP-104'' OR ''x''=''x" in seen_queries[0]

    def test_transit_fit_query_archive_escapes_toi_literals(self, client, mocker):
        import httpx

        seen_queries = []

        async def side_effect(url, **kwargs):
            from urllib.parse import parse_qs, urlparse
            seen_queries.append(parse_qs(urlparse(url).query).get("query", [""])[0])
            return httpx.Response(200, content=b"[]", request=httpx.Request("GET", url))

        mocker.patch("muscat_db.web._async_get", side_effect=side_effect)

        r = client.get("/api/transit-fit/query-archive", params={"target": "TOI' OR '1'='1", "source": "toi"})
        assert r.status_code == 200
        assert seen_queries
        assert "TOI'' OR ''1''=''1" in seen_queries[0]

    def test_transit_fit_query_archive_toi_resolves_lco_key_project_name(self, client, mocker):
        """Regression for the reported bug: querying the TOI archive for an
        LCO key-project name like "TIC245728942.01(TOI5012.01)" must use its
        TOI designation (5012.01), not the leading TIC digit run that
        split_toi(target) used to grab as if it were the TOI host number --
        which sent every such lookup to a nonexistent "TOI 245728942.01" and
        forced manual RA/Dec/parameter entry.
        """
        import httpx
        from urllib.parse import parse_qs, urlparse

        seen_queries = []

        async def side_effect(url, **kwargs):
            seen_queries.append(parse_qs(urlparse(url).query).get("query", [""])[0])
            return httpx.Response(200, content=b"[]", request=httpx.Request("GET", url))

        mocker.patch("muscat_db.web._async_get", side_effect=side_effect)

        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TIC245728942.01(TOI5012.01)", "source": "toi"},
        )

        assert r.status_code == 200
        assert seen_queries
        q = seen_queries[0]
        assert "toi = '5012.01'" in q
        assert "245728942" not in q

    @pytest.mark.parametrize(("target", "planet", "expected"), [
        ("V1298Tau", "", "b"), ("v1298 tau", "d", "d"),
        ("V1298Taud", "", "d"), ("V1298 Tau", "e", None),
        ("V1298 Tau d", "b", None),
    ])
    def test_transit_fit_archive_resolves_catalog_spelling_and_letter(
        self, client, monkeypatch, mocker, tmp_path, target, planet, expected,
    ):
        from urllib.parse import parse_qs, urlsplit
        import httpx
        from muscat_db import web

        rows = [{"pl_name": f"V1298 Tau {letter}", "hostname": "V1298 Tau",
                 "pl_orbper": period} for letter, period in [("d", 12), ("b", 24)]]
        from muscat_db import catalog as archive_catalog

        path = tmp_path / "nexsci_pscomppars.csv"
        path.write_text("pl_name,hostname\nV1298 Tau d,V1298 Tau\nV1298 Tau b,V1298 Tau\n")
        monkeypatch.setattr(archive_catalog, "_NEXSCI_CATALOG_PATH", path)
        monkeypatch.setattr(archive_catalog, "_nexsci_cache", {})

        async def archive(url, **kwargs):
            query = parse_qs(urlsplit(url).query)["query"][0]
            # The archive compares the literal spelling, including spaces and case.
            matches = [r for r in rows if f"hostname = '{r['hostname']}'" in query
                       or f"pl_name = '{r['pl_name']}'" in query]
            return httpx.Response(200, json=matches)

        mocker.patch.object(web, "_async_get", side_effect=archive)
        result = client.get("/api/transit-fit/query-archive",
                            params={"target": target, "planet": planet}).json()
        assert result["ok"] == bool(expected)
        if expected:
            assert result["pl_name"] == f"V1298 Tau {expected}"
            assert result["params"]["period"] == {"b": 24, "d": 12}[expected]

    def test_transit_fit_archive_local_host_prefers_lowest_planet(self, client, monkeypatch, tmp_path):
        from muscat_db import web

        data = tmp_path / "data"
        data.mkdir(exist_ok=True)
        (data / "nexsci_ps.csv").write_text(
            "pl_name,pl_letter,hostname,hd_name,hip_name,tic_id,gaia_id,gaia_dr3_id,default_flag,pl_orbper\n"
            "V1298 Tau d,d,V1298 Tau,,,,,,1,12\n"
            "V1298 Tau b,b,V1298 Tau,,,,,,0,23\n"
            "V1298 Tau b,b,V1298 Tau,,,,,,1,24\n"
        )
        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")
        result = client.get("/api/transit-fit/query-archive", params={"target": "v1298tau"}).json()
        assert result["pl_name"] == "V1298 Tau b"
        assert result["params"]["period"] == 24

    def test_transit_fit_archive_card_selects_toi_candidate(self, client, multiplanet_toi_csv):
        response = client.get("/api/transit-fit/query-archive",
                              params={"target": "TOI-1404", "source": "toi", "planet": "c"})
        assert response.json()["pl_name"] == "TOI-1404.02"

    def test_transit_fit_archive_card_indexes_previous_fit_in_timer_order(self, client, monkeypatch, tmp_path):
        from types import SimpleNamespace
        from muscat_db import transit_fit as fit

        monkeypatch.setattr(fit, "list_fit_runs", lambda *args: [SimpleNamespace(run_id="r1")])
        monkeypatch.setattr(fit, "fit_output_dir", lambda *args: tmp_path)
        (tmp_path / "fit.yaml").write_text("planets: db\n")
        (tmp_path / "sys.yaml").write_text("planets:\n  b: {period: [24, 0.1]}\n  d: {period: [12, 0.1]}\n")
        (tmp_path / "out").mkdir(exist_ok=True)
        (tmp_path / "out/summary.csv").write_text("parameter,mean,sd\nror[0],0.1,0.01\nror[1],0.2,0.02\n")
        result = client.get("/api/transit-fit/query-archive", params={
            "target": "V1298Tau", "source": "previous", "inst": "muscat3", "date": "261001", "planet": "b",
        }).json()
        assert result["params"]["period"] == 24
        assert result["params"]["ror"] == 0.2

    def test_transit_fit_query_archive_hip_target(self, client, mocker):
        import httpx

        hip_data = b'[{"pl_name": "HIP 67522 b", "hostname": "HIP 67522", "hip_name": "HIP 67522", "st_teff": 5675.0, "st_tefferr1": 75.0, "st_tefferr2": -75.0, "st_logg": 4.0, "st_loggerr1": null, "st_loggerr2": null, "st_met": 0.0, "st_meterr1": null, "st_meterr2": null, "pl_orbper": 6.9594731, "pl_orbpererr1": 2.2e-06, "pl_orbpererr2": -2.2e-06, "pl_tranmid": 2458604.02376, "pl_tranmiderr1": 0.00033, "pl_tranmiderr2": -0.00032, "pl_trandur": 4.85, "pl_trandurerr1": 1.13, "pl_trandurerr2": -0.36, "pl_ratror": 0.06644, "pl_ratrorerr1": 0.0015, "pl_ratrorerr2": -0.0014, "pl_imppar": 0.03, "pl_impparerr1": 0.19, "pl_impparerr2": -0.22, "st_teff_reflink": "", "pl_orbper_reflink": ""}]'

        seen_urls = []

        async def side_effect(url, **kwargs):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(url).query).get("query", [""])[0]
            seen_urls.append(q)
            if "hip_name = 'HIP 67522'" in q or "hostname = 'HIP 67522'" in q:
                content = hip_data
            else:
                content = b'[]'
            return httpx.Response(200, content=content, request=httpx.Request("GET", url))

        mocker.patch("muscat_db.web._async_get", side_effect=side_effect)

        r = client.get("/api/transit-fit/query-archive?target=HIP67522")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "HIP 67522 b"
        assert data["params"]["teff"] == 5675.0
        assert data["params"]["period"] == 6.9594731

        norm_queries = [
            u for u in seen_urls
            if "hip_name = 'HIP 67522'" in u or "hostname = 'HIP 67522'" in u
        ]
        assert len(norm_queries) >= 1, \
            f"Should have queried with space-normalized target, got: {seen_urls}"

    def test_transit_fit_query_archive_local_csv(
        self, client, monkeypatch, tmp_path,
    ):
        from muscat_db import web

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "nexsci_ps.csv").write_text(
            "pl_name,pl_letter,hostname,hd_name,hip_name,tic_id,gaia_id,"
            "gaia_dr3_id,default_flag,st_teff,st_tefferr1,st_tefferr2,"
            "st_logg,st_loggerr1,st_loggerr2,st_met,st_meterr1,st_meterr2,"
            "pl_orbper,pl_orbpererr1,pl_orbpererr2,pl_tranmid,"
            "pl_tranmiderr1,pl_tranmiderr2,pl_trandur,pl_trandurerr1,"
            "pl_trandurerr2,pl_ratror,pl_ratrorerr1,pl_ratrorerr2,"
            "pl_imppar,pl_impparerr1,pl_impparerr2,st_refname,pl_refname\n"
            "HIP 67522 b,b,HIP 67522,HD 120411,HIP 67522,TIC 166527623,"
            "Gaia 1,Gaia 1,1,5675,75,-75,4.0,,,0.0,,,6.9594731,"
            "0.0000022,-0.0000022,2458604.02376,0.00033,-0.00032,4.85,"
            "1.13,-0.36,0.06644,0.0015,-0.0014,0.03,0.19,-0.22,"
            "Stellar reference,Planet reference\n",
        )
        (data_dir / "TOIs.csv").write_text(
            "TOI,Planet Name,TIC ID,Stellar Eff Temp (K),"
            "Stellar Eff Temp (K) err,Stellar Log(g) (cm/s^2),"
            "Stellar Log(g) (cm/s^2) err,Period (days),Period (days) err,"
            "Epoch (BJD),Epoch (BJD) err,Duration (hours),"
            "Duration (hours) err\n"
            "101.01,TOI-101.01,123456789,5600,50,4.2,0.1,"
            "1.43036994965074,0.00001,2459000.5,0.001,2.5,0.1\n",
        )
        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")

        # 1. Test local NASA Exoplanet Archive CSV query.
        r = client.get("/api/transit-fit/query-archive?target=HIP67522")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "HIP 67522 b"
        assert data["params"]["teff"] == 5675.0
        assert data["params"]["period"] == 6.9594731
        assert data["params"]["st_ref"] != ""

        # 2. Test local TOI Catalog CSV query
        r2 = client.get("/api/transit-fit/query-archive?target=TOI-101.01&source=toi")
        assert r2.status_code == 200
        data2 = r2.json()
        assert data2["ok"] is True
        assert "TOI-101.01" in data2["pl_name"]
        assert data2["params"]["teff"] == 5600.0
        assert data2["params"]["period"] == 1.43036994965074

    def test_transit_fit_query_archive_toi_zero_padding(self, client, catalog):
        """Test that TOI queries handle zero-padding correctly (toi02688.01 != toi00688.01)."""
        # Query with zero-padded format should find TOI-101.01 (not any substring match)
        r = client.get("/api/transit-fit/query-archive?target=toi0101.01&source=toi")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert "TOI-101.01" in data["pl_name"]

        # Also test with different padding styles
        r2 = client.get("/api/transit-fit/query-archive?target=TOI-101.01&source=toi")
        assert r2.status_code == 200
        data2 = r2.json()
        assert data2["ok"] is True
        assert data2["pl_name"] == data["pl_name"]  # Should get same result

        r3 = client.get("/api/transit-fit/query-archive?target=toi101.01&source=toi")
        assert r3.status_code == 200
        data3 = r3.json()
        assert data3["ok"] is True
        assert data3["pl_name"] == data["pl_name"]  # Should get same result

    @pytest.fixture
    def multiplanet_toi_csv(self, monkeypatch, tmp_path):
        """A TOI catalog holding two candidates (.01 and .02) around one star."""
        from muscat_db import web

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "TOIs.csv").write_text(
            "TOI,Planet Name,TIC ID,Stellar Eff Temp (K),"
            "Stellar Eff Temp (K) err,Stellar Log(g) (cm/s^2),"
            "Stellar Log(g) (cm/s^2) err,Period (days),Period (days) err,"
            "Epoch (BJD),Epoch (BJD) err,Duration (hours),"
            "Duration (hours) err\n"
            "1404.01,TOI-1404.01,352239069,6051.5,118.3,4.4,0.1,"
            "6.8674054,0.0000327,2459908.512546,0.0032007,3.488,0.659\n"
            "1404.02,TOI-1404.02,352239069,6051.5,118.3,4.4,0.1,"
            "14.431887,0.0000513,2459908.522961,0.0020763,3.265,0.29\n",
        )
        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")
        return data_dir

    @pytest.fixture
    def reordered_toi_csv(self, monkeypatch, tmp_path):
        """A TOI catalog listing .02 *before* .01, as TOI-1726 and TOI-1772 do."""
        from muscat_db import web

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "TOIs.csv").write_text(
            "TOI,Planet Name,TIC ID,Stellar Eff Temp (K),"
            "Stellar Eff Temp (K) err,Stellar Log(g) (cm/s^2),"
            "Stellar Log(g) (cm/s^2) err,Period (days),Period (days) err,"
            "Epoch (BJD),Epoch (BJD) err,Duration (hours),"
            "Duration (hours) err\n"
            "1726.02,TOI-1726.02,130181866,5700,100,4.5,0.1,"
            "20.54,0.001,2458800.5,0.002,4.1,0.3\n"
            "1726.01,TOI-1726.01,130181866,5700,100,4.5,0.1,"
            "7.11,0.0005,2458790.2,0.001,3.2,0.2\n",
        )
        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")
        return data_dir

    @pytest.fixture
    def colliding_tic_toi_csv(self, monkeypatch, tmp_path):
        """A TIC ID that numerically equals an unrelated star's TOI host
        number, and vice versa -- the real TOI-2876/TIC-2876 collision from
        #73, reproduced in both directions. The colliding row is listed
        *first* in each pair, so a fix that still depends on file order would
        still get this wrong.
        """
        from muscat_db import web

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "TOIs.csv").write_text(
            "TOI,Planet Name,TIC ID,Stellar Eff Temp (K),"
            "Stellar Eff Temp (K) err,Stellar Log(g) (cm/s^2),"
            "Stellar Log(g) (cm/s^2) err,Period (days),Period (days) err,"
            "Epoch (BJD),Epoch (BJD) err,Duration (hours),"
            "Duration (hours) err\n"
            # TOI-2876's host number equals TIC-2876's TIC ID (different star).
            "2876.01,TOI-2876.01,88880001,5000,50,4.5,0.1,"
            "3.0,0.001,2459000.0,0.001,2.0,0.1\n"
            "5555.01,TOI-5555.01,2876,5100,50,4.4,0.1,"
            "4.0,0.001,2459100.0,0.001,2.1,0.1\n"
            # TIC-4711's TIC ID equals TOI-4711's host number (different star).
            "9999.01,TOI-9999.01,4711,5200,50,4.3,0.1,"
            "5.0,0.001,2459200.0,0.001,2.2,0.1\n"
            "4711.01,TOI-4711.01,77770002,5300,50,4.2,0.1,"
            "6.0,0.001,2459300.0,0.001,2.3,0.1\n",
        )
        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")
        return data_dir

    @pytest.fixture
    def colliding_tic_toi_csv_tic_row_first(self, monkeypatch, tmp_path):
        """The TOI-2876/TIC-2876 collision from ``colliding_tic_toi_csv``, but
        with the TIC-owning row listed *first*.

        In ``colliding_tic_toi_csv`` the TOI-2876.01 row happens to come
        before the colliding TIC-2876 row, so the bare-number query resolves
        (and the scan loop ``break``s) via the correctly-gated TOI-numeric
        branch before ever reaching the TIC row -- it never actually
        exercises ``matches_tic``'s clean-string equality clause. Swapping
        the order forces a bare ``"2876"`` query to reach that clause first,
        so this fixture catches it leaking into the TIC catalog even though
        the query said nothing about TIC.
        """
        from muscat_db import web

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "TOIs.csv").write_text(
            "TOI,Planet Name,TIC ID,Stellar Eff Temp (K),"
            "Stellar Eff Temp (K) err,Stellar Log(g) (cm/s^2),"
            "Stellar Log(g) (cm/s^2) err,Period (days),Period (days) err,"
            "Epoch (BJD),Epoch (BJD) err,Duration (hours),"
            "Duration (hours) err\n"
            # TIC-2876's TIC ID equals TOI-2876's host number (different
            # star), listed first this time.
            "5555.01,TOI-5555.01,2876,5100,50,4.4,0.1,"
            "4.0,0.001,2459100.0,0.001,2.1,0.1\n"
            "2876.01,TOI-2876.01,88880001,5000,50,4.5,0.1,"
            "3.0,0.001,2459000.0,0.001,2.0,0.1\n",
        )
        monkeypatch.setattr(web, "HERE", tmp_path / "src" / "muscat_db")
        return data_dir

    def test_transit_fit_query_archive_tic_query_does_not_match_a_colliding_toi_host_number(
        self, client, colliding_tic_toi_csv,
    ):
        """``TIC 2876`` must resolve to the TIC-2876 star, not TOI-2876.01
        (whose host number is also 2876 and is listed first in the file).
        """
        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TIC 2876", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-5555.01"
        assert data["params"]["period"] == 4.0

    def test_transit_fit_query_archive_toi_query_does_not_match_a_colliding_tic_id(
        self, client, colliding_tic_toi_csv,
    ):
        """``TOI 4711`` must resolve to TOI-4711.01, not the unrelated star
        whose TIC ID happens to be 4711 (also listed first in the file).
        """
        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI 4711", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-4711.01"
        assert data["params"]["period"] == 6.0

    def test_transit_fit_query_archive_bare_number_still_prefers_toi(
        self, client, colliding_tic_toi_csv_tic_row_first,
    ):
        """A bare number with no ``tic``/``toi`` text keeps meaning TOI, even
        when the colliding TIC row is listed before the TOI row it should
        resolve to -- this must not depend on file order any more than the
        ``tic``/``toi``-prefixed queries above do.
        """
        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "2876", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-2876.01"

    @pytest.mark.parametrize("target", ["TOI-1726", "TIC 130181866"])
    def test_transit_fit_query_archive_toi_star_query_defaults_to_first_candidate(
        self, client, reordered_toi_csv, target,
    ):
        """A star-level query resolves to .01 regardless of catalog row order.

        TOI-1726 and TOI-1772 store .02 ahead of .01, so honouring file order
        would hand back the wrong planet for a query that names no candidate.
        """
        r = client.get(
            "/api/transit-fit/query-archive", params={"target": target, "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-1726.01"
        assert data["params"]["period"] == 7.11
        assert data["params"]["planets"] == "b"

    def test_transit_fit_query_archive_toi_reordered_candidate_still_exact(
        self, client, reordered_toi_csv,
    ):
        """Explicit .02 still wins even when it precedes .01 in the file."""
        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1726.02", "source": "toi"},
        )
        data = r.json()
        assert data["pl_name"] == "TOI-1726.02"
        assert data["params"]["period"] == 20.54
        assert data["params"]["planets"] == "c"

    def test_transit_fit_query_archive_toi_remote_star_query_prefers_first_candidate(
        self, client, mocker,
    ):
        """The archive fallback must not inherit response row order either."""
        import httpx

        async def reversed_rows(url, **kwargs):
            return httpx.Response(
                200,
                json=[
                    {"toi": "1726.02", "toidisplay": "TOI-1726.02", "pl_orbper": 20.54},
                    {"toi": "1726.01", "toidisplay": "TOI-1726.01", "pl_orbper": 7.11},
                ],
                request=httpx.Request("GET", url),
            )

        mocker.patch("muscat_db.web._async_get", side_effect=reversed_rows)

        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1726", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-1726.01"
        assert data["params"]["period"] == 7.11
        assert data["params"]["planets"] == "b"

    @pytest.mark.parametrize(
        "target",
        ["TOI-1404.02", "toi1404.02", "1404.02", "TOI 1404.02", "toi01404.02"],
    )
    def test_transit_fit_query_archive_toi_resolves_candidate_index(
        self, client, multiplanet_toi_csv, target,
    ):
        """A ``.02`` query must return the .02 row, not the first ``1404.*`` row.

        The candidate index is the only thing separating two planets around the
        same star, so dropping it silently loaded the wrong ephemeris.
        """
        r = client.get(
            "/api/transit-fit/query-archive", params={"target": target, "source": "toi"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-1404.02"
        assert data["params"]["period"] == 14.431887
        assert data["params"]["t0"] == 2459908.522961
        assert data["params"]["dur"] == 3.265

    def test_transit_fit_query_archive_toi_candidate_index_sets_letter(
        self, client, multiplanet_toi_csv,
    ):
        """``.01`` maps to planet b and ``.02`` to planet c."""
        r1 = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1404.01", "source": "toi"},
        )
        assert r1.json()["params"]["planets"] == "b"

        r2 = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1404.02", "source": "toi"},
        )
        assert r2.json()["params"]["planets"] == "c"

    def test_transit_fit_query_archive_toi_bare_host_prefers_first_candidate(
        self, client, multiplanet_toi_csv,
    ):
        """A query without ``.NN`` keeps the historical .01 default."""
        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1404", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-1404.01"
        assert data["params"]["period"] == 6.8674054
        assert data["params"]["planets"] == "b"

    def test_transit_fit_query_archive_toi_unknown_candidate_is_not_found(
        self, client, monkeypatch, multiplanet_toi_csv,
    ):
        """An index with no row must miss rather than fall back to a sibling."""
        import httpx
        from muscat_db import web

        async def empty_archive(url, **kwargs):
            return httpx.Response(200, content=b"[]", request=httpx.Request("GET", url))

        monkeypatch.setattr(web, "_async_get", empty_archive)

        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1404.07", "source": "toi"},
        )
        assert r.json()["ok"] is False

    def test_transit_fit_query_archive_toi_remote_keeps_candidate_index(
        self, client, mocker,
    ):
        """The archive fallback must query and accept only the named candidate.

        ``mocker.patch`` marks ``_async_get`` as mocked, which makes the endpoint
        skip the local CSV and exercise the remote path.
        """
        import httpx

        seen_queries = []

        async def side_effect(url, **kwargs):
            from urllib.parse import parse_qs, urlparse
            seen_queries.append(parse_qs(urlparse(url).query).get("query", [""])[0])
            # The archive answers a LIKE with both candidates of the star.
            return httpx.Response(
                200,
                json=[
                    {"toi": "1404.01", "toidisplay": "TOI-1404.01", "pl_orbper": 6.8674054},
                    {"toi": "1404.02", "toidisplay": "TOI-1404.02", "pl_orbper": 14.431887},
                ],
                request=httpx.Request("GET", url),
            )

        mocker.patch("muscat_db.web._async_get", side_effect=side_effect)

        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1404.02", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-1404.02"
        assert data["params"]["period"] == 14.431887
        assert data["params"]["planets"] == "c"
        assert "1404.02" in seen_queries[0], seen_queries

    def test_transit_fit_query_archive_toi_remote_rejects_sibling_only_result(
        self, client, mocker,
    ):
        """A remote answer holding only a sibling candidate is not a match."""
        import httpx

        async def sibling_only(url, **kwargs):
            return httpx.Response(
                200,
                json=[{"toi": "1404.01", "toidisplay": "TOI-1404.01", "pl_orbper": 6.8674054}],
                request=httpx.Request("GET", url),
            )

        mocker.patch("muscat_db.web._async_get", side_effect=sibling_only)

        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TOI-1404.02", "source": "toi"},
        )
        assert r.json()["ok"] is False

    def test_transit_fit_query_archive_toi_tic_lookup_prefers_first_candidate(
        self, client, multiplanet_toi_csv,
    ):
        """A TIC-ID query carries no candidate index; it must stay deterministic."""
        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TIC 352239069", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-1404.01"
        assert data["params"]["planets"] == "b"

    def test_transit_fit_query_archive_toi_tic_lookup_honors_candidate_index(
        self, client, multiplanet_toi_csv,
    ):
        """An explicit ``.NN`` on a TIC query must not be dropped (#73).

        The TIC branch called ``prefer`` unconditionally, discarding any
        candidate index the query carried, so ``TIC 352239069.02`` still
        resolved to ``.01``. The TOI branch a few lines above already honors
        ``target_sub``; this makes the TIC branch match it.
        """
        r = client.get(
            "/api/transit-fit/query-archive",
            params={"target": "TIC 352239069.02", "source": "toi"},
        )
        data = r.json()
        assert data["ok"] is True
        assert data["pl_name"] == "TOI-1404.02"
        assert data["params"]["period"] == 14.431887
        assert data["params"]["planets"] == "c"

    def test_jobs_page(self, client, monkeypatch):
        mock_jobs = [
            {
                "key": "photometry:muscat2/220226/TOI-5684.01",
                "type": "photometry",
                "inst": "muscat2",
                "date": "220226",
                "target": "TOI-5684.01",
                "state": "running",
                "returncode": None,
                "elapsed": 10,
                "started_at": 1645833600.0,
                "error_desc": None
            },
            {
                "key": "photometry:muscat3/220226/TOI-5684.02",
                "type": "photometry",
                "inst": "muscat3",
                "date": "220226",
                "target": "TOI-5684.02",
                "state": "done",
                "returncode": 0,
                "elapsed": 120,
                "started_at": 1645833500.0,
            }
        ]
        # The Jobs page reads through the job-store seam (audit C2), which routes
        # to muscat_db.database.get_persisted_jobs.
        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: mock_jobs)
        monkeypatch.setattr("muscat_db.photometry.sync_jobs", lambda: None)
        monkeypatch.setattr("muscat_db.transit_fit.sync_jobs", lambda: None)
    
        r = client.get("/jobs")
        assert r.status_code == 200
        assert "Jobs" in r.text
        assert 'data-type="photometry"' in r.text
        assert 'data-type="transit_fit"' in r.text
        assert 'data-job-action="cancel"' in r.text
        assert 'onclick="cancelJob(this)"' not in r.text
        assert 'data-target="TOI-5684.01"' in r.text
        assert "TOI-5684.02" in r.text

    def test_workflow_route(self, client):
        r = client.get("/workflow")
        assert r.status_code == 200
        assert "MuSCAT-db Pipeline Workflow" in r.text
        assert "mermaid" in r.text

    def test_ephemeris_route(self, client):
        r = client.get("/ephemeris")
        assert r.status_code == 200
        assert "Ephemeris" in r.text
        assert "transit timing variation" in r.text.lower()

    def test_api_ephemeris_targets(self, client):
        r = client.get("/api/ephemeris/targets")
        assert r.status_code == 200
        res = r.json()
        assert res["ok"] is True
        assert isinstance(res["targets"], list)

    @pytest.fixture
    def ephemeris_catalog(self, monkeypatch, tmp_path):
        """A small NASA + TOI catalog under a temp data dir, so the target-info
        test does not depend on the downloaded CSVs in ``data/``.

        Holds the planets the test checks: TOI-1136 b, c, g (NASA only) and
        LP 791-18 b, c, d (NASA, with TIC 181804752), whose TOI candidates
        736.01 and 736.02 are the TOI-only rows. Values are copied from the
        real catalogs.
        """
        from muscat_db import catalog

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "nexsci_pscomppars.csv").write_text(
            "pl_name,hostname,tic_id,ra_x,dec_x,pl_tranmid,pl_orbper,pl_trandur\n"
            "LP 791-18 b,LP 791-18,TIC 181804752,165.690484,-16.4064445,"
            "2458774.86973,0.9479981,0.6195\n"
            "LP 791-18 c,LP 791-18,TIC 181804752,165.690484,-16.4064445,"
            "2458546.50923,4.98991,1.167\n"
            "LP 791-18 d,LP 791-18,TIC 181804752,165.690484,-16.4064445,"
            "2458546.37888,2.75485,0.9152\n"
            "TOI-1136 b,TOI-1136,TIC 142276270,192.184898,64.8552755,"
            "2458684.7,4.1727,2.07\n"
            "TOI-1136 c,TOI-1136,TIC 142276270,192.184898,64.8552755,"
            "2460366.026514,6.2574,3.488\n"
            "TOI-1136 g,TOI-1136,TIC 142276270,192.184898,64.8552755,"
            "2459423.6705,39.545,5.8\n"
        )
        (data_dir / "TOIs.csv").write_text(
            "tic id,toi,planet name,epoch (bjd),period (days),duration (hours),"
            "ra_deg,dec_deg,pm ra (mas/yr),pm dec (mas/yr),epoch (bjd) err,"
            "period (days) err,duration (hours) err\n"
            '181804752,"736.01","TOI-736.01",2458546.508066,4.9899175,1.38,'
            "165.6905,-16.40644444,-221.078,-58.999,0.00066,0.0000056,0.094\n"
            '181804752,"736.02","TOI-736.02",2458543.558006,0.9479945,0.56,'
            "165.6905,-16.40644444,-221.078,-58.999,0.00070,0.000014,0.26\n"
        )
        monkeypatch.setattr(catalog, "HERE", tmp_path / "src" / "muscat_db")

        # A name the local CSVs do not list (TOI-736) falls through to the
        # online NASA query; fail it fast instead of reaching the network.
        def _no_network(*args, **kwargs):
            raise RuntimeError("network disabled in test")

        monkeypatch.setattr(catalog, "_sync_get", _no_network)
        return data_dir

    def test_api_ephemeris_target_info(self, client, ephemeris_catalog, monkeypatch):
        r = client.get("/api/ephemeris/target-info")
        assert r.status_code == 422

        # Test no-match behavior for a dummy target. Missing ephemerides should
        # stay empty; the scheduler must not silently use placeholder values.
        # "test_star" isn't a real designation, so the live SIMBAD/Sesame
        # fallback in resolve_target_coords() would otherwise fire (and fail)
        # on every run; stub it to fail fast instead of over the network.
        monkeypatch.setattr("muscat_db.exposure.resolve_target_coords", lambda name: None)
        monkeypatch.setattr("muscat_db.exofop.fetch_target_by_name", lambda name: None)
        r2 = client.get("/api/ephemeris/target-info?target=test_star")
        assert r2.status_code == 200
        res = r2.json()
        assert res["ok"] is True
        assert "planets" in res
        assert "reference_ephemeris" in res
        assert "nasa_ephemeris" in res
        assert "toi_ephemeris" in res
        assert "datasets" in res
        assert res["coordinates"] is None
        assert res["planets"] == []
        assert res["reference_ephemeris"] == {}
        assert res["nasa_ephemeris"] == {}
        assert res["toi_ephemeris"] == {}

        # Test local confirmed planet query (TOI-1136)
        r3 = client.get("/api/ephemeris/target-info?target=TOI-1136")
        assert r3.status_code == 200
        res3 = r3.json()
        assert res3["ok"] is True
        ref_ephem3 = res3["reference_ephemeris"]
        nasa_ephem3 = res3["nasa_ephemeris"]
        assert "b" in ref_ephem3
        assert "c" in ref_ephem3
        assert "g" in ref_ephem3
        assert "b" in nasa_ephem3
        assert abs(nasa_ephem3["b"]["t0"] - 2458684.7) < 1e-3
        assert abs(nasa_ephem3["b"]["period"] - 4.1727) < 1e-3
        
        # Test local TOI candidate query (TOI-736)
        r4 = client.get("/api/ephemeris/target-info?target=TOI-736")
        assert r4.status_code == 200
        res4 = r4.json()
        assert res4["ok"] is True
        ref_ephem4 = res4["reference_ephemeris"]
        toi_ephem4 = res4["toi_ephemeris"]
        assert res4["coordinates"]["ra"] == pytest.approx(165.6905, rel=0, abs=1e-4)
        assert res4["coordinates"]["dec"] == pytest.approx(-16.406444444444443, rel=0, abs=1e-4)
        assert "b" in ref_ephem4
        assert "c" in ref_ephem4
        assert "b" in toi_ephem4
        assert abs(toi_ephem4["b"]["t0"] - 2458546.508066) < 1e-3
        assert abs(toi_ephem4["b"]["period"] - 4.9899175) < 1e-3

        # Test local TOI candidate query by TIC ID (TIC 181804752, resolved to confirmed LP 791-18)
        r5 = client.get("/api/ephemeris/target-info?target=TIC+181804752")
        assert r5.status_code == 200
        res5 = r5.json()
        assert res5["ok"] is True
        ref_ephem5 = res5["reference_ephemeris"]
        nasa_ephem5 = res5["nasa_ephemeris"]
        assert "b" in ref_ephem5
        assert "c" in ref_ephem5
        assert "d" in ref_ephem5
        assert "b" in nasa_ephem5
        assert abs(nasa_ephem5["b"]["t0"] - 2458774.86973) < 1e-3
        assert abs(nasa_ephem5["b"]["period"] - 0.9479981) < 1e-3
        assert abs(nasa_ephem5["c"]["t0"] - 2458546.50923) < 1e-3
        assert abs(nasa_ephem5["c"]["period"] - 4.98991) < 1e-3

    def test_api_ephemeris_calculate(self, client):
        r = client.post("/api/ephemeris/calculate", json={})
        assert r.status_code == 400
        
        payload = {
            "target": "test_star",
            "planets_ephem": {
                "b": {"t0": 2459000.1, "period": 3.5}
            },
            "datasets": []
        }
        r2 = client.post("/api/ephemeris/calculate", json=payload)
        assert r2.status_code == 200
        res = r2.json()
        assert res["ok"] is True
        assert "results" in res
        assert "b" in res["results"]
        assert res["results"]["b"]["was_fit"] is False

        # Test calculation with multiple targets (list)
        payload_list = {
            "target": ["test_star", "test_star_2"],
            "planets_ephem": {
                "b": {"t0": 2459000.1, "period": 3.5}
            },
            "datasets": [
                {"target": "test_star", "instrument": "muscat", "date": "240624", "run_id": "default", "checked": True}
            ]
        }
        r3 = client.post("/api/ephemeris/calculate", json=payload_list)
        assert r3.status_code == 200
        res3 = r3.json()
        assert res3["ok"] is True

    def test_api_ephemeris_view_save_and_load(self, client):
        state = {
            "targets": ["TOI-736", "WASP-104"],
            "checked_datasets": {
                "TOI-736|muscat4|250501|run_a": True,
                "WASP-104|muscat3|240122|run_b": False,
            },
            "fit_method": "weighted",
            "x_axis": "bjd",
            "show_excluded": True,
            "show_utc": True,
            "plot_title": "TOI-736 + WASP-104",
        }

        r = client.post("/api/ephemeris/view", json={"state": state})
        assert r.status_code == 200
        res = r.json()
        assert res["ok"] is True
        assert isinstance(res["slug"], str)
        assert len(res["slug"]) >= 8

        r_repeat = client.post("/api/ephemeris/view", json={"state": state})
        assert r_repeat.status_code == 200
        assert r_repeat.json()["slug"] == res["slug"]

        r_load = client.get(f"/api/ephemeris/view/{res['slug']}")
        assert r_load.status_code == 200
        loaded = r_load.json()
        assert loaded["ok"] is True
        assert loaded["slug"] == res["slug"]
        assert loaded["state"] == state

        r_missing = client.get("/api/ephemeris/view/not_found")
        assert r_missing.status_code == 404

    def test_target_name_normalization(self):
        from muscat_db.web import _normalize_target_name
        assert _normalize_target_name("V1298Tau") == "V1298TAU"
        assert _normalize_target_name("V1298Tau_b") == "V1298TAU"
        assert _normalize_target_name("V1298Tauc") == "V1298TAU"
        assert _normalize_target_name("TOI02016.03") == "TOI2016"
        assert _normalize_target_name("TOI-4600") == "TOI4600"
        assert _normalize_target_name("TOI-6109") == "TOI6109"
        assert _normalize_target_name("TOI06109.01") == "TOI6109"
        assert _normalize_target_name("TOI06109.02") == "TOI6109"
        assert _normalize_target_name("TOI 06109 b") == "TOI6109"
        assert _normalize_target_name("TOI-179b_231015 J025710-560913") == "TOI179"
        # An underscore can be part of a legitimate TOI spelling; only the
        # recognized date + coordinate decoration may be removed.
        assert _normalize_target_name("TOI_2457") == "TOI2457"
        assert _normalize_target_name("HIP 67522") == "HIP67522"

    def test_target_name_normalization_keeps_au_mic_intact(self):
        """AU Mic (AU Microscopii) ends in 'C' -- the constellation
        abbreviation, not a planet letter -- which the trailing-letter-strip
        heuristic below would otherwise mistake for one (as it correctly does
        for V1298Tauc above). Every raw spelling must normalize the same way
        without needing a per-object target_overrides row, or two different
        raw OBJECT spellings of the same star silently diverge."""
        from muscat_db.web import _normalize_target_name

        assert _normalize_target_name("AU Mic") == "AUMIC"
        assert _normalize_target_name("AUMic") == "AUMIC"
        assert _normalize_target_name("AU-Mic") == "AUMIC"
        assert _normalize_target_name("au mic") == "AUMIC"

    def test_target_name_normalization_does_not_reinterpret_malformed_tois(self):
        from muscat_db.web import _normalize_target_name

        assert _normalize_target_name("TOI06209-01") == "TOI0620901"
        assert _normalize_target_name("TOI2106.01--exp0") == "TOI2106.01EXP0"
        assert _normalize_target_name("TOI3915TRACK") == "TOI3915TRACK"

    def test_resolve_lco_key_project_name(self):
        """LCO key-project OBJECT/target names decorate a primary designation
        with a parenthesized alias, e.g. "TIC245728942.01(TOI5012.01)" (the
        exact format from the reported bug). Treated as one token the
        leading TIC digit run defeats every TOI-number regex downstream, so
        this must split the two halves and prefer whichever is TOI-shaped.
        """
        from muscat_db.catalog import resolve_lco_key_project_name

        assert resolve_lco_key_project_name("TIC245728942.01(TOI5012.01)") == "TOI5012.01"
        # Order-independent: the TOI-shaped half can lead too.
        assert resolve_lco_key_project_name("TOI5012.01(TIC245728942.01)") == "TOI5012.01"
        # Spacing inside the decoration doesn't matter.
        assert resolve_lco_key_project_name("TIC 245728942.01 (TOI 5012.01)") == "TOI 5012.01"
        # Neither half TOI-shaped: falls back to the primary half, never the
        # undigestible compound string.
        assert resolve_lco_key_project_name("TIC245728942(WASP-999)") == "TIC245728942"
        # No parenthetical at all: a no-op (just stripped).
        assert resolve_lco_key_project_name("  TOI-5012.01  ") == "TOI-5012.01"
        assert resolve_lco_key_project_name("") == ""

    def test_resolve_archive_coords_simbad_fallback_strips_lco_decoration(self, monkeypatch, tmp_path):
        """The SIMBAD/Sesame fallback rejects an LCO-decorated compound name
        outright (parens aren't valid identifier syntax) and, unlike a bare
        TIC ID, also rejects a TOI candidate suffix -- verified empirically:
        "TOI-5012.01" 404s, "TOI-5012" resolves. Use bogus TIC/TOI numbers so
        the local catalog CSVs (which do carry the real TOI-5012.01) never
        match and this actually reaches the SIMBAD fallback.
        """
        from muscat_db import catalog

        # Point the local catalog lookups at an empty data dir so this can't
        # accidentally pass via a real (or coincidental) local CSV match.
        (tmp_path / "data").mkdir()
        monkeypatch.setattr(catalog, "HERE", tmp_path / "src" / "muscat_db")
        catalog._CATALOG_CACHE.clear()

        seen_names = []

        def fake_resolve(name):
            seen_names.append(name)
            return (10.0, -20.0)

        monkeypatch.setattr("muscat_db.exposure.resolve_target_coords", fake_resolve)

        result = catalog._resolve_archive_coords("TIC999999999.01(TOI99999.01)")

        assert result == (10.0, -20.0, "simbad")
        assert seen_names == ["TOI99999"]

    def test_target_name_normalization_resolves_lco_key_project_decoration(self):
        """_normalize_target_name must resolve the same decorated compound
        name (see test_resolve_lco_key_project_name) to the TOI-catalog
        comparison key, not leave it as an unmatchable literal string --
        this is what every catalog cross-match in catalog.py keys off.
        """
        from muscat_db.web import _normalize_target_name

        assert _normalize_target_name("TIC245728942.01(TOI5012.01)") == "TOI5012"
        assert _normalize_target_name("TOI5012.01(TIC245728942.01)") == "TOI5012"
        assert _normalize_target_name("TIC 245728942.01 (TOI 5012.01)") == "TOI5012"
        assert _normalize_target_name("TIC245728942(WASP-999)") == "TIC245728942"


class TestLaunchBands:
    """A launch requests only bands with frames, because prose2 >= 3.10 counts
    a requested band with no frames as failed and ends in PARTIAL FAILURE (#513)."""

    @pytest.fixture
    def client(self, prose_dir, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        monkeypatch.setenv("MUSCAT_DB_PATH", str(tmp_path / "muscat.db"))
        from muscat_db.web import app
        with TestClient(app) as c:
            yield c

    @staticmethod
    def _frames(tmp_path, inst, date, target, rows):
        """Insert frames from ``(filename, filter)`` or ``(filename, filter, read_mode)`` rows."""
        import sqlite3
        with sqlite3.connect(tmp_path / "muscat.db") as conn:
            conn.executemany(
                "INSERT INTO frames (instrument, obsdate, ccd, filename, object, filter, read_mode) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(inst, date, 0, row[0], target, row[1], row[2] if len(row) > 2 else None) for row in rows],
            )

    def _two_elp_telescopes(self, tmp_path):
        # Two telescopes at one site on one night, each in its own filter.
        self._frames(tmp_path, "sinistro", "250710", "HIP67522", [
            ("elp1m008-fa05-20250710-0010-e91", "zs"),
            ("elp1m006-fa03-20250710-0011-e91", "gp"),
        ])

    def _command(self, client, inst, date, target, options):
        r = client.post("/api/photometry/command", json={
            "inst": inst, "date": date, "target": target, "test_run": False, "options": options,
        })
        assert r.status_code == 200
        return r.json()

    @staticmethod
    def _bands(command):
        import shlex
        args = shlex.split(command)
        i = args.index("--bands") + 1
        bands = []
        while i < len(args) and not args[i].startswith("--"):
            bands.append(args[i])
            i += 1
        return bands

    def test_default_bands_follow_the_chosen_telescope(self, client, tmp_path):
        self._two_elp_telescopes(tmp_path)
        body = self._command(client, "sinistro", "250710", "HIP67522", {"site": "elp", "telescope": "1m0-08"})
        assert body["error"] is None
        assert self._bands(body["command"]) == ["zs"]

    def test_requested_band_without_frames_is_dropped(self, client, tmp_path):
        self._two_elp_telescopes(tmp_path)
        body = self._command(client, "sinistro", "250710", "HIP67522",
                             {"bands": ["gp", "zs"], "site": "elp", "telescope": "1m0-08"})
        assert body["error"] is None
        assert self._bands(body["command"]) == ["zs"]

    def test_refused_when_no_requested_band_has_frames(self, client, tmp_path):
        self._two_elp_telescopes(tmp_path)
        body = self._command(client, "sinistro", "250710", "HIP67522",
                             {"bands": ["gp"], "site": "elp", "telescope": "1m0-08"})
        assert "no frames in gp" in body["error"]
        assert "observed bands: zs" in body["error"]

    def test_launch_is_refused_before_anything_starts(self, client, tmp_path):
        self._two_elp_telescopes(tmp_path)
        result = phot.start_run("sinistro", "250710", "HIP67522",
                                {"bands": ["gp", "rp"], "site": "elp", "telescope": "1m0-08"})
        assert result["ok"] is False
        assert "no frames in gp, rp" in result["error"]

    def test_bands_follow_the_chosen_read_mode(self, client, tmp_path):
        # prose2 keeps only the chosen --mode's frames, so the other mode's filter has none.
        self._frames(tmp_path, "sinistro", "250710", "HIP67522", [
            ("elp1m008-fa05-20250710-0010-e91", "gp", "full_frame"),
            ("elp1m008-fa05-20250710-0011-e91", "zs", "central_2k_2x2"),
        ])
        body = self._command(client, "sinistro", "250710", "HIP67522",
                             {"site": "elp", "telescope": "1m0-08", "mode": "full_frame"})
        assert body["error"] is None
        assert self._bands(body["command"]) == ["gp"]

    def test_selection_without_frames_is_refused(self, client, tmp_path):
        # The obslog knows the night, so an empty selection is an error, not a fallback.
        self._two_elp_telescopes(tmp_path)
        options = {"site": "elp", "telescope": "1m0-05"}
        body = self._command(client, "sinistro", "250710", "HIP67522", options)
        assert body["error"] == "no frames for HIP67522 on 250710 with elp 1m0-05"
        result = phot.start_run("sinistro", "250710", "HIP67522", options)
        assert result == {"ok": False, "error": "no frames for HIP67522 on 250710 with elp 1m0-05"}

    def test_frames_of_denied_proposals_do_not_count(self, client, tmp_path):
        import sqlite3
        self._frames(tmp_path, INST, DATE, TARGET, [("a.fits", "g"), ("b.fits", "z_s")])
        with sqlite3.connect(tmp_path / "muscat.db") as conn:
            conn.execute("UPDATE frames SET proposal_id = 'SECRET-1' WHERE filename = 'b.fits'")
        assert phot.observed_bands(INST, DATE, TARGET) == ["gp", "zs"]
        assert phot.observed_bands(INST, DATE, TARGET, denied=frozenset({"SECRET-1"})) == ["gp"]

    def test_requested_aliases_become_the_observed_band(self, client, tmp_path):
        # FILTER gp frames resolve to gp in prose2, so a requested g must not reach the command as g.
        self._frames(tmp_path, INST, DATE, TARGET, [("a.fits", "gp"), ("b.fits", "rp")])
        body = self._command(client, INST, DATE, TARGET, {"bands": ["g"]})
        assert body["error"] is None
        assert self._bands(body["command"]) == ["gp"]
        body = self._command(client, INST, DATE, TARGET, {"bands": ["g", "gp", "r"], "ref_band": "g"})
        assert body["error"] is None
        assert self._bands(body["command"]) == ["gp", "rp"]
        assert "--ref_band gp" in body["command"]

    def test_muscat_night_without_one_camera(self, client, tmp_path):
        self._frames(tmp_path, INST, DATE, TARGET, [("a.fits", "g"), ("b.fits", "r"), ("c.fits", "i")])
        body = self._command(client, INST, DATE, TARGET, {})
        assert body["error"] is None
        assert self._bands(body["command"]) == ["gp", "rp", "ip"]

    def test_night_without_obslog_filters_keeps_the_defaults(self, client, tmp_path):
        self._frames(tmp_path, INST, DATE, TARGET, [("a.fits", None)])
        body = self._command(client, INST, DATE, TARGET, {})
        assert body["error"] is None
        assert self._bands(body["command"]) == ["gp", "rp", "ip", "zs"]


class TestTransitFitJobs:
    def test_sync_jobs_marks_invalid_pending_target_error(self, monkeypatch):
        from muscat_db import transit_fit as fit

        pending_job = {
            "key": "transit_fit:muscat3/250717/evil..target",
            "type": "transit_fit",
            "inst": "muscat3",
            "date": "250717",
            "target": "evil..target",
            "state": "pending",
            "started_at": 1.0,
            "params": "{}",
        }
        saved = []
        monkeypatch.setattr("muscat_db.database.get_persisted_jobs", lambda: [pending_job])
        monkeypatch.setattr(
            "muscat_db.database.get_pending_persisted_jobs",
            lambda type_: [pending_job] if type_ == "transit_fit" else [],
        )
        monkeypatch.setattr("muscat_db.database.save_job", lambda **kwargs: saved.append(kwargs))
        monkeypatch.setattr(fit, "_FIT_JOBS", {})

        fit.sync_jobs()

        assert saved[-1]["state"] == "error"
        assert saved[-1]["target"] == "evil..target"
        assert saved[-1]["error_desc"] == "Invalid target"


class TestTransitFitOptions:
    def test_validate_fit_options_success(self):
        from muscat_db.transit_fit import validate_fit_options
        
        # Valid single planet
        opts_single = {
            "planets": "b",
            "teff": "5000",
            "period": "1.23",
            "period_unc": "0.01",
        }
        assert validate_fit_options(opts_single) is None
        
        # Valid multiple planets
        opts_multi = {
            "planets": "b,c",
            "teff": "5000",
            "period_b": "1.23",
            "period_unc_b": "0.01",
            "period_c": "4.56",
            "period_unc_c": "0.02",
        }
        assert validate_fit_options(opts_multi) is None

    def test_validate_fit_options_failure(self):
        from muscat_db.transit_fit import validate_fit_options

        # Invalid planet format
        assert "planets must be single letters" in validate_fit_options({"planets": "b,c2"})
        
        # Invalid stellar parameter (negative Teff)
        assert "Teff (K) must be greater than 0" in validate_fit_options({
            "planets": "b",
            "teff": "-100",
        })

        # Invalid stellar parameter (non-numeric logg)
        assert "log g must be a number" in validate_fit_options({
            "planets": "b",
            "logg": "abc",
        })

        # Invalid planetary parameter (negative period on first planet)
        assert "Period (days) (planet b) must be greater than 0" in validate_fit_options({
            "planets": "b,c",
            "period_b": "-1.23",
        })

        # Invalid planetary parameter (non-numeric period on second planet)
        assert "Period (days) (planet c) must be a number" in validate_fit_options({
            "planets": "b,c",
            "period_c": "xyz",
        })

        # Invalid Rp/R* (>= 1)
        assert "Rp/R* (planet c) must be less than 1" in validate_fit_options({
            "planets": "b,c",
            "ror_c": "1.2",
        })

    def test_write_fit_inputs(self, tmp_path):
        from muscat_db.transit_fit import _write_fit_inputs
        import yaml
        
        csv_file = tmp_path / "target_muscat3_260613_gp.csv"
        csv_file.write_text("time,flux,error")
        
        options = {
            "planets": "b,c",
            "teff": "5500",
            "teff_unc": "120",
            "period_b": "2.5",
            "period_unc_b": "0.02",
            "period_c": "5.0",
            "period_unc_c": "0.05",
            "t0_b": "2450000.1",
            "t0_unc_b": "0.001",
            "t0_c": "2450000.2",
            "t0_unc_c": "0.002",
        }
        
        rdir = tmp_path / "run_dir"
        rdir.mkdir()
        
        _write_fit_inputs(rdir, "muscat3", "260613", "target", [csv_file], options)
        
        # Verify files created
        assert (rdir / "fit.yaml").is_file()
        assert (rdir / "sys.yaml").is_file()
        assert (rdir / csv_file.name).is_file()
        
        # Load fit.yaml and verify
        with open(rdir / "fit.yaml") as f:
            fit_data = yaml.safe_load(f)
        assert fit_data["planets"] == "bc"
        
        # Load sys.yaml and verify
        with open(rdir / "sys.yaml") as f:
            sys_data = yaml.safe_load(f)
            
        assert sys_data["star"]["teff"] == [5500.0, 120.0]
        assert "b" in sys_data["planets"]
        assert "c" in sys_data["planets"]
        assert sys_data["planets"]["b"]["period"] == [2.5, 0.02]
        assert sys_data["planets"]["c"]["period"] == [5.0, 0.05]
        assert sys_data["planets"]["b"]["t0"] == [2450000.1, 0.001]
        assert sys_data["planets"]["c"]["t0"] == [2450000.2, 0.002]


# ── real example output (optional) ───────────────────────────────────────────

@pytest.mark.skipif(not REAL_EXAMPLE.is_dir(), reason="example output not mounted")
class TestRealExample:
    def test_real_outputs_classified(self):
        # Uses the default MUSCAT_PROSE_DIR ($HOME/ql/prose).
        os.environ.pop("MUSCAT_PROSE_DIR", None)
        # Discover the run_id (the data may live in _runs/<target>/default/)
        runs_dir = REAL_EXAMPLE / "_runs" / TARGET
        run_id = "default" if (runs_dir / "default").is_dir() else None
        out = phot.list_outputs(INST, DATE, TARGET, run_id=run_id)
        assert out["has_any"]
        assert {"lightcurves", "covariates", "stacks"}.issubset(set(out["summary"]))
        assert list(out["bands"]) == BANDS
        assert out["npz"] is not None
        assert out["npz"].startswith(f"{TARGET}_{INST}_")
        assert out["npz"].endswith(f"_{DATE}.npz")


class TestBandsFromFilters:
    def test_canonicalizes_muscat_filters(self):
        # raw obslog FILTER values (g, r, i, z_s) -> prose --bands tokens.
        assert phot.bands_from_filters(["g", "r", "i", "z_s"]) == ["gp", "rp", "ip", "zs"]

    def test_sinistro_passthrough_and_order(self):
        # Unknown filters (R, V) have no alias and pass through unchanged;
        # known broadbands are ordered first, extras keep first-seen order.
        assert phot.bands_from_filters(["R", "rp", "V", "gp"]) == ["gp", "rp", "R", "V"]

    def test_narrowbands_preserved(self):
        assert phot.bands_from_filters(["g_narrow", "Na_D"]) == ["g_narrow", "Na_D"]

    def test_dedupes_aliased_duplicates(self):
        assert phot.bands_from_filters(["g", "gp"]) == ["gp"]

    def test_empty_and_blank(self):
        assert phot.bands_from_filters([]) == []
        assert phot.bands_from_filters(["", None]) == []


class TestTargetCoordFlag:
    """``--target_coord`` argument construction, including the argparse guard.

    The guard exists for prose, which runs on Python 3.11, where argparse reads a
    bare ``-45:00:42`` as a flag and fails ``--target_coord``'s ``nargs=2``. From
    3.12 the same input parses fine, and muscat-db itself requires 3.12, so the
    bug cannot be reproduced by round-tripping through argparse here. These
    assert on the emitted token instead, which is the part muscat-db controls.
    """

    def test_negative_declination_is_space_prefixed(self):
        cmd = phot.build_command(
            "muscat3", "260101", "TOI-1",
            options={"target_coord": "15:13:47.515 -45:00:42.12"},
        )
        i = cmd.index("--target_coord")
        assert cmd[i + 1] == "15:13:47.515"
        assert cmd[i + 2] == " -45:00:42.12"

    def test_positive_declination_is_unchanged(self):
        cmd = phot.build_command(
            "muscat3", "260101", "TOI-1",
            options={"target_coord": "07:13:56 +48:18:35"},
        )
        i = cmd.index("--target_coord")
        assert cmd[i + 2] == "+48:18:35"

    def test_decimal_degrees_negative_declination(self):
        cmd = phot.build_command(
            "muscat3", "260101", "TOI-1",
            options={"target_coord": "108.5 -45.01"},
        )
        i = cmd.index("--target_coord")
        assert cmd[i + 2] == " -45.01"


class TestKeyProjectDecoratedTargetCoord:
    """An LCO key-project OBJECT name decorates a primary designation with a
    parenthesized alias, e.g. "TIC460950389.01(TOI6715.01)" -- neither MAST
    nor Simbad (inside prose2) can resolve that compound string to a sky
    position, so every real run for such a target aborted with an uncaught
    ResolverError (see /photometry?inst=sinistro&date=240417&target=...).

    build_command() must not hand prose2 a name it cannot resolve on its
    own; it should resolve coordinates itself (the same offline-catalog-first
    path already used elsewhere) and pass them via --target_coord, bypassing
    prose2's name resolution rather than widening it to understand an
    LCO/muscat-db-specific convention.
    """

    DECORATED = "TIC460950389.01(TOI6715.01)"

    @pytest.fixture(autouse=True)
    def _no_offline_catalog_hit(self, monkeypatch):
        # The offline pass runs before the stubbed remote resolver. CI downloads
        # data/, which lists TOI6715.01, so without this the outcome would depend
        # on whether the catalog CSVs are present.
        from muscat_db import catalog

        monkeypatch.setattr(catalog, "_query_target_coordinates", lambda name: None)

    def test_auto_resolves_coord_for_decorated_name(self, monkeypatch):
        monkeypatch.setattr(
            phot, "_resolve_archive_coords",
            lambda name: (159.157968, -64.798231, "toi"),
        )
        cmd = phot.build_command("sinistro", "240417", self.DECORATED)
        assert "--target_name" in cmd
        assert cmd[cmd.index("--target_name") + 1] == self.DECORATED
        i = cmd.index("--target_coord")
        assert cmd[i + 1] == "159.157968"
        # Space-prefixed per the existing negative-declination argparse guard.
        assert cmd[i + 2] == " -64.798231"

    def test_explicit_target_coord_option_wins_over_auto_resolve(self, monkeypatch):
        def _boom(name):
            raise AssertionError("must not auto-resolve when target_coord is given")

        monkeypatch.setattr(phot, "_resolve_archive_coords", _boom)
        cmd = phot.build_command(
            "sinistro", "240417", self.DECORATED,
            options={"target_coord": "159.157968 -64.798231"},
        )
        i = cmd.index("--target_coord")
        assert cmd[i + 1] == "159.157968"

    def test_decorated_name_is_resolved_as_given(self, monkeypatch):
        # A decoration is not a planet letter: the whole name goes to the
        # resolver, which tries each of its halves.
        calls = []
        monkeypatch.setattr(phot, "_resolve_archive_coords", lambda name: calls.append(name))
        phot.build_command("sinistro", "240417", self.DECORATED)
        assert calls == [self.DECORATED]

    def test_unresolvable_decorated_name_falls_back_to_name_only(self, monkeypatch):
        monkeypatch.setattr(phot, "_resolve_archive_coords", lambda name: None)
        cmd = phot.build_command("sinistro", "240417", self.DECORATED)
        assert "--target_coord" not in cmd
        assert cmd[cmd.index("--target_name") + 1] == self.DECORATED
