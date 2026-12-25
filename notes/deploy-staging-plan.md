# Issue #26 — Staging + production decoupled deployments (execution plan)

Living implementation plan for [issue #26](https://github.com/muscat-team/muscatdb/issues/26)
("Staging server from test, deploy prerequisites"). Tracks the agreed host layout and
the amendments that landed in the issue comment thread. Update this document as the
work proceeds; each phase is host work (as `jerome` on `muscat-ut2`) unless marked
*repo* (a tracked source change).

## How deploys reach this host

**Pull-based, from a cron entry on this host — not `deploy.yml`.** The original plan
(Phase 4 below) had GitHub Actions push-triggering an SSH deploy on a merge to
`main`/`test`. That could never have worked: `deploy.yml` ran on GitHub-hosted runners,
and this host is not reachable by SSH from outside without the VPN. It went unnoticed
for three reviews of PR #119 because the `DEPLOY_*` secrets were deliberately left unset
until Gate F, so the secret check silently skipped the (unreachable) SSH step on every
push and always looked like a clean no-op — see the correction below and
[issue #131](https://github.com/muscat-team/muscatdb/issues/131).

Instead, `deploy/pull-deploy.sh` runs from cron inside each checkout, polls
`git ls-remote origin <branch>` for a new SHA, and on a change does what `deploy.yml`
used to attempt over SSH: fetch, `git reset --hard`, `uv sync --dev`, then relaunch the
app in that checkout's tmux session. Outbound only — no inbound path, no self-hosted
runner (rejected: this repo is public, and a fork PR could run arbitrary code on one,
not acceptable on the host holding the production database), no SSH key held by GitHub.
`deploy.yml` itself was deleted rather than left as dead code that looks functional. See
Gate F for the cron entries.

## Decided layout

From [issue #26 comment](https://github.com/muscat-team/muscatdb/issues/26#issuecomment-5454626239)
(.env/cron here run as `jerome`, so `$HOME` is safe; `deploy.yml` and the shared-input/DB
pins use absolute paths so a future non-`jerome` deploy account cannot mis-resolve them):

| | Production | Staging |
|---|---|---|
| Branch | `main` | `test` |
| Checkout | `$HOME/deploy/main/app` (`/raid_ut2/home/jerome/deploy/main/app`) | `$HOME/deploy/test/app` |
| nginx (public) | `:8000` *(unchanged)* | `:8002` |
| uvicorn (loopback) | `:8001` *(unchanged)* | `:8003` |
| tmux session | `muscatdbgui` *(unchanged)* | `muscatdb-test` |
| `MUSCAT_DB_PATH` | `/raid_ut2/home/jerome/github/research/project/muscat-db/muscat.db` *(unchanged location)* | `$HOME/deploy/test/muscat_test.db` (seeded via `sqlite3 .backup`) |
| `MUSCAT_OBSLOG_DIR` | `/ut2/muscat/obslog` *(unchanged)* | `$HOME/deploy/test/obslog` (own copy, never the shared tree) |
| `MUSCAT_PROSE_DIR` | `$HOME/ql/prose` *(unchanged)* | `$HOME/deploy/test/prose` |
| `MUSCAT_TIMER_DIR` | `$HOME/ql/timer` *(unchanged)* | `$HOME/deploy/test/timer` |
| `MUSCAT_TTV_DIR` | `$HOME/ql/harmonic` *(unchanged)* | `$HOME/deploy/test/harmonic` |
| `MUSCAT_DATA_DIR` | shared, read-only | same (shared, read-only) |
| `MUSCAT_MAX_FULL_JOBS` | `1` *(unchanged)* | `0` |
| `MUSCAT_LCO_MONITOR_ENABLED` | `1` *(unchanged)* | `0` |
| `MUSCAT_LCO_ALLOW_SUBMIT` | set | **unset** — can never book telescope time |
| nginx basic auth | `/etc/nginx/.htpasswd-muscatdb` | **same file** (shared users) |

### Amendments adopted from the comment thread
1. **Drop `--reload`** for both prod and staging in the same change. The CLI already
   defaults `reload=False`; just stop passing the flag in `deploy.yml`.
2. **Pin absolute paths** in `deploy.yml` and **delete the `$HOME`/dev-checkout
   fallback** (`DEPLOY_PATH="${DEPLOY_PATH:-$HOME/github/...}"` is the hazard — it points
   at the dev tree when the var is unset).
3. **Production `.env` names `MUSCAT_DB_PATH` explicitly** so the old
   `github/research/project/muscat-db` tree becomes *only a data location*, never the
   code that runs.
4. **Seed staging with the SQLite backup API, not `cp`**: production is WAL, so
   `cp` of a live `muscat.db` can tear. `sqlite3 "$PROD" ".backup '$STAGING'"` is the
   correct online-backup primitive.

### Amendments adopted during implementation (2026-08-29)
5. **`.env` uses absolute paths, not `$HOME`.** The app loads `.env` with
   python-dotenv, which does not expand `$HOME` or `~` (verified), so
   `MUSCAT_PROSE_DIR=$HOME/ql/prose` would load the literal string. All `.env` paths
   are written absolute (`/ut2/jerome/...`).
6. **Production `.env` also carries the running server's real secrets.** The plan's
   Phase 2 list omitted `LCO_API_TOKEN`, `MUSCAT_DB_SECRET`, `ASTROMETRY_NET_API_KEY`
   and `MUSCAT_LCO_DIR=/data`, which lived only in the `muscatdbgui` tmux shell env.
   A fresh deploy session would lose them, so they are copied into the gitignored prod
   `.env` (values extracted from the running server) to preserve current behaviour.
7. **`MUSCAT_REQUIRE_AUTH=1` set in both `.env` files.** Bare `uvicorn` launch (no
   `--nginx` wrapper) skips `_prepare_nginx_auth()`, leaving `MUSCAT_REQUIRE_AUTH` at
   its default 0. Setting it in `.env` preserves the hardened fail-closed behaviour the
   `restart --nginx` invocation provided today. (The proxy secret is still verified
   either way — it is present in `/etc/muscat-db`.)

### Amendments adopted from PR #119 review (2026-08-31)
8. **Dropped the `strategy.matrix` job for two explicit jobs** (`deploy-production`,
   `deploy-staging`), each with a job-level `if: github.ref_name == '...'`. A matrix
   job's `if` can only see `github`/`needs`/`vars`/`inputs` — `matrix` is not in scope
   there — so a matrix leg cannot skip its own job-level `environment:` claim. Every
   push to either branch was spinning up *both* legs and touching *both* GitHub
   Environments; once either gets required reviewers, an unrelated push opens a pending
   approval on a job that does nothing. Two plain jobs sidestep this since a non-matrix
   job's `if` only needs `github.ref_name`.
9. **Fixed the tmux launch to carry its own `cd`.** The heredoc's `cd "$DEPLOY_PATH"`
   only moves the *SSH shell's* cwd (for `git fetch`/`reset`/`uv sync`); `tmux send-keys`
   targets an *existing* pane with its own unrelated shell and cwd, which the heredoc's
   `cd` never touches. A reused session (`muscatdbgui` already existed) kept launching
   `uv run uvicorn` from wherever that pane last was — the old dev tree — so `uv run`
   resolved the wrong project and `load_dotenv(usecwd=True)` loaded the wrong `.env`,
   silently leaving `MUSCAT_REQUIRE_AUTH` at its fail-open default. Fix: the sent
   keystrokes now do `cd '$DEPLOY_PATH' && uv run ...` themselves, and the `new-session`
   fallback gets an explicit `-c "$DEPLOY_PATH"`.
10. **Reverted the hard-coded absolute paths back to Actions variables**, so each job
    resolves its own value — same value per job as before, but no longer published in a
    public repo.

### Amendments adopted from PR #119 review round 2 (2026-08-31)
11. **`cd ""` does not fail, so the amendment-10 "unset var fails closed" claim was
    wrong.** Verified directly: `cd ""` exits nonzero under bash (`set -e` catches it),
    but exits 0 and leaves cwd unchanged under sh, dash, and zsh. The deploy account's
    login shell is zsh (`/etc/passwd`), and `ssh user@host <<EOF` with no remote command
    runs the login shell against the heredoc — so on the actual target, an unset var
    would silently `git fetch`/`reset --hard` in the SSH session's default directory
    (the account's home) instead of aborting. Fixed with the portable, shell-independent
    guard `: "${VAR:?msg}"` (POSIX parameter expansion, not reliant on `set -e`) right
    after each var is read, verified to abort in bash/sh/dash/zsh alike.
12. **Split the shared `vars.DEPLOY_PATH` / `vars.DEPLOY_TMUX_SESSION` names into
    per-job variables** (`DEPLOY_PATH_PRODUCTION` / `DEPLOY_TMUX_SESSION_PRODUCTION`,
    `DEPLOY_PATH_STAGING` / `DEPLOY_TMUX_SESSION_STAGING`). The identical name in both
    jobs only stayed safe if the values were always set at *Environment* scope, never
    *repository* scope — one repo-level `DEPLOY_PATH` would silently feed both jobs, and
    the staging job would `git reset --hard origin/test` inside the production checkout.
    Distinct names remove that failure mode regardless of which scope they're set at.

### Explicitly out of scope here
- Dedicated service user / systemd (tracked in issue #50, Cloudflare / systemd).
- `systemd vs tmux` decision (deferred; both servers stay under tmux for phase 1).
- Multi-host durable queue worker architecture (issue #51).
- Residual `#81` / `#115` single-CCD data cleanup.
- `#101` `-prod` engine conda envs (orthogonal host work; see `DEPLOYMENT.md` Engine
  checkouts section).

---

## Known host facts (verified 2026-08-29)

- `/ut2` is a symlink to `/raid_ut2/home`; `/ut2/jerome` and `/raid_ut2/home/jerome` are
  the **same inode** (`os.path.samefile` → same). So `$HOME/deploy/...` and
  `/raid_ut2/home/jerome/deploy/...` are physically identical today.
- `$HOME=/ut2/jerome`. No `~/deploy` exists yet — phase 1 creates it.
- Ports 8000/8001 are production's (nginx/uvicorn); 8002/8003 are free.
- `deploy.yml` only deploys on `push: branches: [main]`; secrets are unset, so the
  workflow is currently inert. The fallback at line 47 is what fires destructively the
  moment `DEPLOY_*` secrets are set.
- Nightly cron runs as `jerome` and currently points `MUSCATDB_ROOT` at
  `/ut2/jerome/github/research/project/muscat-db` (the dev tree):
  ```
  MUSCAT_OBSLOG_DIR=/ut2/muscat/obslog
  MUSCATDB_ROOT=/ut2/jerome/github/research/project/muscat-db
  30 17 * * * cd $MUSCATDB_ROOT && bash scripts/download_catalogs.sh >> ... && uv run muscat-db scan-yesterday >> ... && uv run muscat-db build-db >> ...
  ```

---

## Phase 0 — Backups & preconditions (host)

1. Confirm zero running photometry/transit jobs (check `:8001/healthz` + `ps`).
2. Take the daily backup required by `AGENTS.md`, plus a pre-deploy one, and verify it
   opens:
   ```bash
   sqlite3 muscat.db ".backup '$HOME/temp/muscat.db.backup-<ts>-predeploy.sqlite'"
   sqlite3 "$HOME/temp/muscat.db.backup-<ts>-predeploy.sqlite" "PRAGMA integrity_check;"
   ```
3. `ss -ltnp` re-confirm 8002/8003 are free.

## Phase 1 — Create the two checkouts (host)

```bash
mkdir -p "$HOME/deploy/main" "$HOME/deploy/test"
git clone -b main <repo> "$HOME/deploy/main/app"
git clone -b test <repo> "$HOME/deploy/test/app"
uv sync   # in both checkouts. use --dev for prod (it hosts the GUI + cron); staging may be plain
```

Keep `deploy/main/app` tracking `origin/main` and `deploy/test/app` tracking
`origin/test` so `deploy.yml`'s `git fetch origin <branch>` / `git reset --hard
origin/<branch>` target the right ref.

## Phase 2 — `.env` files (host, gitignored)

> Implementation note: paths are written **absolute** (dotenv does not expand `$HOME`);
> `MUSCAT_REQUIRE_AUTH=1` is set in both (bare-uvicorn launch skips `--nginx`); the prod
> `.env` copies the running server's real `LCO_API_TOKEN` / `MUSCAT_DB_SECRET` /
> `ASTROMETRY_NET_API_KEY` / `MUSCAT_LCO_DIR=/data` (amendment 6) so a fresh deploy
> session preserves current behaviour.

- **Production** `$HOME/deploy/main/app/.env`:
  ```
  MUSCAT_DB_PATH=/raid_ut2/home/jerome/github/research/project/muscat-db/muscat.db
  MUSCAT_OBSLOG_DIR=/ut2/muscat/obslog
  MUSCAT_PROSE_DIR=$HOME/ql/prose
  MUSCAT_TIMER_DIR=$HOME/ql/timer
  MUSCAT_TTV_DIR=$HOME/ql/harmonic
  MUSCAT_LCO_MONITOR_ENABLED=1
  MUSCAT_LCO_ALLOW_SUBMIT=1
  MUSCAT_MAX_FULL_JOBS=1
  MUSCAT_OLLAMA_URL=http://127.0.0.1:11434
  ```
  (Copy any other secrets the current dev `.env` carries that production needs.)

- **Staging** `$HOME/deploy/test/app/.env`:
  ```
  MUSCAT_DB_PATH=$HOME/deploy/test/muscat_test.db
  MUSCAT_OBSLOG_DIR=$HOME/deploy/test/obslog
  MUSCAT_PROSE_DIR=$HOME/deploy/test/prose
  MUSCAT_TIMER_DIR=$HOME/deploy/test/timer
  MUSCAT_TTV_DIR=$HOME/deploy/test/harmonic
  MUSCAT_LCO_MONITOR_ENABLED=0
  MUSCAT_MAX_FULL_JOBS=0
  MUSCAT_OLLAMA_URL=http://127.0.0.1:11434
  # MUSCAT_LCO_ALLOW_SUBMIT intentionally left unset
  ```
  `mkdir -p` the staging data dirs (`test/obslog`, `test/prose`, `test/timer`,
  `test/harmonic`).

## Phase 3 — Nightly cron refresh (host) — staging DB seeding + periodic (Q2)

- **Seed once** (never `cp` — WAL safety):
  ```bash
  sqlite3 "$PROD_DB" ".backup '$HOME/deploy/test/muscat_test.db'"
  ```
- **Periodic refresh** is part of the Phase 6 cron rewrite: after prod's
  `build-db`, re-seed staging and re-scan from staging's own `MUSCAT_OBSLOG_DIR` — but
  **no `build-db` on staging**, confirmed destructive at execution (Gate D finding):

  ```bash
  sqlite3 "$PROD_DB" ".backup '$HOME/deploy/test/muscat_test.db'" &&
  cd "$HOME/deploy/test/app" && MUSCAT_OBSLOG_DIR="$HOME/deploy/test/obslog" uv run muscat-db scan-yesterday
  ```
  This keeps `muscat_test.db` a fresh copy of prod every night and exercises the scan
  path against staging's own obslog tree — fully isolated from the shared
  `/ut2/muscat/obslog`. `build-db` is deliberately left out: it drops and rebuilds
  `frames`/`summaries`/`targets` from *only* the CSVs under `MUSCAT_OBSLOG_DIR`, and
  staging's tree starts empty by design, so chaining it after the `.backup` reseed wipes
  the reseed to 0 rows every night. Run `build-db` on staging by hand when actually
  testing that command; don't wire it into the nightly chain.

  **This is deliberately a scanner smoke test, not a data-accumulation step.**
  Nightly `scan-yesterday` writes CSVs under staging's `MUSCAT_OBSLOG_DIR`, but
  with no `build-db` and no `ingest-date` following it, nothing loads those CSVs
  into `muscat_test.db` — the next night's `.backup` reseed discards them anyway.
  The point of running it is to catch scanner regressions against a real
  (if isolated) obslog tree, not to give staging its own accumulating dataset.
  If staging should instead hold its own night's data on top of the prod
  snapshot, swap this step for `ingest-date` (adds to the existing tables
  instead of dropping them, unlike `build-db`) — that is a real behavior
  change to what the production cron does and needs its own decision, not an
  assumption baked into this plan.

## Phase 4 — Amend `deploy.yml` (*repo*, PR to `test`) — the code change

**Superseded (2026-09-01, issue #131): `deploy.yml` never worked and has been deleted.**
GitHub-hosted runners cannot reach this host by SSH without the VPN, so every push-driven
deploy this section describes was dead on arrival regardless of secrets. Kept below as the
historical record of what PR #119 actually built and how review found and fixed its bugs
(amendments 8–12 still apply conceptually to `deploy/pull-deploy.sh`'s tmux relaunch logic,
which is the same command, just invoked from cron instead of over SSH) — see "How deploys
reach this host" above and Gate F below for what replaced it.

- **Two explicit jobs** (`deploy-production`, `deploy-staging`), not a `strategy.matrix`
  — a matrix job's `if` cannot see the `matrix` context, so it cannot gate its own
  job-level `environment:`, and both legs (and both Environments) would run on every
  push. Each job instead carries its own `if: github.ref_name == 'main' | 'test'`.
- **Prod job** (`environment: production`):
  - Drop `--reload` from the launch line (`--port 8001` only).
  - `DEPLOY_PATH`/`DEPLOY_TMUX_SESSION` come from `vars.DEPLOY_PATH_PRODUCTION` /
    `vars.DEPLOY_TMUX_SESSION_PRODUCTION` — a name distinct from staging's, so a
    variable accidentally set at *repository* scope (instead of per-Environment) can
    only ever feed this one job, never cross-contaminate the other checkout. No
    `$HOME`/dev-checkout fallback — an unset/empty var is caught by the portable
    `: "${VAR:?msg}"` guard (verified to abort in bash/sh/dash/zsh; a bare `cd ""` does
    *not* fail under the deploy account's actual shell, zsh) instead of silently landing
    on the dev tree or the SSH session's home directory.
  - The tmux launch command carries its own `cd "$DEPLOY_PATH" &&` (send-keys runs in an
    existing pane whose cwd the script's own `cd` never reaches); the `new-session`
    fallback gets an explicit `-c "$DEPLOY_PATH"`.
- **Staging job** (`environment: staging`): same shape, `vars.DEPLOY_PATH_STAGING` /
  `vars.DEPLOY_TMUX_SESSION_STAGING`, `git fetch/reset origin/test`, uvicorn `--port
  8003`, no `--reload`; gated on the same `configured` secret check (stays inert until
  secrets are set).
- `concurrency: group: deploy-${{ github.ref }}` stays workflow-level and per-ref, so
  prod (`main`) and staging (`test`) runs do not cancel each other.
- Keep `DEPLOY_*` secrets unset (per the issue's ordering — arming deploy must not be
  able to hit the old tree before Phases 1–3 exist).
- CI: `ruff` + fast `pytest` green.

## Phase 5 — nginx staging block (root)

- Add `deploy/nginx-staging.conf`: a second `server { listen 127.0.0.1:8002; ... }`
  proxying to `:8003`, with the **same** `/etc/nginx/.htpasswd-muscatdb`, the same
  `/socket.io` websocket + `X-MuSCAT-Proxy-Secret` include, and the same
  `client_max_body_size 20m`.
- Install to `sites-available`, symlink into `sites-enabled`, `nginx -t`, reload.

## Phase 6 — Move nightly cron to the prod checkout (host, `jerome`)

- Repoint the cron `MUSCATDB_ROOT` from
  `/ut2/jerome/github/research/project/muscat-db` to `$HOME/deploy/main/app`, and add the
  Phase 3 staging-refresh steps. The dev tree then becomes pure dev — free to
  branch-switch with nothing live depending on its working tree.

## Phase 7 — Bootstrap staging; install the pull-deploy cron entries; final gate

**Rewritten (2026-09-01, issue #131) — no `DEPLOY_*` Actions vars/secrets involved.**
Push-triggered SSH deploy never worked (see "How deploys reach this host" above); the
final gate is installing `deploy/pull-deploy.sh`'s cron entries and verifying they deploy,
not setting secrets.

- Bootstrap staging once, in tmux session `muscatdb-test` — the same direct command
  `deploy/pull-deploy.sh` and `deploy.yml`'s old staging job used, **not**
  `restart --nginx` (that command hardcoded port 8001 regardless of `--port` until fixed
  in #132; run from the staging checkout it would have stopped whatever was listening on
  8001 — production — and brought staging up in its place):
  ```bash
  cd "$HOME/deploy/test/app" && uv run uvicorn muscat_db.web:sio_app --host 127.0.0.1 --port 8003
  ```
  Staging's `.env` already sets `MUSCAT_REQUIRE_AUTH=1`, so `--nginx`'s only other effect
  (`_prepare_nginx_auth`) costs nothing to skip.
  Verify: `:8003/healthz` → 200; `:8002` (nginx) → 401 (basic auth, same htpasswd);
  `:8001` untouched.
- Smoke-test staging: a `--test_run` photometry/preview run writes only to
  `$HOME/deploy/test/*`; the production DB is unchanged; an LCO submit is refused
  (`MUSCAT_LCO_ALLOW_SUBMIT` unset).
- **Final gate:** install the two cron entries (one per checkout) that run
  `deploy/pull-deploy.sh` on a poll interval — see Gate F below for the exact lines. From
  that point on, a push to `main`/`test` really does redeploy, on the next poll.

---

## Verification checklist
- `nginx -t` passes with both sites enabled.
- `:8001` / `:8003` uvicorn refuse a direct unauthenticated `/` (401); `/healthz` → 200.
- Staging `build-db` never touches the production `muscat.db` (separate file).
- Cron now runs from `$HOME/deploy/main/app` (log paths under the new checkout).
- Repo CI (`ruff`, fast `pytest`) green on `deploy/pull-deploy.sh` and its tests
  (`tests/test_pull_deploy.py`).

## Open items to confirm at execution
- ~~**matrix vs. explicit jobs**~~ → **resolved: two explicit jobs** (deploy.yml PR #119,
  amended after review). A `strategy.matrix` job's `if` cannot see the `matrix` context,
  so it cannot gate its own job-level `environment:` — both legs would run (and both
  Environments get touched) on every push. `deploy-production` and `deploy-staging` each
  carry their own job-level `if: github.ref_name == 'main' | 'test'` instead;
  `concurrency: group: deploy-${{ github.ref }}` stays per-ref so prod/staging runs never
  cancel each other.
- ~~**Staging periodic-refresh chain**~~ → **resolved, the other way**: re-scanning
  staging's own (fully isolated) `MUSCAT_OBSLOG_DIR` and then running `build-db` against
  it is actively destructive, not just a style choice — see the Gate D finding below.
  `build-db` drops `frames`/`summaries`/`targets` and rebuilds only from whatever CSVs
  exist under its `MUSCAT_OBSLOG_DIR`. Staging's tree starts empty by
  design (#71's isolation), so running `build-db` there right after a `.backup` reseed
  wipes the reseed back to 0 rows. Nightly chain drops `build-db` for staging entirely;
  `.backup` (realistic data) + `scan-yesterday` (CSV-only, harmless) is what runs.
- ~~**Final `deploy.yml` becomes the source of truth**~~ → **resolved, the other way**
  (2026-09-01, issue #131): `deploy.yml` never worked (GitHub-hosted runners cannot reach
  this host by SSH without the VPN) and has been deleted. `deploy/pull-deploy.sh`, run
  from cron, is the source of truth for the exact launch commands now; keep
  `notes/DEPLOYMENT.md`'s verification one-liners in sync with it instead.

---

## Execution status (2026-08-29)

**Done**
- Phase 0: daily (2026-08-29) + predeploy backups taken, `PRAGMA integrity_check` ok;
  no running photometry/transit jobs; 8002/8003 free.
- Phase 1: `$HOME/deploy/{main,test}/app` cloned (main / test), `uv sync` (prod `--dev`,
  staging plain). Both track their origin branch.
- Phase 2: prod `.env` and staging `.env` written (gitignored), with absolute paths and
  `MUSCAT_REQUIRE_AUTH=1`; verified load in a clean env.
- Phase 3: staging DB seeded from prod via `sqlite3 .backup` (integrity ok).
- Phase 4 (repo): deploy.yml + `deploy/nginx-staging.conf` → **PR #119** (CI green);
  plan doc committed there too. Review round 1 (2026-08-30) found the tmux launch never
  reached the new checkout (amendment 9) and the matrix couldn't gate its own
  `environment:` (amendment 8); both fixed 2026-08-31 along with reverting to Actions
  variables (amendment 10, two explicit jobs instead of a matrix). Review round 2
  (2026-08-31) found the reverted-to variables shared one name across both jobs
  (amendment 12) and that the "unset var fails closed" claim was wrong under the
  deploy account's actual shell (amendment 11); both fixed same day.
- Phase 4b (repo, discovered gap): **PR #120** — `build-db` (and the other `--db` CLI
  commands) now default `--db` from `MUSCAT_DB_PATH`, red-green tested. Required before the
  cron/refresh moves, else `build-db` would write a fresh `./muscat.db` in each checkout.
- Release (2026-08-31): **PR #125** merged `test → main` as a merge commit. This lands
  PR #119 and #120 on `main`, but merging alone does not redeploy anything — see the
  correction below and in Gate B/C.
- Gate C (2026-09-01): `$HOME/deploy/main/app` synced by hand to `origin/main` (`3deda33`)
  and cut over live in tmux `muscatdbgui` — `:8001/healthz` 200, `:8001/` and `:8000/`
  401, `build-db --help` confirms `--db` now defaults from `MUSCAT_DB_PATH` (PR #120 live
  in prod).
- Gate D / Phase 6 (2026-09-01): cron `MUSCATDB_ROOT` repointed to `$HOME/deploy/main/app`;
  staging-refresh steps added (`.backup` reseed + isolated `scan-yesterday`, **no**
  `build-db` — see the finding below and [DEPLOYMENT.md](DEPLOYMENT.md#shared-input-paths-must-be-pinned-not-left-home-relative)). `logs/` created in both deploy
  checkouts (gitignored, cron's `>>` redirection needs the directory to pre-exist; a
  missing `logs/` would fail closed and abort the rest of the `&&` chain, not silently
  skip). `sqlite3` CLI is not installed on this host — substituted Python's stdlib
  `sqlite3.Connection.backup()`, same backup-API safety against a live WAL DB the plan
  called for, verified standalone (~11s against the live prod DB, no tearing).
- Gate E / Phase 5 (2026-09-01, root): installed `deploy/nginx-staging.conf` as
  `/etc/nginx/sites-available/muscat-db-staging` (the file's own header comment names it
  this way, matching production's `muscat-db` — the plan text below originally said
  `muscat-staging`, corrected), symlinked into `sites-enabled`, `nginx -t` + reload clean.
  `:8002` listening, `curl 127.0.0.1:8002/` → `401` (`auth_basic` firing correctly with no
  backend on `:8003` yet — that's Gate F's bootstrap step).

**Blocked / not yet done**
- Phase 7 (pull-deploy bootstrap): bootstrap/verify the staging server, install
  `deploy/pull-deploy.sh`'s two cron entries, and confirm a real push deploys on the next
  poll. This is the final gate.

**Correction (2026-08-31, post #125):** the hand-off checklist below originally had Gate B's
`main` push auto-redeploying production and Gate C verifying that redeploy. It doesn't — the
#125 merge triggered deploy.yml (run `33381068874`), and `Check deploy secrets` reported
`configured=false` (no `DEPLOY_*` secrets/vars exist at repo or environment scope — confirmed
via `gh secret list`, `gh variable list`, and both `production`/`staging` environments), so
every later step was skipped and production kept serving unchanged. Gate F is intentionally
last (see the issue's original sequencing: settle the host layout and verify everything else
before arming secrets), so Gates C and D now do the checkout sync **by hand** instead of
relying on CI. Gate B and C below are corrected accordingly.

**Second correction (2026-09-01, issue #131): the `deploy.yml` mechanism above could never
have worked at all, secrets or not.** Both jobs ran on GitHub-hosted runners, and this host
is not reachable by SSH from outside without the VPN. No self-hosted runner was ever
registered either. The `configured=false` skip above made every push look like a clean
no-op, so this stayed invisible through three reviews of PR #119 — Gate F would have found
it the hard way, since setting the secrets arms an SSH step that then just fails to connect.
Decision: pull-based deploy instead — `deploy/pull-deploy.sh`, run from cron inside each
checkout, polls `git ls-remote origin <branch>` and redeploys on a new SHA. Outbound only,
no inbound path, no runner (rejected: public repo, a fork PR could run arbitrary code on a
self-hosted one, unacceptable on the host holding the production database), no SSH key held
by GitHub. `deploy.yml` is deleted; the four `DEPLOY_PATH_*`/`DEPLOY_TMUX_SESSION_*` Actions
variables are now unused (never set — see above — so nothing to unset). Gate F below is
rewritten accordingly: installing the cron entries and confirming a deploy, not secrets.

**Findings beyond the original plan**
- `MUSCAT_REQUIRE_AUTH` is set to 1 by `restart --nginx` (`_prepare_nginx_auth`); a bare
  `uvicorn` launch skips it, so both `.env` files set `MUSCAT_REQUIRE_AUTH=1` explicitly.
- `load_dotenv` does not expand `$HOME` or `~`, so all `.env` path values are absolute.
- **`build-db` on staging is destructive against an isolated `MUSCAT_OBSLOG_DIR` (found
  2026-09-01, executing Gate D).** Ran the Phase 3 chain by hand before wiring it into
  cron: `.backup` reseed (9,547,144 frames) → staging `scan-yesterday` → staging
  `build-db --db muscat_test.db` left `frames`/`summaries`/`targets` at **0 rows**.
  `build_db()` unconditionally drops and rebuilds those tables from *only* the CSVs under
  `MUSCAT_OBSLOG_DIR`, and staging's tree is empty by design (#71's isolation from the
  shared production tree) — so any `build-db` run there wipes whatever `.backup` just
  seeded. Restored via a second `.backup` (10.4s, 9,547,144 frames back). Nightly chain
  drops `build-db` for staging; keeps `.backup` + `scan-yesterday` only. `build-db` on
  staging is now a manual, deliberate action, not an automatic one.
- `OBSLOG_BASE` (`muscat_db/instruments.py`) is a module-level constant read once via
  `os.environ.get(...)` at import time. A crontab's top-of-file env vars (here
  `MUSCAT_OBSLOG_DIR=/ut2/muscat/obslog`, for prod) are exported to every job process
  spawned from that crontab, and `load_dotenv()` does not override an already-set OS env
  var — so staging's own `.env` value is silently shadowed unless the staging commands
  in the cron line explicitly prefix `MUSCAT_OBSLOG_DIR=...` on the command itself. Without
  that prefix, staging's `scan-yesterday`/`build-db` would resolve `OBSLOG_BASE` to
  production's shared tree, reproducing the #66/#71 incident under the new cron.
- `sqlite3` CLI is not installed on this host (`command -v sqlite3` fails). Substituted
  Python's stdlib `sqlite3.Connection.backup()` (`/usr/bin/python3 -c "..."`, absolute
  path — cron's `PATH` is minimal, same reasoning as the existing `uv` absolute-path
  calls) — same backup-API guarantee against a live WAL-mode DB, no CLI dependency to
  install.

---

## Hand-off checklist — complete Phases 5–7 (2026-08-29)

Execution is blocked on sudo, PR review/merge, and org admin. Work through the gates in
order; verify each gate before moving on.

### Gate A — Merge PRs onto `test` (needs a human reviewer)
1. Review **PR #119** (deploy.yml matrix + `deploy/nginx-staging.conf` + plan doc) →
   merge to `test`.
2. Review **PR #120** (`build-db --db` from `MUSCAT_DB_PATH`, red-green tested) → merge
   to `test`. No explicit `--db` needed in the cron once this lands — the default resolves
   `MUSCAT_DB_PATH` from the checkout's `.env`.

> Self-approval is not possible on `test` (requires a non-author approval). Here the
> issue's body says `Refs #26` — it outlives the merge, so **close by hand** at release.

### Gate B — Release `test → main` — **done** (2026-08-31, PR #125)
3. ~~`gh pr create --base main --head test` (the only PR needing an explicit base).~~ done.
4. ~~Merge with a **merge commit, never squash**~~ (ruleset on `main` enforces this; a squash
   recurses into add/add conflicts on the next test→main merge — see AGENTS.md). Done —
   PR #125 merged as commit `3deda33`.
5. Deploy.yml runs on the `main` push but does **not** redeploy anything: `Check deploy
   secrets` finds no `DEPLOY_*` secrets (Gate F hasn't run yet), so every later step is
   skipped and production keeps serving from wherever it already was. Confirmed on the
   #125 push (run `33381068874`, conclusion `success` with the deploy steps skipped).
   `$HOME/deploy/main/app` is **not** touched by this push — Gate C below does that by hand.

### Gate C — Sync and verify the prod checkout (no sudo needed; done by hand, not via CI)
Gate F is deliberately last (see the issue's original sequencing), so nothing moves the
checkout automatically yet. Mirror by hand what deploy.yml's production job will eventually
do once secrets are set:
6. `cd $HOME/deploy/main/app && git fetch origin main && git reset --hard origin/main && uv sync --dev`.
7. **This is the actual production cutover, not a refresh — do it in a window where you can
   watch `:8001` come back.** Relaunch uvicorn in tmux `muscatdbgui` exactly as `deploy.yml`
   used to (that file is deleted as of 2026-09-01 — see "How deploys reach this host" above
   — the same tmux relaunch logic now lives in `deploy/pull-deploy.sh`): stop the old process with a `C-c` sent into
   the pane's own shell, then send the launch command *with its `cd`* into that same
   keystroke — `send-keys` types into the pane's existing shell, which never saw step 6's
   `cd`, so a bare launch command here would relaunch from wherever `muscatdbgui` was last
   sitting (the old dev tree per #26) and load its `.env`, the exact bug this plan exists to
   fix. Skipping the `C-c` instead leaves the old process holding `:8001`, so the new one
   fails to bind.
   ```
   tmux send-keys -t muscatdbgui "" C-c   # then wait a couple of seconds
   tmux send-keys -t muscatdbgui "cd /ut2/jerome/deploy/main/app && uv run uvicorn muscat_db.web:sio_app --host 127.0.0.1 --port 8001" Enter
   ```
8. `:8001/healthz` → 200; full `/` still 401 unauthenticated.
9. From `$HOME/deploy/main/app`: `uv run muscat-db build-db --help` — confirm default
   `--db` resolves to the production path (proves PR #120 is live).

### Gate D — Phase 6: move the nightly cron (host, `crontab -e`) — **done** (2026-09-01)
10. ~~Repoint `MUSCATDB_ROOT=/ut2/jerome/deploy/main/app`~~ done — nightly ingest now runs
    from the prod checkout; no explicit `--db` (`.env` supplies `MUSCAT_DB_PATH`, fix is
    live since Gate C synced the checkout).
11. Add staging-refresh steps after prod ingest — **without `build-db`**, confirmed
    destructive against staging's empty, isolated `MUSCAT_OBSLOG_DIR` (see the finding
    above: it drops and rebuilds from CSVs only, wiping a fresh `.backup` seed to 0 rows).
    The production DB stays at its unchanged location (see the layout table), **not**
    under `$MUSCATDB_ROOT` — a `.backup` against a nonexistent source silently creates an
    empty destination DB (no error), so the wrong source here would leave staging looking
    fine but empty. `sqlite3` CLI isn't installed on this host, so the backup step uses
    Python's stdlib `sqlite3.Connection.backup()` instead (same backup-API guarantee):
    - `/usr/bin/python3 -c "import sqlite3; s=sqlite3.connect('file:/ut2/jerome/github/research/project/muscat-db/muscat.db?mode=ro',uri=True); d=sqlite3.connect('$MUSCAT_TEST_DB'); s.backup(d); d.close(); s.close()"`
    - from `$MUSCAT_TEST_ROOT`: `MUSCAT_OBSLOG_DIR=$MUSCAT_TEST_OBSLOG_DIR scan-yesterday`
      only — the explicit env-var prefix matters here: cron's top-of-file
      `MUSCAT_OBSLOG_DIR` is exported to every job process, and `load_dotenv()` won't
      override an already-set OS var, so staging's own `.env` value would otherwise be
      silently shadowed (see the finding above).
    - `build-db` on staging is intentionally **not** in the nightly chain — run it by hand
      when specifically testing that command.
    - Logs land in each checkout's own `logs/` (created 2026-09-01, gitignored,
      pre-created since cron's `>>` redirection needs the directory to exist first).
    - Full chain recorded in [DEPLOYMENT.md](DEPLOYMENT.md#shared-input-paths-must-be-pinned-not-left-home-relative)
      rather than a tracked `cronjob.txt` (see #129 — the root-level file was dropped as
      host-specific; the literal crontab line lives alongside the rest of this file's
      deliberately-recorded host state instead).

### Gate E — Phase 5: nginx (needs **sudo**, interactive auth) — **done** (2026-09-01)
12. ~~`sudo cp $HOME/deploy/main/app/deploy/nginx-staging.conf /etc/nginx/sites-available/muscat-staging`~~
    done, as `muscat-db-staging` — the config file's own header comment names it that way
    (matching production's `muscat-db`), not `muscat-staging` as originally written here.
13. ~~Symlink into `sites-enabled`, `sudo nginx -t`, `sudo systemctl reload nginx`.~~ done,
    clean.
14. Verified `:8002` is listening and `curl 127.0.0.1:8002/` → `401` (`auth_basic` firing
    correctly). Full reverse-proxy-to-`:8003` verification waits for Gate F's staging
    bootstrap — nothing is listening on `:8003` yet.

### Gate F — Phase 7: bootstrap staging; install the pull-deploy cron entries (host, `jerome`)

**Rewritten (2026-09-01, issue #131) — no Actions vars/secrets, no org admin needed;**
everything here runs as `jerome` on the host.

15. Bootstrap staging once, in tmux session `muscatdb-test` — **not** `restart --nginx`
    (see Phase 7 above for why: it hardcoded port 8001 regardless of `--port`, which from
    the staging checkout would have stopped production and brought staging up in its
    place; fixed in #132, but the direct command is what `deploy/pull-deploy.sh` and
    `deploy.yml`'s old staging job both actually ran, so use it here too):
    ```bash
    cd $HOME/deploy/test/app && uv run uvicorn muscat_db.web:sio_app --host 127.0.0.1 --port 8003
    ```
    Verify `:8003/healthz` → 200, `:8002` → 401, `:8001` untouched.
16. Create the Slack webhook file `pull-deploy.sh` reads on failure, same convention as
    `/etc/muscat-db/proxy-secret` (root-owned directory, file mode 600, readable only by
    the deploy account):
    ```bash
    sudo install -d -m 755 -o root -g root /etc/muscat-db
    sudo install -o jerome -g root -m 600 /dev/stdin /etc/muscat-db/slack-webhook-url \
      <<< '<the SLACK_WEBHOOK_URL value — same webhook notify_slack.yml already uses>'
    ```
    Not committed, not printed into any log or doc — same handling as the proxy secret.
    Without this file, a failed deploy still exits non-zero and logs `FAILED` (see
    `test_missing_webhook_file_still_fails_loudly_not_silently`), it just has no Slack
    alert, so this step is important but not blocking for the cron entries below.
17. Install the two cron entries (one per checkout), invoking `deploy/pull-deploy.sh` **at
    its path inside each checkout**, not a separate copy elsewhere — so what deploys and
    what `git log` inside that checkout shows are always the same tracked file, per #131's
    constraint. Polling every 5 minutes; adjust if that's too chatty or too slow for how
    often `main`/`test` actually move:
    ```
    */5 * * * * /ut2/jerome/deploy/main/app/deploy/pull-deploy.sh main muscatdbgui 8001 >> /ut2/jerome/deploy/main/app/logs/pull-deploy.log 2>&1
    */5 * * * * /ut2/jerome/deploy/test/app/deploy/pull-deploy.sh test muscatdb-test 8003 >> /ut2/jerome/deploy/test/app/logs/pull-deploy.log 2>&1
    ```
18. Verify it actually deploys: push a trivial commit to `test`, wait for the next poll,
    confirm `$HOME/deploy/test/app`'s `HEAD` moved and `:8003/healthz` still returns 200
    after the relaunch — not just a silent no-op. Check `logs/pull-deploy.log` for the
    `deploying ... -> ...` / `deployed ... at ...` lines. Repeat against `main` in its own
    window once staging is confirmed — that push is a real production redeploy.

    **2026-09-06:** both cron entries installed on ut2 (`*/5 * * * *`, one per
    checkout). Both checkouts were manually synced first (staging was 69 commits
    behind), then each bootstrapped its `logs/pull-deploy-last-good-sha` marker
    from the next real poll rather than a hand-run — staging's from a manual
    trigger, production's from cron firing on its own, confirming the mechanism
    works unattended. This commit is the trivial push exercising the actual
    deploy path end to end. The Slack webhook file (`/etc/muscat-db/slack-webhook-url`)
    is still not installed, so a failure here would log `FAILED` but not alert.

    **2026-09-06, same day — real outage:** staging's next real target (this
    file's own "Gate F cron install" commit, `1e38edf`) hit the exact failure
    mode #131 had flagged as a risk: three consecutive ticks (09:45, 09:50,
    09:55 UTC) each ran `git reset --hard` to `1e38edf` cleanly, then the old
    `send-keys` relaunch sent `Ctrl-C` into a pane whose sole process was
    `uv run uvicorn` (not a wrapping shell), killing the pane itself; the
    `|| new-session` fallback never fired because tmux reports success for a
    further `send-keys` to an already-dead pane. All three ticks logged
    `FAILED` after `wait_for_healthy` timed out. Production has the identical
    pane shape, so the same tick against `main` would have taken it down the
    same way, unrecoverably, on every subsequent poll. Both cron entries were
    pulled from crontab by hand once this was noticed, before production's
    poll could hit it. Fixed in #146 (`tmux respawn-pane -k`, merged to
    `test` as `257173d`) — see that PR for the full root cause.

    **2026-09-07 — staging cron reinstalled and reverified:** with the fix on
    `test`, the staging entry alone was reinstalled (production's stays out
    deliberately — `main/app` has not received the fix yet, since it only
    lives on `test` pending a release PR). The next real, unattended tick
    (`05:40:03 UTC`) deployed `9064ac6 -> 257173d` — the identical target
    branch/commit shape as the incident above, this time via
    `respawn-pane -k` — and logged `deployed test at 257173d...` at
    `05:40:15 UTC`; `:8003/healthz` confirmed 200 immediately after. The
    Slack webhook file is still not installed. Production's cron entry goes
    back in only after `test` is released to `main` (merge commit, per
    CLAUDE.md) and this same verification is repeated against `main`.

    **2026-09-10 — production cron reinstalled and reverified:** #146
    released to `main` via #148 (merge commit `70de9ec`). Production's entry
    (`main`, `muscatdbgui`, port `8001`) was reinstalled the same day. The
    first real, unattended tick (`04:25:03 UTC`) deployed `5923c3d -> 70de9ec`
    via `respawn-pane -k` and logged `deployed main at 70de9ec` at
    `04:25:15 UTC`; `:8001/healthz` confirmed 200 immediately after, and the
    `muscatdbgui` pane's PID changed cleanly (the old process was replaced in
    place, not killed outright). The Slack webhook file
    (`/etc/muscat-db/slack-webhook-url`) was installed on 2026-09-08, so
    failure alerts now page Slack in addition to logging `FAILED`. Both
    cron entries are now installed and verified end to end.

### Final verification (from the plan)
- `:8001` / `:8003` refuse unauthenticated `/` (401); `/healthz` → 200.
- Staging `build-db` never touches prod `muscat.db`.
- Prod `:8001` and prod cron both healthy on the new checkout.
- Close issue #26 by hand.

**True as of 2026-09-10:** production's cron entry is reinstalled and
reverified against a real unattended tick (see the 2026-09-10 entry above),
the same way staging's was on 2026-09-07. Both checkouts now redeploy
automatically on every push to their branch. #26 and #131 are closed.

**Live-verification reminders:** after deploy the server runs via bare `uvicorn`
(no `--reload`); HTML/JS changes need a server restart to show. Server runs in tmux
`muscatdbgui` (prod) / `muscatdb-test` (staging).


### Recovery after a reboot or web-process exit (#483)

The production and staging deploy polls each take a lock in their checkout's
`logs/` directory. If the checkout matches its last verified SHA and its
loopback port refuses a connection, the poll starts the installed web command
in the configured tmux session and waits for `/healthz`. The app always runs
in the session's window named `web`, and deploy and recovery both act on that
window only. Recovery restarts a `web` window still there (nothing is
listening, so it holds the app's own dead pane); otherwise it opens a new
`web` window beside any other panes, or creates the session if it is missing.
A deploy into an existing session with no `web` window refuses, alerts and
names the `tmux rename-window` command to run: it cannot tell which window
holds the app. Git network calls
time out after `PULL_DEPLOY_GIT_TIMEOUT_S` (120 s) and `uv sync` after
`PULL_DEPLOY_UV_TIMEOUT_S` (600 s), so neither can hold the lock and silently
block later polls, recovery included. This path works
offline. The checkout's virtual environment, web settings and configured
database must already be available. A failed recovery is retried by the next
five-minute poll. Recovery alerts report the outage and the return to health.

A slow web response alone does not trigger recovery. Before deliberately
stopping a web server for maintenance, comment out its cron line, or the next
poll starts it again. To verify on staging
after deployment, stop the staging session during an agreed interruption.
Within one poll, check port 8003, the authenticated staging GUI and its
database. At the next planned reboot, repeat the checks for both environments.
