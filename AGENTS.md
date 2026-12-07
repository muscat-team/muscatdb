## Philosophy
* adapt scientific software standards: reproducibility, portability and correctness, with the simplest design that achieves them
* maintain seamless integration between database, photometry, and transit fitting pipeline
* do not implement critical design choices from assumptions without discussing implications

## Scope
* muscat-db serves the MuSCAT team and a few collaborators (about 20 users). design for that, not for scale we do not have
* prefer the smallest change that fixes the problem. no speculative options, settings, abstractions or code paths for cases nobody has hit
* new infrastructure (a service, database, queue, worker type or cache layer) needs an agreed issue first, naming the measured problem it solves. agreed means a maintainer (currently john-livingston or jpdeleon) says so in a comment on the issue. a bug fix needs this only if it adds infrastructure
* a new python package is justified in the PR body: why it is needed and what it replaces. it needs an agreed issue only if it brings a service or a data store with it
* existing infrastructure (the worker fleet, the PostgreSQL control plane and LCO request coordinator) is not frozen and not endorsed: it stays as it is until an agreed issue changes it, and proposals to simplify or remove parts of it are welcome as issues. do not remove or rework it as a side effect of other work
* performance work states the user-facing symptom and a before/after measurement. optimize only what profiling shows users feel
* fix data problems at their source, not with permanent code paths in muscat-db. see the fits rule under Data
* keep a PR to one concern and under about 500 changed lines. tests, lockfiles and generated files do not count, and neither does a pure move that changes no behavior (review it as a move only). split larger work into steps that each stand alone
* current priorities are the open issues labeled `priority`. when none applies, small fixes and requested work are fine; ask before starting larger unrequested work

