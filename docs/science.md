# Science

## Overview

A comprehensive scientific platform for managing and analyzing multi-band astronomical observation data, primarily focused on exoplanet transit observations. It integrates sophisticated pipelines for photometry, transit fitting, and ephemeris analysis, alongside tools for observation planning and catalog browsing. Designed for active research, enabling rapid data reduction, robust model fitting, and scientific discovery across a fleet of robotic telescopes.

---

## Core Scientific Disciplines & Problem Domains

| Discipline | Focus |
|---|---|
| **Exoplanet Transit Photometry** | Extraction of high-precision lightcurves from FITS images, differential photometry, optimal aperture selection, and systematic noise reduction. |
| **Exoplanet Transit Fitting** | Bayesian inference of exoplanet and stellar parameters from lightcurves using MCMC sampling, including limb darkening and astrophysical noise modeling. |
| **Ephemeris Analysis (O-C / TTVs)** | Characterization of transit timing variations (TTVs) and observed-minus-calculated (O-C) diagrams to detect perturbing bodies or orbital dynamics. |
| **Field-of-View (FOV) Optimization** | Maximization of comparison star coverage for differential photometry through intelligent telescope pointing and position angle optimization. |
| **Exposure Time Calculation** | Prediction of signal-to-noise ratios (S/N) and optimal exposure durations based on instrument characteristics and target properties. |
| **Astronomical Catalog Integration** | Cross-matching observations with professional catalogs (Gaia, NASA Exoplanet Archive, TOI) for target identification, stellar parameters, and contamination assessment. |
| **Time-Series Analysis** | Techniques for handling and analyzing time-domain astronomical data, including barycentric corrections and periodogram analysis. |

---

## Key Scientific Algorithms & Models

| Algorithm/Model | Purpose | Details & Methodology |
|---|---|---|
| **Photometry Reduction (prose2)** | Transforms raw FITS frames into calibrated lightcurves. | - **Band Grouping**: Sorting frames by filter (gp, rp, ip, zs, narrowbands).<br>- **Reference Frame Selection**: Positional or quality-based selection of a high-quality reference frame for alignment (e.g., sharpest FWHM, low airmass).<br>- **Source Detection**: Identifying point sources on reference frames (e.g., using Gaussian PSF fitting).<br>- **Target Identification**: WCS matching against MAST/SIMBAD coordinates.<br>- **Gaia-based Aperture Sizing**: Dynamic adjustment of aperture and annulus radii to avoid contaminating sources based on Gaia DR3.<br>- **Parallel Reduction**: Efficient processing of frames (trimming, Gaussian modeling, Twirl alignment, centroid tuning, flux extraction).<br>- **Differential Photometry (Broeg et al. 2005)**: Iterative, optimal selection and weighting of comparison stars using robust scale estimators (MAD) to minimize lightcurve scatter.<br>- **BJD Time Correction**: Conversion from JD-UTC to BJD-TDB using `astropy.time` or `barycorrpy` for high-precision timing. |
| **Transit Fitting (timer)** | Infers exoplanet and host star parameters from transit lightcurves. | - **Bayesian Inference**: Utilizes `PyMC` with the NUTS (No-U-Turn Sampler) algorithm for efficient MCMC sampling.<br>- **Transit Models**: Uses `exoplanet.LimbDarkLightCurve` to compute the transit light curve for each band, accounting for exposure time.<br>- **Limb Darkening**: The two quadratic limb-darkening coefficients for each band can be fixed or sampled.<br>- **Systematics Models**: Linear regression or Gaussian Processes (GP) to model instrumental or atmospheric systematics.<br>- **Pre-optimization**: L-BFGS algorithm for Maximum A Posteriori (MAP) estimation to initialize MCMC chains.<br>- **Parameter Priors**: Incorporates stellar parameters (Teff, logg, metallicity) and planetary priors (period, T0, duration, impact parameter) from catalogs or user input. |
| **TTV Fitting (harmonic)** | Analyzes transit timing variations for perturbing bodies. | - **Multi-harmonic Model**: Implements the Lithwick, Xie & Wu (2012) near-resonant TTV model.<br>- **MCMC Sampling**: Employs `emcee` (ensemble MCMC sampler) for posterior sampling.<br>- **Configuration**: Uses `config.ini` to define TTV amplitudes, super-periods, phase references, and options for non-transiting outer planets or phase offsets.<br>- **Input Assembly**: Transit centers (`Tc`, `tc_unc`, epoch) derived from O-C analysis are used as input. |
| **FOV Optimization (fov.py)** | Identifies optimal telescope pointing for photometry. | - **Grid-Search**: Systematically varies pointing offsets (east, north) and position angles (PA) to maximize comparison star coverage.<br>- **Star Scoring Heuristics**: Ranks potential comparison stars based on magnitude offset, color similarity, and blending from Gaia DR3.<br>- **Observability Check**: Validates target visibility based on site latitude limits and altitude constraints. |
| **Exposure Time Calculation (exposure.py)** | Determines optimal exposure settings for desired S/N. | - **Empirical Coefficients**: Relies on instrument-specific, band-dependent, and focus-dependent calibration coefficients.<br>- **S/N Estimation**: Calculates expected S/N for a given exposure time or vice-versa.<br>- **Saturation Check**: Flags exposures risking detector saturation based on CCD full-well limits. |

