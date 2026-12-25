"""Shared background-job lifecycle primitives for the photometry and
transit-fit pipelines.

Both pipelines launch external science tools as detached subprocesses
(``start_new_session=True``) whose multiprocessing workers keep appending to the
run log *after* the tracked parent process exits. Declaring a job terminal the
instant ``proc.poll()`` returns freezes the live-log view mid-output while the
Jobs page (which reads the log file directly) keeps advancing. This module is the
single source of truth for that lifecycle — the ``finalizing`` grace-window state
machine, the run-id / path-segment helpers, and the process-group kill helpers —
so the two pipelines cannot drift (architecture audit finding C1).

Pipeline-specific knobs (grace windows, the log lines that mark a pipeline's own
completion, and whether a zero-exit run can still be a partial failure) are
passed in via :class:`FinalizeConfig`; the callers build that config from their
own module-level, env-tunable settings on every call so those settings stay
monkeypatch-/override-able at runtime.

The module is intentionally dependency-free (stdlib only) to avoid an import
cycle: ``photometry`` and ``transit_fit`` import from here, never the reverse.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO


def fit_params(row):
    try:
        params = json.loads((row or {}).get("params") or "{}")
    except (TypeError, ValueError):
        return {}
    return params if isinstance(params, dict) else {}


def with_fit_health(row, outputs):
    return json.dumps({**fit_params(row), "fit_health": outputs.get("health")})


# --------------------------- core pinning (architecture issue #51, 2.4) ------

def _parse_job_max_threads(raw: str | None) -> int | None:
    """None (unset/blank) disables core pinning entirely -- today's exact
    behavior. Any parseable integer (floored at 1) enables it."""
    if raw is None or not raw.strip():
        return None
    return max(1, int(raw))


# Parsed once at import, matching this codebase's convention for every other
# numeric job-concurrency knob (_MAX_FULL_JOBS/_MAX_TEST_JOBS in each pipeline
# module, this same module's _HEARTBEAT_STALE_S): a malformed
# MUSCAT_JOB_MAX_THREADS must fail loudly and immediately at process start,
# not silently break every subsequent job-launch attempt across all three
# pipelines -- which is what re-parsing raw os.environ on every
# core_pinning_env() call (this function's launch-time caller) would do
# instead, with no error handling at any call site.
_JOB_MAX_THREADS: int | None = _parse_job_max_threads(os.environ.get("MUSCAT_JOB_MAX_THREADS"))


def core_pinning_env() -> dict[str, str]:
    """Env var overrides applied to every spawned pipeline subprocess, so a
    BLAS/OpenMP library inside prose2/timer/harmonic doesn't assume it owns
    every core on the host -- a real risk once more than one heavy job can
    run there at once (see MUSCAT_MAX_FULL_JOBS / MUSCAT_WORKER_MAX_SLOTS).

    Empty (no overrides) unless MUSCAT_JOB_MAX_THREADS is set: unset is
    today's exact behavior, each subprocess's BLAS library picks its own
    thread count unmodified. Reads :data:`_JOB_MAX_THREADS` fresh on every
    call (not its own cached dict), so a test can monkeypatch that one
    already-validated attribute directly -- see job_store.py's
    _WORKER_MAX_SLOTS for the same pattern."""
    if _JOB_MAX_THREADS is None:
        return {}
    n = str(_JOB_MAX_THREADS)
    return {"OMP_NUM_THREADS": n, "MKL_NUM_THREADS": n, "OPENBLAS_NUM_THREADS": n}


# --------------------------- run-id / path-segment helpers ---------------------------

_RUN_NAME_MAX = 40
_RUN_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify_run_name(run_name: str | None) -> str:
    """Slug a user run label: lowercase, non-alphanumeric -> ``_``, trimmed,
    length-capped. Blank input -> ``default``. Never contains ``-`` so it stays
    unambiguous under the ``-`` run-id join."""
    s = _RUN_SLUG_RE.sub("_", (run_name or "").strip().lower()).strip("_")
    return s[:_RUN_NAME_MAX].strip("_") or "default"


def target_dir_name(target: str) -> str:
    """Validate a target used as a single path segment.

    Spaces are stripped (mirrors prose ``build_stem``). Rejects empty names and
    any path-traversal token so the result is always a safe single segment.
    """
    name = (target or "").replace(" ", "")
    if not name or ".." in name or "/" in name or "\\" in name or name in {".", ".."}:
        raise ValueError("invalid target")
    return name


def run_dir_name(run_id: str) -> str:
    """Validate a run-id used as a single path segment (same rules as target)."""
    rid = (run_id or "").strip()
    if not rid or ".." in rid or "/" in rid or "\\" in rid or rid in {".", ".."}:
        raise ValueError("invalid run id")
    return rid


_TELESCOPE_TOKEN_RE = re.compile(r"[^0-9a-z]+")


def slugify_telescope(telescope: str | None) -> str:
    """Slug a sinistro TELESCOP header value into a compact run-id/filename
    token, e.g. ``'1m0-05'`` -> ``'tel05'``. Mirrors prose2's ``build_stem``
    token derivation so the two stay joinable. A value already in token form
    (e.g. ``'mixed'``) or blank passes through unchanged aside from casing,
    since it never contains ``-`` for ``rsplit`` to act on.
    """
    raw = (telescope or "").strip().lower()
    if not raw:
        return ""
    tail = raw.rsplit("-", 1)[-1]
    tail = _TELESCOPE_TOKEN_RE.sub("", tail)
    if not tail:
        return ""
    # Numeric unit codes (from a raw '1m0-05' header value) get the 'tel'
    # marker so the token is unambiguous in filenames/run-ids; non-numeric
    # values ('mixed', or an already-slugged 'tel05') pass through as-is.
    return f"tel{tail}" if tail.isdigit() else tail


def build_run_id(
    site: str | None,
    mode: str | None,
    run_name: str | None,
    telescope: str | None = None,
) -> str:
    """Compose a run id from optional site, optional telescope, optional mode,
    and a run-name slug.

    Components are joined by ``-`` (the components themselves only ever contain
    ``_``, so ``-`` keeps the id readable and splittable). ``site``/``mode`` are
    blank for non-sinistro or when undetermined; ``mixed`` when the selected
    lightcurves span more than one value (mixing is allowed). Sinistro's
    ``central_2k_2x2`` readout mode is the default and is omitted; non-default
    modes such as ``full_frame`` remain explicit. ``telescope`` is the physical
    LCO 1m unit (TELESCOP header, e.g. ``'1m0-05'``), slugged to ``'tel05'`` so
    the ``-`` join/split stays unambiguous.
    """
    mode_part = (mode or "").strip().lower()
    if mode_part == "central_2k_2x2":
        mode_part = ""
    parts = [
        p
        for p in (
            (site or "").strip().lower(),
            slugify_telescope(telescope),
            mode_part,
            slugify_run_name(run_name),
        )
        if p
    ]
    return "-".join(parts)


# --------------------------- background job record ---------------------------


@dataclass
class PipelineJob:
    """In-memory record of one launched pipeline subprocess.

    Shared by both pipelines; each re-exports it under its historical name
    (``photometry.Job`` / ``transit_fit.TransitFitJob``).
    """

    key: str
    inst: str
    date: str
    target: str
    cmd: list[str]
    proc: subprocess.Popen
    logf: IO
    log_path: Path
    started_at: float = field(default_factory=time.time)
    state: str = "running"  # running | done | error | cancelled
    returncode: int | None = None
    cancelled: bool = False
    elapsed: int | None = None
    run_type: str = "full"  # "test" | "full"
    run_id: str = ""  # site-telescope-mode-runname slug; "" == legacy single-dir run
    site: str = ""
    telescope: str = ""
    mode: str = ""
    run_name: str = ""
    # Photometry only: the per-band warning read when the job went terminal.
    partial_warning: str = ""


def count_running_full(registry: dict[str, PipelineJob]) -> int:
    """Number of currently-running full (non-test) jobs in *registry*."""
    return sum(
        1 for j in registry.values() if j.run_type == "full" and j.proc.poll() is None
    )


def count_running_test(registry: dict[str, PipelineJob]) -> int:
    """Number of currently-running test jobs in *registry*.

    Full jobs hold a durable cross-process slot, but test runs are admitted
    directly, so without a ceiling of their own a caller can vary the run key
    (target / run name) to spawn unbounded detached pipelines on the shared
    host. Callers gate on this while holding the pipeline lock.
    """
    return sum(
        1 for j in registry.values() if j.run_type != "full" and j.proc.poll() is None
    )


# --------------------------- finalizing state machine ---------------------------


@dataclass(frozen=True)
class FinalizeConfig:
    """Pipeline-specific knobs for the finalizing grace-window state machine.

    - ``grace_s``: quiescence window before a finished parent is declared
      terminal, so workers writing after parent-exit keep the live log streaming.
    - ``grace_terminal_s``: the shorter window used once the pipeline has logged a
      terminal result line (remaining writes are just worker teardown).
    - ``terminal_markers``: log substrings the pipeline emits once its real work is
      decided. Any of them shrinks the quiescence window to ``grace_terminal_s``.
    - ``partial_failure_marker``: a log substring that turns a zero-exit run into
      the ``error`` state (photometry partial runs). ``None`` disables the mapping.
    - ``success_marker``: a log substring the pipeline emits only after all real
      work has succeeded (photometry writes it last, after every output file).
      When present it makes success authoritative over a non-zero/lost parent
      return code — the reduction runs in detached workers that outlive and are
      independent of the tracked parent, so a killed/reloaded/lost parent must
      not override a logged success. ``None`` disables the mapping (the parent's
      return code stays authoritative, e.g. transit-fit).
    """

    grace_s: int
    grace_terminal_s: int
    terminal_markers: tuple[str, ...]
    partial_failure_marker: str | None = None
    success_marker: str | None = None


def server_fault(what: str, cause: object = None) -> str:
    """Launch-failure text for a fault the user cannot fix from the page (the
    engine would not start, the job database refused a write), so a refusal
    over their own settings and a broken server do not read alike."""
    reason = f" ({cause})" if cause else ""
    return f"{what}{reason}. This is not a problem with your settings; please contact an admin."


# Signals a pipeline process actually dies of, worded for the Jobs page.
_SIGNAL_DEATHS = {
    9: "was killed (SIGKILL), most often because the server ran out of memory",
    7: "crashed with a bus error (SIGBUS)",
    11: "crashed with a segmentation fault (SIGSEGV)",
    6: "aborted (SIGABRT)",
    15: "was terminated (SIGTERM)",
}


def exit_signal(returncode: int | None) -> int | None:
    """The signal a process died of: ``-N`` from ``Popen``, or ``128+N`` from a
    shell wrapper. ``CANCELLED_RC`` is our own marker, not a signal."""
    if returncode is None or returncode == CANCELLED_RC:
        return None
    if returncode < 0:
        return -returncode
    if 128 < returncode < 160:
        return returncode - 128
    return None


def describe_exit(returncode: int | None) -> str:
    """A return code in plain words, or ``""`` for success, unknown, or a cancel."""
    if returncode in (None, 0, CANCELLED_RC):
        return ""
    sig = exit_signal(returncode)
    if sig is None:
        return f"The process exited with code {returncode}"
    if sig in _SIGNAL_DEATHS:
        return f"The process {_SIGNAL_DEATHS[sig]}"
    return f"The process was stopped by signal {sig}"


def watchdog_desc(reason: str) -> str:
    """``error_desc`` for a run the watchdog killed (hung, or past the cap)."""
    return (
        f"watchdog: {reason}. The run was stopped so its slot could be freed; check the "
        "log for where it stalled, then re-run it or contact an admin."
    )


# Block size for reading a log backwards. A 200-line tail of a typical
# pipeline log fits in one or two blocks.
_TAIL_BLOCK_BYTES = 64 * 1024


def _line_breaks(block: bytes) -> int:
    """Count the line breaks universal-newline decoding would see in *block*:
    ``\n``, lone ``\r`` and ``\r\n`` each count once."""
    return block.count(b"\n") + block.count(b"\r") - block.count(b"\r\n")


def tail(path: Path, n: int = 200) -> str:
    """Return the last *n* lines of a log file, or ``""`` if unreadable/absent.

    Reads backwards from the end of the file in blocks until at least ``n + 1``
    line breaks are in hand, so the cost scales with the size of the tail, not
    the size of the log (issue #325: a 200-line tail of a 31 MiB log took about
    40 ms when every line was iterated). The bytes are then decoded exactly as
    ``open(path, errors="replace")`` would, with universal newlines, so a lone
    ``\r`` from a progress bar still counts as a line break, as it always has.
    """
    if not path.is_file() or n <= 0:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            blocks: list[bytes] = []
            breaks = 0
            while pos > 0 and breaks <= n:
                size = min(_TAIL_BLOCK_BYTES, pos)
                pos -= size
                f.seek(pos)
                block = f.read(size)
                breaks += _line_breaks(block)
                # A CRLF split across two blocks was counted once per half.
                if block.endswith(b"\r") and blocks and blocks[-1].startswith(b"\n"):
                    breaks -= 1
                blocks.append(block)
    except OSError:
        return ""
    text = io.TextIOWrapper(io.BytesIO(b"".join(reversed(blocks))), errors="replace")
    return "".join(deque(text, maxlen=n))


def log_has_terminal_marker(path: Path | None, cfg: FinalizeConfig) -> bool:
    """True once the pipeline has logged a final result line. After this the
    only remaining writes are worker teardown, so the finalize window can shrink."""
    if path is None or not path.is_file():
        return False
    t = tail(path, n=1000)
    return any(marker in t for marker in cfg.terminal_markers)


def log_has_partial_failure(path: Path | None, cfg: FinalizeConfig) -> bool:
    """True when the log records a partial-failure result (zero-exit but not all
    work succeeded). Always False when the pipeline has no such concept."""
    if cfg.partial_failure_marker is None or path is None or not path.is_file():
        return False
    return cfg.partial_failure_marker in tail(path, n=1000)


def log_has_success(path: Path | None, cfg: FinalizeConfig) -> bool:
    """True when the log records a successful result line. Always False when the
    pipeline defines no success marker (its parent return code stays authoritative)."""
    if cfg.success_marker is None or path is None or not path.is_file():
        return False
    return cfg.success_marker in tail(path, n=1000)


def finalize_grace_s(path: Path | None, cfg: FinalizeConfig) -> int:
    """Effective finalize quiescence window for a log: the short terminal window
    once a result line is logged, else the conservative default. The ``min``
    guards against a default set below the terminal window — there is never a
    reason to wait longer after the result line than before it."""
    if log_has_terminal_marker(path, cfg):
        return min(cfg.grace_terminal_s, cfg.grace_s)
    return cfg.grace_s


def log_quiescent(path: Path, now: float, cfg: FinalizeConfig) -> bool:
    """True when the log has not been written for at least the finalize grace
    window. A missing/unreadable log means nothing more is coming, so it counts
    as quiescent; each append by a still-running worker refreshes the mtime and
    keeps the job finalizing."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return True
    return (now - mtime) >= finalize_grace_s(path, cfg)


