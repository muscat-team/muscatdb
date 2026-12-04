import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class InstrumentConfig:
    name: str
    nccd: int
    data_subdir: str
    prefix: str
    ep_names: list[str | tuple[str, ...]] | None = None
    keys: list[str] = field(default_factory=list)
    csv_header: str = ""
    has_pa: bool = False
    focus_label: str = "FOCUS (mm)"
    airmass_key: str = "SECZ"
    use_alt_ut_key: bool = False
    # Whether frames from this instrument carry a plate-solved WCS. False for
    # muscat/muscat2: their header RA/Dec is only the TCS's own belief about
    # where it was pointed, never independently verified against the sky.
    has_wcs: bool = True
    # Header TELID prefixes this instrument's frames carry ("1m0" for sinistro).
    # Only for instruments whose data directory is not narrowed by a filename
    # prefix: a frame from another telescope filed in that directory (a whole-
    # night archive download) would otherwise be scanned as this instrument. A
    # frame with no TELID is kept; an absent keyword is not evidence.
    telescope_prefixes: tuple[str, ...] = ()

    @property
    def data_dir(self) -> str:
        """Absolute raw-data directory below the configured common root."""
        subdir = Path(self.data_subdir)
        if subdir.is_absolute():
            return str(subdir)
        root = Path(os.environ.get("MUSCAT_DATA_DIR", "/data")).expanduser()
        return str(root / subdir)


MUSCAT = InstrumentConfig(
    name="muscat",
    nccd=3,
    data_subdir="MuSCAT",
    prefix="MSCT",
    keys=["OBJECT", "MJD-STRT", "EXP-STRT", "EXPTIME", "SPDTAB", "FILTER", "RA", "DEC", "SECZ", "FOC-VAL", "INST-PA"],
    csv_header="FRAME,OBJECT,JD-STRT,UT-STRT,EXPTIME (s),READ_MODE,FILTER,RA,DEC,SECZ,FOCUS (mm),PA (deg)",
    has_pa=True,
    focus_label="FOCUS (mm)",
    airmass_key="SECZ",
    use_alt_ut_key=False,
    has_wcs=False,
)

MUSCAT2 = InstrumentConfig(
    name="muscat2",
    nccd=4,
    data_subdir="MuSCAT2",
    prefix="MCT2",
    keys=["OBJECT", "MJD-STRT", "EXP-STRT", "EXPTIME", "SPDTAB", "FILTER", "RA", "DEC", "AIRMASS", "FOC-VAL", "INST-PA"],
    csv_header="FRAME,OBJECT,JD-STRT,UT-STRT,EXPTIME (s),READ_MODE,FILTER,RA,DEC,AIRMASS,FOCUS (um),PA (deg)",
    has_pa=True,
    focus_label="FOCUS (um)",
    airmass_key="AIRMASS",
    use_alt_ut_key=False,
    has_wcs=False,
)

# CCD3 is the z-band channel. Its camera was ``ep01`` on the three nights
# 210110, 210127 and 210210 and ``ep05`` from 210317 on; ep02 (r), ep03 (i) and
# ep04 (g) never changed (checked against the FILTER of every ingested frame,
# #197). Listing both keeps CCD0-2 as the same channels on every night, where a
# date-dependent shift would have renumbered them. Same approach as muscat4's
# ep10 -> ep09 below.
_MUSCAT3_CCD3_EP_NEW = "ep05"
_MUSCAT3_CCD3_EP_OLD = "ep01"

MUSCAT3 = InstrumentConfig(
    name="muscat3",
    nccd=4,
    data_subdir="MuSCAT3",
    prefix="ogg2m001-",
    ep_names=["ep02", "ep03", "ep04", (_MUSCAT3_CCD3_EP_NEW, _MUSCAT3_CCD3_EP_OLD)],
    keys=["OBJECT", "MJD-OBS", "UTSTART", "EXPTIME", "CONFMODE", "FILTER", "RA", "DEC", "AIRMASS", "FOCPOSN", "PROPID", "REQNUM"],
    csv_header="FRAME,OBJECT,JD-STRT,UT-STRT,EXPTIME (s),READ_MODE,FILTER,RA,DEC,AIRMASS,FOCUS (mm),PROPID,REQNUM",
    has_pa=False,
    focus_label="FOCUS (mm)",
    airmass_key="AIRMASS",
    use_alt_ut_key=True,
)

# CCD3 was renamed ep10 -> ep09 partway through muscat4's history (see #157).
# Matching both keeps a plain scan finding pre-rename dates' existing files,
# instead of a --force rescan seeing zero matches and overwriting a correct
# CSV with an empty one.
_MUSCAT4_CCD3_EP_NEW = "ep09"
_MUSCAT4_CCD3_EP_OLD = "ep10"