---

## Data Sources & Scientific Input

| Source | Type | Purpose |
|---|---|---|
| **FITS Files (raw/calibrated)** | Image data | Primary input for photometry, containing raw astronomical observations. |
| **Observation Logs (CSV)** | Metadata | Extracted FITS header information (object, instrument, date, filter, coordinates, exposure time). Used for database indexing and job scheduling. |
| **Gaia DR3 Catalog** | Stellar catalog | Used for FOV optimization (comparison star selection, contamination assessment) and WCS matching. |
| **NASA Exoplanet Archive** | Exoplanet catalog | Provides ephemeris, stellar, and planetary parameters for transit fitting priors, and transit/visibility verification. |
| **TESS Objects of Interest (TOI) Catalog** | Exoplanet candidate catalog | Provides candidate ephemeris and stellar parameters for transit fitting priors and target browsing. |
| **LCO Observation Portal API** | Operational data | Real-time telescope scheduling, observation request validation (IPP), and archive download manifest. |
| **nova.astrometry.net API** | WCS solution service | External plate-solving for FITS images lacking WCS headers (e.g., MuSCAT, MuSCAT2). |

---

## Photometry target coordinates

Coordinates entered on the photometry page take precedence. Otherwise, muscat-db
checks the offline NASA/TOI catalogs, trying the host-star name before the original
OBJECT name (for example, `DS Tuc` before `DS Tuc b`). Local positions remain
available even when the remote resolver is busy. Remote resolution has one
three-second wait budget across names and spelling variants. Successful remote
positions are cached; misses are not, because the resolver cannot distinguish an
unknown name from a transport failure reliably.

Concurrent requests for the same target share one lookup. Each process admits at
most four remote lookup workers, with no backlog. An in-flight third-party call
can finish after the deadline, but further name/spelling attempts stop. If no
position is available in time, the original OBJECT name still goes to prose for
its existing fallback; the launch log does not repeat the failed lookup or claim
that a late coordinate result was passed to prose. Enter explicit coordinates
when a reduction must proceed without external name resolution.

## Target identification

prose2 3.10.0 checks the reference frame's WCS against Gaia before matching the
target, and tries to solve the frame against Gaia when that check fails. These
rules apply when neither a **Target ID** nor a position from another band selects
the source.

- If no detected source lies within 5 arcsec of the target coordinate, but a
  trusted WCS places that coordinate on the detector, prose2 adds a source there
  and reduces it. The run can therefore succeed without a detected target.
- A WCS is trusted when it passes the Gaia check. A solved BANZAI header
  (`WCSERR=0`) also qualifies for adding the target when Gaia cannot check it,
  for example during a Gaia outage. A WCS offset would then go unnoticed.