def terminal_job_state(
    returncode: int,
    cancelled: bool,
    log_path: Path | None,
    cfg: FinalizeConfig,
) -> str:
    """Map process completion to a terminal state.

    Two log markers override the raw parent return code:

    - a logged *partial failure* is an error even on a zero exit; and
    - a logged *success* is a success even on a non-zero/lost parent, because the
      real work runs in detached workers that outlive the tracked parent (a
      ``--reload`` restart, watchdog, or SIGHUP can leave the parent non-zero
      while the reduction completed and wrote every output). Partial failure
      wins over success when both somehow appear.
    """
    if cancelled:
        return "cancelled"
    if log_has_partial_failure(log_path, cfg):
        return "error"
    if returncode != 0:
        return "done" if log_has_success(log_path, cfg) else "error"
    return "done"


# States a tracked job holds once it has finished; its outcome does not change.
_TERMINAL_STATES = frozenset({"done", "error", "cancelled"})


def resolve_job_state(
    job: PipelineJob, cfg: FinalizeConfig, now: float | None = None
) -> tuple[str, int | None, bool]:
    """Resolve a tracked job's live state as ``(state, returncode, is_terminal)``.

    While the parent process runs the job is ``running``/``cancelling``. Once it
    exits, a non-cancelled job is reported as ``finalizing`` (non-terminal) until
    its log goes quiescent, so the live view keeps streaming the output workers
    emit after parent-exit. A cancelled job goes terminal immediately to keep the
    Cancel flow responsive.
    """
    if job.state in _TERMINAL_STATES and job.returncode is not None:
        # Already resolved: sync_jobs keeps finished jobs and visits each one
        # on every pass, so do not read its log again (#325).
        return job.state, job.returncode, True
    rc = job.proc.poll()
    if rc is None:
        return ("cancelling" if job.cancelled else "running"), None, False
    if not job.cancelled and not log_quiescent(
        job.log_path, now if now is not None else time.time(), cfg
    ):
        return "finalizing", rc, False
    return terminal_job_state(rc, job.cancelled, job.log_path, cfg), rc, True