MUSCAT4 = InstrumentConfig(
    name="muscat4",
    nccd=4,
    data_subdir="MuSCAT4",
    prefix="coj2m002-",
    ep_names=["ep06", "ep07", "ep08", (_MUSCAT4_CCD3_EP_NEW, _MUSCAT4_CCD3_EP_OLD)],
    keys=["OBJECT", "MJD-OBS", "UTSTART", "EXPTIME", "CONFMODE", "FILTER", "RA", "DEC", "AIRMASS", "FOCPOSN", "PROPID", "REQNUM"],
    csv_header="FRAME,OBJECT,JD-STRT,UT-STRT,EXPTIME (s),READ_MODE,FILTER,RA,DEC,AIRMASS,FOCUS (mm),PROPID,REQNUM",
    has_pa=False,
    focus_label="FOCUS (mm)",
    airmass_key="AIRMASS",
    use_alt_ut_key=True,
)

SINISTRO = InstrumentConfig(
    name="sinistro",
    nccd=1,
    data_subdir="Sinistro",
    prefix="",
    ep_names=[""],
    keys=["OBJECT", "MJD-OBS", "UTSTART", "EXPTIME", "CONFMODE", "FILTER", "RA", "DEC", "AIRMASS", "FOCPOSN", "PROPID", "REQNUM"],
    csv_header="FRAME,OBJECT,JD-STRT,UT-STRT,EXPTIME (s),READ_MODE,FILTER,RA,DEC,AIRMASS,FOCUS (mm),PROPID,REQNUM",
    has_pa=False,
    focus_label="FOCUS (mm)",
    airmass_key="AIRMASS",
    use_alt_ut_key=True,
    telescope_prefixes=("1m0",),
)

# LCO 0.4m network. Archival-only: SBIG STL-6303 CCDs, retired -- no LCO API
# instrument_type code exists today (confirmed against the live
# https://observe.lco.global/api/instruments/ list), so it cannot be
# scheduled, only downloaded/reduced from the archive. Header key set and
# specs (read_noise/gain/pixel_scale) verified on real /data/SBIGSTL6303
# BANZAI e91 headers.
SBIG = InstrumentConfig(
    name="sbig",
    nccd=1,
    data_subdir="SBIGSTL6303",
    prefix="",
    ep_names=[""],
    keys=["OBJECT", "MJD-OBS", "UTSTART", "EXPTIME", "CONFMODE", "FILTER", "RA", "DEC", "AIRMASS", "FOCPOSN", "PROPID", "REQNUM"],
    csv_header="FRAME,OBJECT,JD-STRT,UT-STRT,EXPTIME (s),READ_MODE,FILTER,RA,DEC,AIRMASS,FOCUS (mm),PROPID,REQNUM",
    has_pa=False,
    focus_label="FOCUS (mm)",
    airmass_key="AIRMASS",
    use_alt_ut_key=True,
)

# LCO 0.4m network. Current/live: QHY600 CMOS on DeltaRho 350 (replaced
# SBIG). Schedulable today (instrument_type "0M4-SCICAM-QHY600", confirmed
# via LCO's live configdb). Header key set confirmed against a real
# archived frame (coj0m416-sq36-20260804-0098-e91.fits.fz).
QHY600 = InstrumentConfig(
    name="qhy600",
    nccd=1,
    data_subdir="QHY600CMOS",
    prefix="",
    ep_names=[""],
    keys=["OBJECT", "MJD-OBS", "UTSTART", "EXPTIME", "CONFMODE", "FILTER", "RA", "DEC", "AIRMASS", "FOCPOSN", "PROPID", "REQNUM"],
    csv_header="FRAME,OBJECT,JD-STRT,UT-STRT,EXPTIME (s),READ_MODE,FILTER,RA,DEC,AIRMASS,FOCUS (mm),PROPID,REQNUM",
    has_pa=False,
    focus_label="FOCUS (mm)",
    airmass_key="AIRMASS",
    use_alt_ut_key=True,
)

INSTRUMENTS: dict[str, InstrumentConfig] = {
    "muscat": MUSCAT,
    "muscat2": MUSCAT2,
    "muscat3": MUSCAT3,
    "muscat4": MUSCAT4,
    "sinistro": SINISTRO,
    "sbig": SBIG,
    "qhy600": QHY600,
}

# Pseudo-instrument for light curves uploaded from pipelines muscat-db does not
# run (issue #382). Not in INSTRUMENTS: it has no frames, no telescope file and
# no photometry, only products under ``<prose output>/external/<date>/_runs/``
# that the transit fit can select. The facility and filter live in each
# product's record.
EXTERNAL_INSTRUMENT = "external"


def get_instrument(name: str) -> InstrumentConfig:
    inst = INSTRUMENTS.get(name)
    if inst is None:
        msg = f"Unknown instrument '{name}'. Choose from: {', '.join(INSTRUMENTS)}"
        raise ValueError(msg)
    return inst


# Shared obslog CSV base. Read here (and by prose2's _detect_narrow_bands) from
# MUSCAT_OBSLOG_DIR so both repos agree and it can be pointed at a shared mount
# during the celery/redis multi-server migration. .env is loaded in __init__ before
# this module is imported, so the override is picked up. Must be a shared path
# (NOT $HOME-derived) -- every worker + the web host read the same obslogs.
OBSLOG_BASE = os.environ.get(
    "MUSCAT_OBSLOG_DIR", str(Path.home() / "muscat" / "obslog")
)