## Data
* do not delete muscat.db and data/
* always make a daily backup of muscat.db in $MUSCAT_DB_BACKUP_DIR (default ~/.local/share/muscat-db/backups). Use the nightly backup retention policy.
* there are currently seven unique instruments: muscat, muscat2, muscat3, muscat4, sinistro, sbig, qhy600
* each instrument has telescope and camera specifications defined in prose2/data/*.telescope files read by prose package
* header keyword should precede over hardcoded parameters keeping in mind that the header keyword may change over time
* muscat and muscat2 has no wcs in header. muscat3, muscat4, sinistro, sbig, qhy600 has wcs. muscat4 may have constant wcs offset.
* muscat and muscat2 fits require calibration first before photometry
* muscat3, muscat4, sinistro, sbig, and qhy600 has been reduced or calibrated with BANZAI-pipeline. Confirmed for qhy600 via a real archived frame (coj0m416-sq36-20260804-0098-e91.fits.fz, RLEVEL=91, WCS present).
* for BANZAI-reduced fits data, saturation unit is e- when gain is 1 in header
* sbig (SBIG STL-6303, the LCO 0.4m network's old CCD camera) is archival-only: LCO's live instrument API (observe.lco.global/api/instruments/) has no instrument_type code for it, so it cannot be scheduled, only downloaded from the archive and reduced. qhy600 (QHY600 CMOS on DeltaRho 350, the current 0.4m camera) is live and schedulable (instrument_type "0M4-SCICAM-QHY600"). Both are multi-site like sinistro (deployed across all 6 LCO sites, unlike sinistro's 5 -- sinistro has no unit at ogg). site availability must not be hardcoded: read live per-site schedulability from `/api/lco/instruments` (the schedule page annotates an unavailable site rather than removing it), and keep instrument_type "1M0-SCICAM-SINISTRO" unless a public LCO document says otherwise. prose2's get_instrument() and muscat-db's infer_archive_instrument() auto-detect both from a FITS header/archive metadata: sbig's INSTRUME is prefixed "kb" (e.g. kb27), qhy600's is prefixed "sq" (e.g. sq30-33, sq36, sq38, sq40, sq41, sq46 -- confirmed across coj/elp/ogg/tfn in a live archive scan, 2026-08).
* muscat.db is updated daily via a cronjob (see [Cron (daily)](README.md#cron-daily) in the README for the crontab entry itself)
* muscat-db code never modifies fits files; store metadata if needed. a one-off correction to raw data (e.g. a header fix) is done outside muscat-db, either at the data's source or on our copy with the sync excluded for those files, so a later sync cannot undo it. the original values must be kept (a backup outside the synced tree, an original-value header keyword, or both), and each correction is recorded in notes/DATA_CORRECTIONS.md: files, keyword, old and new value, where the originals are kept, reason and date
* the target page should cross-match using catalog CSV coordinates. If the target is in neither catalog, resolve via SIMBAD. As a last resort (not in any catalog and unresolved by SIMBAD), use the header pointing centre (the per-target coord_repr median RA/Dec).
* do not send requests that overload external database when querying data

## Paths
* use uv run for muscat-db
* use conda env `prose` ($HOME/miniconda3/envs/prose) when running run_photometry
* photometry.py depends on run_photometry.py in $HOME/github/research/project/ext_tools/prose2
* transit_fit.py depends on timer package in $HOME/github/research/project/ext_tools/timer
* ttv_fit.py depends on $HOME/github/research/project/ext_tools/harmonic
* do not duplicate functions between muscat-db and prose2. all photometry functions should live in prose2.
* do not use /tmp. use $HOME/temp

## External Engines (prose2, timer, harmonic)
* upstream is the owner's repo: prose2 = jpdeleon, timer and harmonic = john-livingston. never fork an engine you do not own in order to carry a local patch
* when an engine blocks you, fix muscat-db so it is unblocked, then open an issue on the engine with a reproduction. leave the engine's own fix to its owner
* the exception is a change you would want even if muscat-db did not exist, e.g. an undocumented contract or an unhelpful error. that is a genuine upstream fix and is still the owner's to make
* widening an engine's behaviour so it tolerates something only muscat-db does is always the wrong fix. adapt muscat-db instead
* never leave an engine patched only on the deploy host. an uncommitted fix there is reverted by the next git pull, and both repos then behave differently from their source
* when an engine is updated on the host, record the remote and commit in notes/DEPLOYMENT.md so a fork checkout is detectable

## Frontend and GUI
* GUI settings should be consistent with the arguments in run_photometry.py
* maintain design consistency across all pages based on styles.css
* print or display values up to 6 decimal only. The significant figures should depend on the precision of uncertainty if available.
* table column widths cannot be wider than the text length of their row values or column names (e.g. in jobs.html, instrument column should be narrow to fit the content)
* test all GUI elements the same way a user interacts in practice
* ensure all new inputs and checkboxes added to templates (e.g. photometry.html) are registered in the corresponding JavaScript helper arrays (collectOptions, restoreOptions, and the default settings listener) so they persist in localStorage across page navigation
* the jobs are run in a 24-core remote server with 100 Gb memory so queuing heavy jobs should be handled safely
* heavy jobs also run on the worker fleet (`deploy/workers.py`, hosts in `deploy/workers.toml`). an earlier plan to move the pipeline to Celery and Redis across several servers was dropped (#424); a change to how jobs are distributed needs an agreed issue

## Backend and Scripts
* whenever appropriate, use the API when querying muscat-db: http://localhost:8000/docs
* the output should be high-quality lightcurves from photometry, and robust inferences from transit fit
* when writing new code, choose correctness first, then the simplest code that is correct
* check background processes; report any idle or background processes related to muscat-db before running a new one
* all one-off scripts should live in $HOME/temp, but useful scripts should be kept in the repo
* the server lives inside tmux session `muscatdbgui`. If you (the agent) restart muscat-db yourself, do it inside that same session.
* `--reload` only watches Python files, not Jinja2 templates -- remind the user a restart is needed to see HTML/JavaScript changes
* to test a feature branch in the GUI, run it from its own worktree with `deploy/dev-server.sh start <worktree>` (off test: `git worktree add -b <branch> ~/temp/wt-<name> origin/test`). its authenticated backend serves on :8888 by default (reach it through the loopback nginx preview listener on :8887; use a separate listener and backend port for each additional worktree), always inside tmux session `muscatdb-dev`, one window per port named `port-<N>` against staging's data (`~/deploy/test/muscat_test.db`, obslog, prose/timer/harmonic outputs), never production's `muscat.db`. never start a dev server from the dev checkout root: its `.env` has no `MUSCAT_DB_PATH`, so `serve` falls back to `./muscat.db`, the production DB. the staging DB is shared with :8003, so dev writes are visible on staging. Once the persistent staging cutover in notes/DEPLOYMENT.md is complete those writes survive nightly maintenance. `stop`/`status` manage it; rerun `start` after template/JS edits

## Optimization
* only after profiling shows a bottleneck users feel: consider CPU parallelization with a JIT compiler such as Numba, porting the inner loop into Cython, or implementing a CUDA GPU function with Numba or CuPy

## Git Branch

CONTRIBUTING.md has the human-contributor-facing version of this section
(setup, pre-PR checklist, the same branch rules in plain form). Keep both in
sync when either changes; this section keeps the mechanics CONTRIBUTING.md
deliberately leaves out -- ruleset internals, review-dismissal behavior, and
the specific incidents that motivated each rule.

* strip any Claude/AI-tool attribution before it lands in this repo: no `Co-Authored-By: Claude` trailers, no `Generated with Claude Code` / session-link footers in commits or PR bodies, no assistant name-drops in code comments or docs. commit messages, PR descriptions, and file content should read as the author's own work

### Feature branches and PRs
* work goes on a feature branch off test, which PRs into test. never PR a feature branch straight into main
* features accumulate on test, then test is merged into main as a release
* no direct pushes to test or main. everything goes through a PR, except that org admins bypass the review and status-check rules on both branches, so this is a convention rather than something enforced against them
* merged branches are deleted automatically, so short-lived feature branches are expected
* feature PRs target test, not another PR's head. GitHub closes a PR whose base branch is deleted, so stacking dies when the lower PR merges (#96 when #95 merged). wait until the first is on test, then branch the next
* never rename the head branch of an open PR. GitHub closes the PR instead of retargeting it, so pick the name before opening
* test is the default branch, so a new PR targets it without being told to, and `Closes #N` in a feature PR body closes the issue when that PR merges
* a bare `#N` resolves inside muscatdb. use `owner/repo#N` for prose2, timer and harmonic
* re-request review only once you are done pushing. `require_last_push_approval` on test voids any approval given before a later push, so a review of a branch still receiving commits has to be redone -- re-requesting mid-stream just makes the reviewer do the work twice. if something does land after a re-request anyway, say so in a one-line comment: a push does not clear the pending request, so the reviewer has no other way to tell the state changed

### Releases (test -> main)
* the release PR is the one case needing an explicit base: `gh pr create --base main --head test`, because from test the default base is test itself
* merge the release PR with a **merge commit, never a squash**. a squash rewrites every file it carries as a new commit with no shared ancestry, so the next test -> main merge conflicts on files both branches already had. release #67 was squashed and #85 then hit add/add conflicts on notify_slack.yml and AGENTS.md; #32, #42 and #56 were merge commits and merged cleanly. this is now enforced: ruleset 20973974 ("main: merge commits only") restricts allowed_merge_methods to merge on refs/heads/main and has no bypass actors, so squash is not offered there at all. if the divergence ever recurs, fix it with a main -> test sync PR taking test's side, since test is the content superset
* an issue therefore closes at the test merge, before the fix reaches production. a merge to test reaches staging (`:8003`) and a release to main reaches production (`:8001`), each within about 5 minutes: the deploy host's `deploy/pull-deploy.sh` cron polls both branches every 5 minutes (#131, installed 2026-09; see notes/DEPLOYMENT.md). staging's database is copied nightly from production, so a behaviour change that depends on production data shows on staging as soon as it merges to test. write `Refs #N` instead and close by hand at release when an issue should outlive the merge
* main is the release branch. GitHub runs no deploy on a merge; the cron above does, pinning the deploy checkout with `git reset --hard origin/main` and checking `/healthz` before recording the deploy as good. treat approving a release PR as approving a production deploy. the old `deploy.yml` push deploy was deleted in #133: it ran on GitHub-hosted runners, which cannot reach ut2 without the VPN, so it had never once worked

### Branch protection
* branch protection is rulesets, not the classic settings page, and names main and test explicitly. a ruleset scoped to `~DEFAULT_BRANCH` would follow the default and leave the other branch unprotected
* deletion and force-push on both branches come from no-bypass rulesets. everything else is bypassable by org admins. main needed its own such ruleset because a branch is only undeletable by default while it *is* the default
* reviews and status checks are split. `test: ruff, pytest, coverage` (19754673) and `main: ruff, pytest, coverage` (21541815) both set dismiss_stale_reviews_on_push, required_review_thread_resolution, and one approving review. only the test ruleset sets require_last_push_approval. a push therefore drops existing approvals. on a feature PR into test, the most recent push has to be approved by someone who did not make it. a release PR into main does not have that last-push check, so the reviewer can approve even if they merged the last feature into test

### Reviewing someone else's PR
* when you want a change on the other person's PR, put it in the review and let them implement. do not open a PR against their branch, that is stacking, and do not push to it: your own approval cannot cover your own push, and github refuses an approval from the PR author
* that push should not happen, but if it does anyway, say so in a comment. there is no notification for it, and github will not let them request a review from you because they are the author

## Photometry Job Lifecycle
The pipeline is launched with `start_new_session=True` and prose spawns multiprocessing workers (SequenceParallel) that keep appending to the per-target log (`_webrun_<digest>.log`) **after** the tracked parent process has exited. Do not declare a job terminal the instant `job.proc.poll()` returns: `_resolve_job_state` keeps it in a non-terminal `finalizing` state until the log mtime has been quiescent for `_FINALIZE_GRACE_S` (env `MUSCAT_PHOT_FINALIZE_GRACE_S`), so the photometry page's live log keeps streaming the trailing output instead of freezing at parent-exit. `finalizing` is a live-view-only state; `sync_jobs` persists it to the DB as `running` so the Jobs page (which reads state from the DB) stays consistent. Cancelled jobs bypass the grace window and go terminal immediately.

## Testing
* the default suite is fast: `pyproject.toml` sets `addopts = "-m 'not slow'"`, so anything marked `@pytest.mark.slow` is deselected unless you opt in with `pytest -m slow`
* `tests/test_slow_runs.py` holds heavyweight full-pipeline runtime-profiling runs (real `prose`/`timer`/`harmonic` conda tools + real data on the production host). They `pytest.skip` cleanly when raw data, CSV lightcurves, or the external conda envs are absent, so they collect/skip safely anywhere and only do real work on the host. Run them on the host with `uv run pytest -m slow`.
* GUI behaviour that lives in page JavaScript (chips, toggles, section visibility) is tested in headless Chromium via Playwright, in `tests/browser/` and `tests/*_browser.py`. They skip when the browser is not installed (`uv run playwright install chromium-headless-shell` once). CI installs it and sets `MUSCAT_REQUIRE_BROWSER=1`, which turns a missing browser into a failure so that coverage cannot silently disappear.
* a bugfix test has to red-green: run it with the fix reverted and confirm it fails, then restore the fix and confirm it passes. A test written against already-fixed code routinely passes for the wrong reason and then reads as coverage it does not provide. Two cases found in review: a stale-sidecar test that `build_db` already satisfied in its preserve step before the code under test ran, and a negative-declination test that could only fail under prose's Python 3.11, never under our own 3.12.
* verify transit and visibility from https://exoplanetarchive.ipac.caltech.edu/docs/transit/transit_API.html

## Prompt
* ask questions for clarifications if prompt is vague or confusing
* verify non-obvious assumptions before implementing edit