# Returncode recorded for a cancel before the process has actually exited; the
# real signal exit code replaces it once the job goes terminal.
CANCELLED_RC = -1

# Pipeline job types whose jobs-table rows sync_jobs() owns (exposure
# calibration keeps its own table and its own cancel flow).
PIPELINE_JOB_TYPES = ("photometry", "transit_fit", "ttv_fit")


def held_by_other_instance(row: dict, my_instance_id: str) -> bool:
    """True when *row* is held by a different live process than this one.

    An empty ``instance_id`` is a row no instance claimed (legacy or lost), so
    it is *not* held by another instance: the caller's own local handling
    applies. Such a row cannot be cancelled by request because nobody would
    read the request."""
    held_by = row.get("instance_id") or ""
    return bool(held_by) and held_by != my_instance_id


def apply_cancel_requests(store, type_: str, instance_id: str, cancel_row) -> None:
    """Run *cancel_row* for every running *type_* row of this instance that
    another process asked to cancel (``JobRepository.request_cancel``).

    Called from each pipeline's ``sync_jobs`` pass, so a job launched by a
    fleet worker is cancelled by that worker's own local path -- the only
    process that holds its process handle. *cancel_row* is the pipeline's
    ordinary cancel function; it records the terminal state itself, which
    drops the row out of ``cancel_requested`` on the next pass."""
    try:
        rows = store.cancel_requested(type_, instance_id)
    except Exception:
        _logger.exception("could not read %s cancel requests", type_)
        return
    for row in rows:
        try:
            cancel_row(row)
        except Exception:
            _logger.exception("could not apply cancel request for %s", row.get("key"))