- The web interface does not flag such a run. Check the reference image, or look
  for `added_at_trusted_wcs` in `band_outcomes.json` in the run's results
  directory. The log reports `undetected target added at trusted WCS pixel`.
- Without a trusted on-detector position, prose2 can use the target position
  found in another band. If the target is still not located, the band fails.

**Target ID** (`--tID`) is the source number on the numbered reference chart.
With quality-based reference selection, some numbers can be missing from the
chart, and the value that adds the target at the target coordinate is the number
of sources detected in the anchor frame, not the number kept. Check a saved
Target ID against the new chart before reusing it.

## Photometry precision controls

The photometry page's **Precision** section exposes prose2's optional
comparison-star processing. Defaults retain the greedy ensemble, selection by
target scatter, and no per-star clipping. The controls persist per dataset and
**Use default settings** resets them.

- **All bright, consistent comparisons** uses flux weights over comparisons above
  the minimum comparison/target flux fraction (default 0.3), rejecting stars that
  disagree with the others. Explicit comparison IDs override ensemble selection.
- **Comparison check light curves** chooses the greedy ensemble size and aperture
  from the comparison stars and target error model, without optimizing on the
  target light curve or its transit.
- **Comparison-star clipping** interpolates outlying comparison samples before
  differencing, using a running-median window (default 11 frames). Blank disables
  it; 5 sigma is an example to evaluate. It does not clip the target, and is
  separate from raw-target clipping and post-processing of the final light curve.
- **Save per-star flux cube** retains every star's flux and error at every aperture
  in a separate `*_flux_datacube.npz` download after a full run. It can be large;
  reprocessing those arrays belongs to prose2, not this page.

Completed runs from prose2 3.8.0 onward also log the expected noise per band and save it in the main
NPZ archive. The page displays the photon, sky, read, comparison, and expected-total
terms alongside the achieved point-to-point scatter, in ppt, and their
dimensionless ratio. Missing or non-finite terms display as unavailable; older
runs without these diagnostics have no noise-budget table. This displays the
saved reduction's diagnostics, not a recalculation after post-processing or a
transit-fit uncertainty estimate.

The precision gains in #445 were measured for one faint, defocused target-night.
Use a new run name to compare settings; they are not a general improvement claim.
The untested FWHM-scaled annulus remains a manual choice under **Aperture &
Geometry**, with aperture radii and annulus both supplied in the selected unit.

## Scientific Validation & Reproducibility

| Aspect | Method / Tool | Description |
|---|---|---|
| **Code Testing** | `pytest` | Comprehensive unit and integration tests (including `@pytest.mark.slow` for full-pipeline runtime tests with real data) ensure algorithmic correctness and robustness. |
| **Diagnostic Plots** | `matplotlib`, `Plotly` | Generated automatically by science pipelines (prose2, timer, harmonic) for visual inspection of reduction quality, fit convergence, and residual analysis. Includes corner plots, trace plots, lightcurves, FWHM/airmass/centroid systematics. |
| **Provenance Tracking** | `meta.yaml` | Each pipeline run generates a `meta.yaml` file recording `muscat-db` and external pipeline (prose2, timer, harmonic) versions, full configuration options, and run parameters for full reproducibility. |
| **External Comparison** | Manual/Automated | Verification of transit and visibility predictions against established sources like the NASA Exoplanet Archive. Comparison of `timer` pipeline results with other transit fitting codes. |
| **Data Integrity** | Database schema constraints | Ensures consistency of observation metadata and analysis results. |

---

## Scientific Computing Environment