def superseded_by_newer_row(row: dict | None, started_at: float | None, proc) -> bool:
    """True when a finished in-memory job has been replaced by a newer run's row.

    A test run and a full run share one job key, and the registry keeps a
    finished job so its page can keep showing the log. Any later run under that
    key -- queued here, launched by another process, or already finished --
    writes the row with a later ``started_at``; syncing the stale registry entry
    would then persist its terminal state over it. With several processes
    holding stale entries for one key, each rewrites the row on every pass and
    it flips between their states indefinitely. A process that is still alive
    is never superseded -- ``start_run``'s overwrite/reuse paths own that case.
    """
    if row is None:
        return False
    if proc is not None and proc.poll() is None:
        return False
    return float(row.get("started_at") or 0) > float(started_at or 0)


def persisted_state(state: str, returncode: int | None) -> tuple[str, int | None]:
    """Map a live :func:`resolve_job_state` state to what the jobs table stores.

    ``finalizing`` is live-view-only and persists as ``running``. ``cancelling``
    persists as ``cancelled``: ``cancel_run`` already wrote ``cancelled``
    durably, and writing the live ``cancelling`` back over it would leave a row
    that no reconcile pass ever resolves if the server restarts before the
    process dies (orphan reconcile only looks at ``running`` rows, the pending
    drain only at ``pending`` ones) -- issue #182, finding 4.
    """
    if state == "finalizing":
        return "running", None
    if state == "cancelling":
        return "cancelled", CANCELLED_RC
    return state, returncode


# --------------------------- orphan reconciliation ---------------------------
#
# Shared by all three sync_jobs() implementations' "is this running row truly
# orphaned, or does a live process elsewhere still hold it" check -- see
# job_store.py's _INSTANCE_ID docstring for the full rationale. Kept here
# (not job_store.py) since it is a pure lifecycle decision with no
# persistence of its own, same reasoning as resolve_job_state above.

_HEARTBEAT_STALE_S = max(10.0, float(os.environ.get("MUSCAT_JOB_HEARTBEAT_STALE_S", "30")))


def is_orphan_reconcilable(
    row_instance_id: str | None,
    row_heartbeat_at: float | None,
    this_instance_id: str,
    *,
    now: float | None = None,
) -> bool:
    """True if a ``state="running"`` row not tracked in this process's own
    in-memory registry may be declared lost by this process.

    A row stamped with a *different* instance_id is left alone as long as its
    heartbeat is still fresh (within ``MUSCAT_JOB_HEARTBEAT_STALE_S``) --
    proof some other process is actively driving it, even though it is
    invisible to this process's registry. A row with no instance_id (written
    before this existed) or one whose heartbeat has gone stale is fair game,
    matching the pre-existing single-owner-per-role behaviour's backward
    compatibility default.
    """
    if not row_instance_id or row_instance_id == this_instance_id:
        return True
    now = time.time() if now is None else now
    return (now - float(row_heartbeat_at or 0)) >= _HEARTBEAT_STALE_S