| Component | Technology |
|---|---|
| **Main Language** | **Python >=3.12** |
| **Core Scientific Libraries** | `astropy` (FITS, WCS, coordinates, time), `numpy`, `scipy` |
| **Astronomical Catalogs** | `astroquery` |
| **Bayesian Inference** | `PyMC` (for `timer`), `emcee` (for `harmonic`) |
| **Parallel Processing** | `prose.SequenceParallel` (multiprocessing workers for photometry) |
| **FITS File Handling** | `astropy.io.fits` |
| **Database** | SQLite3 (for metadata and job persistence) |
| **Environment Management** | `uv`, `conda` (for external science pipelines) |

---

## Scientific Architecture Characteristics

- **Modularity**: Core scientific algorithms are encapsulated in external, version-controlled repositories (`prose2`, `timer`, `harmonic`), enabling independent development and robust versioning.
- **Data-driven**: Workflow is driven by observational data (FITS files, CSV logs) and integrated astronomical catalogs.
- **Pipeline Orchestration**: `muscat-db` acts as an orchestration layer, invoking external science pipelines as subprocesses in isolated environments, capturing and tracking their outputs.
- **Reproducibility Focus**: Extensive provenance tracking and diagnostic outputs support scientific reproducibility.
- **Interactive Analysis**: Web GUI provides interactive tools for ephemeris analysis, FOV optimization, and catalog browsing, facilitating rapid scientific exploration.

---

## Planned / Future Scientific Enhancements

| Enhancement | Status | Potential Impact |
|---|---|---|
| **GPU Acceleration** | Investigating | Significant speedup for computationally intensive tasks (e.g., photometry, MCMC sampling) using `Numba` with CUDA or `CuPy`. |
| **Advanced Systematics Modeling** | Planned | Integration of more sophisticated Gaussian Process (GP) models or machine learning techniques for robust detrending of lightcurves. |
| **Automated Planet Search** | Research | Implementation of algorithms for automated detection of transiting exoplanets directly from observation logs. |
| **Multi-instrument Calibration** | Planned | Improved cross-instrument calibration procedures for more consistent multi-wavelength photometry. |
| **Expanded Catalog Integration** | Planned | Integration with additional exoplanet and stellar catalogs (e.g., TESS Input Catalog, Kepler, K2) to enrich target information. |
| **Advanced TTV Analysis** | Research | Incorporation of N-body simulations for more complex TTV modeling, especially for systems with strong mutual interactions. |

### FOV service outages

The FOV form works independently of the sky viewer. Aladin Lite 3.8.1 loads
asynchronously from CDS; if loading or initialization fails or takes more than
eight seconds, the page displays “Sky view unavailable (CDS unreachable)”.
Resolve and Run remain available, and results obtained before the viewer is
ready are plotted when initialization completes within that window.

Gaia cone searches use ESA's synchronous TAP endpoint, then VizieR at CDS, Harvard and
South Africa (IDIA) on failure, with a five-second network inactivity timeout for
each service except IDIA, which takes about 15 seconds and gets 25. Successful
results retain the existing bounded memory and persistent disk cache keyed by
cone and magnitude range; failures are not cached, allowing immediate retries.
These are network inactivity timeouts, not a total optimization deadline.
Both FOV Resolve and name-only Run use `catalog.resolve_target_astrometry()`:
local NASA/TOI coordinates first, then Sesame, then ExoFOP. Sesame and ExoFOP
requests each have a five-second inactivity timeout, including Sesame's existing
Harvard mirror. Sesame stops spelling
retries on transport failure; failed lookups are cached for 30 seconds before
retrying. Successful ExoFOP responses are shared with archive callers for one
hour in a bounded cache. ExoFOP coordinates are validated and labelled with
source `exofop`; their epoch and proper motion remain unknown.

This catalog resolver is also used by scheduling/ephemerides and archive
lookups. The target page uses its coordinate wrapper after its local catalog
cross-match and retains header pointing as the last resort. Coordinate lookup
is not yet universal: exposure's lower-level Sesame helper, exposure's separate
magnitude fallback, and photometry's engine-specific resolution are distinct
paths. FOV now reuses the catalog resolver instead of the Sesame-only helper.
Known RA/Dec bypasses name resolution. Survey images still depend on CDS even
when the viewer code loads.