# --------------------------- reclaim-with-attempt-limit ---------------------------
#
# An orphaned running row (is_orphan_reconcilable above says True) with no
# evidence of completion used to get a single terminal write -- "Process lost
# (server restart)" -- with no retry (architecture issue #51 step 3, flagged
# in review of #167). That is wrong whenever the *launching* process (web or
# worker) restarted but the detached subprocess itself (start_new_session=True)
# is still alive and may yet finish, and it means one crash permanently loses
# work that a relaunch could have completed. The fix mirrors lco_monitor.py's
# frame-download attempt/abandon pattern: count attempts, retry by requeuing
# (state="pending", so the pipeline's own pending-drain loop relaunches it
# with its original params) up to a limit, then give up.

_MAX_RECONCILE_ATTEMPTS = max(1, int(os.environ.get("MUSCAT_JOB_MAX_RECONCILE_ATTEMPTS", "5")))


def is_pid_running(pid: int) -> bool:
    """True if *pid* names a still-live process.

    Only ESRCH (no such process) reads as "not running". EPERM means the
    kernel found a live process that this account may not signal, and
    treating that as dead would let reconciliation relaunch a job into a run
    directory another account's process is still writing to. Any other
    failure is also taken as "running": a wrong guess that way only delays
    a requeue, while a wrong guess the other way duplicates work."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def is_process_group_alive(pgid: int) -> bool:
    """True if any process is still a member of process group *pgid*.

    Same failure semantics as :func:`is_pid_running`: only ESRCH means the
    group is gone."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def pid_file_process_alive(pid_file: Path) -> bool:
    """True if the job whose launch PID is recorded in *pid_file* still has any
    live process. A missing/unreadable file, or no live process, both read as
    False -- the caller then treats the underlying work as genuinely gone
    rather than merely between heartbeats.

    Shared by all three pipelines' orphan-reconciliation checks: the process
    that *launched* a job (and held the in-memory Popen handle) can be gone --
    a --reload restart, a crash -- while the detached subprocess it started
    keeps running independently. This is what stops reclaim-with-attempt-limit
    from relaunching a second run into a directory the first one is still
    writing.

    Every pipeline launches with ``start_new_session=True`` and records that
    child's PID, so the recorded PID is also the job's process-group id. The
    group is checked as well as the PID itself: the recorded process can exit
    while other members still run and write into the run directory -- a
    ``conda run`` wrapper's interpreter, or multiprocessing workers finishing
    their current task -- and relaunching then would clobber their output
    (issue #182, finding 3).
    """
    if not pid_file.is_file():
        return False
    try:
        with open(pid_file) as f:
            pid = int(f.read().strip())
    except Exception:
        _logger.debug("failed to read pid file %s", pid_file, exc_info=True)
        return False
    return is_pid_running(pid) or is_process_group_alive(pid)


LIVE_RUN_DELETE_ERROR = "run is still in progress; cancel it before deleting"


def run_is_live(proc, pid_file: Path) -> bool:
    """True if a run is still executing: this process holds a Popen whose
    ``poll()`` is None, or *pid_file* records a live process (a job launched by
    another server process, or one whose launcher is gone).

    Used to refuse destructive actions (delete) that would ``rmtree`` the run
    directory, and with it the pid file and logs, under a live pipeline."""
    if proc is not None and proc.poll() is None:
        return True
    return pid_file_process_alive(pid_file)


def next_reconcile_attempt(attempts: int) -> tuple[str, int]:
    """Decide the outcome of one orphan-reconciliation pass over a running row
    with no evidence of completion and no live underlying process (see
    :func:`pid_file_process_alive`), given how many prior attempts it has
    already burned (0 the first time a row is reconciled).

    Returns ``(next_state, new_attempts)``. While attempts remain,
    *next_state* is ``"pending"`` so the pipeline's own pending-drain loop
    relaunches the job with its original params later in the same
    ``sync_jobs()`` pass, exactly as if it had just been queued. Once
    *new_attempts* reaches ``MUSCAT_JOB_MAX_RECONCILE_ATTEMPTS``, *next_state*
    is ``"error"`` and the row is abandoned, so a job whose underlying process
    crashes every time cannot be relaunched forever.
    """
    new_attempts = attempts + 1
    if new_attempts >= _MAX_RECONCILE_ATTEMPTS:
        return "error", new_attempts
    return "pending", new_attempts


# --------------------------- process-group control ---------------------------


def _led_process_group(proc: subprocess.Popen) -> int | None:
    """The process group *proc* leads, or ``None`` when it does not lead one.

    Every pipeline launches with ``start_new_session=True``, so the job's pid
    is also its group id; that still holds once the parent has been reaped and
    ``getpgid`` can no longer answer. A process that merely shares this
    server's own group is never reported, since signalling that group would
    kill the server."""
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    if pgid != proc.pid or pgid == os.getpgrp():
        return None
    return pgid


def kill_after(proc: subprocess.Popen, grace: float = 6.0, poll_interval: float = 0.1) -> None:
    """Escalate to SIGKILL on the process group if SIGTERM was ignored.

    The parent exiting is not confirmation: the group it led can keep running
    (a ``conda run`` wrapper's interpreter, multiprocessing workers that
    ignore or outlive SIGTERM), so the whole group gets the same *grace*,
    counted from the SIGTERM, and is SIGKILLed if any member is still alive
    when it runs out (issue #325, item 6)."""
    deadline = time.monotonic() + grace
    pgid = _led_process_group(proc)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        return
    if pgid is None:
        return
    while is_process_group_alive(pgid):
        if time.monotonic() >= deadline:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
            return
        time.sleep(poll_interval)


def terminate_pg(proc: subprocess.Popen) -> None:
    """SIGTERM a job's whole process group, escalating to SIGKILL in the
    background. The whole tree must be signalled because the pipelines spawn
    multiprocessing workers in their own session."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    threading.Thread(target=kill_after, args=(proc,), daemon=True).start()


# ---------------------------------------------------------------------------
# Job-finished hooks
#
# Both pipelines call ``fire_job_finished`` exactly once when a job first reaches
# a terminal state (guarded by ``_notified_job_keys``). The chat feature
# registers a listener at startup to post a system message; kept here so the
# pipelines stay decoupled from the web/chat layer (no import cycle).
#
# A job key names inst/date/target/run, so re-running the same run reuses it;
# the dedup key therefore also carries the run's ``started_at``, otherwise every
# re-run after the first would finish silently until the server restarts.
# ---------------------------------------------------------------------------

_logger = logging.getLogger(__name__)
_JOB_FINISHED_HOOKS: list = []
# Insertion-ordered so the oldest entries can be evicted; a finished run is
# only ever re-fired by the next few sync passes, so a bounded window suffices.
_notified_job_keys: dict[tuple[str, float | None], None] = {}
_NOTIFIED_MAX = 5000
_hook_lock = threading.Lock()


def register_job_finished_hook(fn) -> None:
    """Register a callback invoked with keyword job info when a job finishes."""
    with _hook_lock:
        if fn not in _JOB_FINISHED_HOOKS:
            _JOB_FINISHED_HOOKS.append(fn)


def fire_job_finished(job_key: str, **info) -> None:
    """Invoke all registered hooks once per run (``job_key`` + ``started_at``).
    Safe to call on every sync pass: repeat calls for an already-notified run
    are ignored. Hook exceptions are logged, never propagated into the job
    lifecycle."""
    started_at = info.get("started_at")
    dedup = (job_key, float(started_at) if started_at is not None else None)
    with _hook_lock:
        if dedup in _notified_job_keys:
            return
        _notified_job_keys[dedup] = None
        while len(_notified_job_keys) > _NOTIFIED_MAX:
            del _notified_job_keys[next(iter(_notified_job_keys))]
        hooks = list(_JOB_FINISHED_HOOKS)
    for fn in hooks:
        try:
            fn(job_key=job_key, **info)
        except Exception:  # never let a chat hook break job syncing
            _logger.exception("job-finished hook failed for %s", job_key)
