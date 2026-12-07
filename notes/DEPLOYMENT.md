# Deployment & Cluster Inventory

**Host facts probed live from the NIS gateway (`muscat-ut2`) on 2026-07-13; `muscat-ut4` re-probed after returning online.** A living, point-in-time reference for running muscat-db — single-host today, multi-host under the durable work queue in [MUSCATDB-LITE.md](MUSCATDB-LITE.md) §12. All host/load/network facts must be rechecked before any multi-host rollout.

---

## Host deployment (nginx + tmux)

muscat-db runs behind nginx (HTTP Basic Auth) reverse-proxying to uvicorn, inside tmux sessions. There are now **two live environments**, split by feature-landing order in issue #26. Production and staging use **dedicated code checkouts** under `$HOME/deploy/` so no deploy step ever resets the dev tree; the dev checkout (`$HOME/github/research/project/muscat-db`) is pure development.

| | Production | Staging |
|---|---|---|
| **Branch** | `main` | `test` |
| **Checkout** | `$HOME/deploy/main/app` | `$HOME/deploy/test/app` |
| **nginx port (public)** | `:8000` (Basic Auth) | `:8002` (Basic Auth) |
| **uvicorn port (loopback)** | `:8001` | `:8003` |
| **tmux session** | `muscatdbgui` | `muscatdb-test` |
| **`MUSCAT_DB_PATH`** | `$HOME/github/research/project/muscat-db/muscat.db` | `$HOME/deploy/test/muscat_test.db` (seeded nightly from prod) |
| **`MUSCAT_OBSLOG_DIR`** | `/ut2/muscat/obslog` | `$HOME/deploy/test/obslog` (its own copy, never the shared tree) |
| **`MUSCAT_PROSE_DIR`/`TIMER_DIR`/`TTV_DIR`** | `$HOME/ql/{prose,timer,harmonic}` | `$HOME/deploy/test/{prose,timer,harmonic}` |
| **`MUSCAT_MAX_FULL_JOBS`** | `1` | `0` (staging never runs full jobs) |
| **`MUSCAT_LCO_MONITOR_ENABLED`** | `1` | `0` |
| **`MUSCAT_LCO_ALLOW_SUBMIT`** | set | unset — can never book telescope time |

`deploy/pull-deploy.sh` deploys each branch to its own checkout, run from a cron entry per checkout (branch, tmux session and port are its three arguments). The script polls `git ls-remote` for a new SHA, resets to it, relaunches, then verifies `/healthz` before recording the deploy as good. The earlier `deploy.yml` push deploy was deleted in #133: GitHub-hosted runners cannot reach this host without the VPN, so it never worked, and the `DEPLOY_PATH_*`/`DEPLOY_TMUX_SESSION_*` actions variables it would have used are unused. Each checkout's `.env` pins the absolute paths above. Both launch uvicorn **without `--reload`** (dropped as part of the #26 host split — see the "Authentication boundary" note below for why `--reload` was harmful). `deploy/setup-nginx.sh` handles first-time nginx setup for production; staging's block lives at `/etc/nginx/sites-available/muscat-db-staging` (`:8002` → `:8003`).

**Cron status (2026-09-10):** both entries are installed and verified. Both went in on 2026-09-06, but staging's next real target hit a real outage the old `send-keys` relaunch could not recover from (fixed in #146 — see `notes/deploy-staging-plan.md` Gate F for the full incident and fix timeline); both entries were pulled by hand before production's poll could hit the same failure. With the fix merged to `test` (`257173d`), staging's entry alone was reinstalled and reverified against a real unattended tick on 2026-09-07. Once #146 released to `main` via #148 (`70de9ec`), production's entry was reinstalled on 2026-09-10 and its first unattended tick deployed `5923c3d -> 70de9ec` cleanly via `respawn-pane -k`, confirmed by `:8001/healthz` returning 200 right after. The Slack failure-alert webhook (`/etc/muscat-db/slack-webhook-url`) was installed on 2026-09-08, so a failed deploy now pages Slack in addition to logging `FAILED`. Gate F (#26, #131) is closed.

Keep nginx's `client_max_body_size` (20m in every `deploy/nginx*.conf`) above `MUSCAT_LCO_ARCHIVE_MAX_PAYLOAD_BYTES` (16 MiB by default). Selecting every row of a large LCO archive search posts several MB of frame metadata, and nginx would otherwise refuse it with an HTML 413 before the app can answer in JSON. A whole-request download posts only the request ID.

The README "Multi-User Deployment" section has the full walkthrough; the essentials:

```bash
# First-time nginx setup (as root)
sudo bash deploy/setup-nginx.sh

# Manage users (writes the htpasswd file + the SQLite users row)
sudo env "PATH=$PATH" uv run muscat-db htpasswd add <user> --group muscatjp
uv run muscat-db htpasswd delete <user>
uv run muscat-db htpasswd list
# Make an existing user admin without touching their password
uv run muscat-db htpasswd promote <user>

# Restrict an LCO proposal's observations and grant users access (issues #144, #228)
# One-time (#354): make access explicit group membership. Dry run first; it
# compares every user's and the anonymous viewer's visible rows before and
# after, and writes nothing if any would change. Restart the server after.
uv run muscat-db access explicit-groups
uv run muscat-db access explicit-groups --apply

uv run muscat-db access restrict <proposal_id>     # revokes the proposal's team (`everyone`, after #354 `muscatjp` + `public`) grant
uv run muscat-db access unrestrict <proposal_id>   # also shares a newly ingested proposal (groups are allow-only)
uv run muscat-db access grant <user> <proposal_id>
uv run muscat-db access revoke <user> <proposal_id>
uv run muscat-db access explain <user> [--target <name>]   # read-only: what <user> sees, per proposal
# Access groups (issue #228): grants are ANDed fields; `user:<name>` is one user
uv run muscat-db access group create <group> [--description "..."]
uv run muscat-db access group add <group> <user>      # / remove
uv run muscat-db access group grant <group> [--proposal P] [--instrument I] [--target T] [--date YYMMDD | --from A --to B] [--note "..."]
uv run muscat-db access group revoke <grant-id>       # kept in group_grants_revoked
uv run muscat-db access group list [<group>]          # read-only
uv run muscat-db access list [--user <user>]
# Scoped viewer (issue #202): sees only the proposals granted to them
uv run muscat-db access scope <user> [--off]
# Scoped viewer + one target under any proposal (issue #228)
uv run muscat-db access grant-target <user> <target>
uv run muscat-db access revoke-target <user> <target>
# Re-key objects and target grants with the current rule; lists dead target grants
uv run muscat-db access target-keys [--dry-run]
# Per-user job caps (issue #265): show, set (0 = unlimited) or clear a user's overrides
uv run muscat-db access limit <user> [--running N] [--queued N] [--reset]
```

A restricted proposal is hidden from `/targets`, `/target`, project pages and
the target APIs for every viewer without a grant; admins
(`htpasswd promote <user>`) see everything, and a request with no authenticated
user is treated as having no grants. Restriction only covers frames whose
`proposal_id` is known, so `access restrict` warns about frames that have none.

A *scoped* viewer (`access scope <user>`) inverts the rule: they see only the
proposals granted to them with `access grant`, and nothing else. Frames with no
PROPID (muscat, muscat2, and blank LCO frames) and any proposal not on their
allowlist are hidden, including proposals ingested later. They get no shared
chat (only a private `@bot` exchange and messages addressed to them), and
`/toi` and `/nexsci` do not flag or link targets outside their scope. Admins are
never scoped. A scoped user with no grants sees nothing.

### Per-user job limits

Each user may run `MUSCAT_USER_MAX_RUNNING` (default 1) full jobs at once and
have `MUSCAT_USER_MAX_QUEUED` (default 5) waiting, counted across photometry,
transit fit and TTV fit together. `0` means unlimited. `access limit` stores a
per-user override on the user row; with no override the site default applies,
admins included.

* A launch over the running cap is queued, not refused, and starts when one of
  the user's jobs finishes. Other users' queued jobs are not held up behind it.
* A launch over the queued cap is refused with HTTP 429 and a message naming
  the limit.
* Test runs take no durable slot and are not counted. A job with no user (an
  instance without an authenticating proxy) is not capped.
* Slots claimed before this feature carry no user, so a user's jobs already
  running at deploy time are not counted until they finish.
* The caps are enforced in the job store (`claim_slot`, `enqueue`), not in the
  request handlers, so the web server and fleet workers share them. On
  PostgreSQL each user's claims and enqueues take a transaction advisory lock.

A scoped viewer can also be given single targets with `access grant-target
<user> <target>`: they then see every observation of that target under any
proposal, and nothing else of the proposals it is in. Target grants apply to
scoped viewers only; the command refuses anyone else. `access explain <user>`
lists them. A target first observed under a new spelling after the viewer's
grants were resolved is picked up on the next request.

Target grants (`grant-target`, `group grant --target`) match by *target key*
(`src/muscat_db/target_keys.py`): the host-level normalized name, so case,
spaces, hyphens, leading zeros, candidate suffixes (`.01`) and planet letters
(`b`) do not matter, and `TOI1234` covers an `OBJECT` of `TOI-1234` or
`TOI 01234.01`. The key ignores the target page's name overrides: renaming a
target regroups it for display and never changes who can see it. Keys are
stored per object (`object_keys`) and per grant (`group_grants.target_key`),
written by `ingest-date` and `build-db`. After deploying a change to the key
rule, run `uv run muscat-db access target-keys --dry-run`: it lists every grant
the new rule would re-key and every target grant that would match nothing.
Then run it without `--dry-run`, or let the nightly `build-db` do it.

Connect to production via SSH tunnel: `ssh -L 8000:localhost:8000 <user>@muscat-ut2` → http://localhost:8000. Staging's public port is `:8002` (`ssh -L 8002:localhost:8002`).

### When the site stalls

Pages load slowly or nginx answers 500 while the server process is still up:
plain `def` routes share one pool of about 40 worker threads, and slow requests
can hold all of them. Production stalled this way twice on 2026-11-07, on
Jobs-page status polls. `/healthz` and the `/_auth/cf` login check no longer
wait in that pool, so they keep answering during a stall. To find the cause:

* The server log (tmux pane `muscatdbgui:0`) names each request still waiting
  for an answer after `MUSCAT_SLOW_REQUEST_S` (2 s) with `request still
  running after …`, and each finished one that took longer with `slow request:`.
  The access log cannot show these: it records a request only once it finishes.
* `kill -USR1 <server pid>` writes every thread's Python stack, showing what
  each busy thread is doing. The host's `kernel.yama.ptrace_scope=1` blocks
  `gdb` and `py-spy` from attaching, so this is the way to see them. With about
  90 threads the dump runs past the pane's scrollback, so set
  `MUSCAT_STACK_DUMP_PATH` in `.web-env` to send it to a file instead.
* Save the pane before restarting (`tmux capture-pane -p -t muscatdbgui:0 -S
  -200000 > ~/temp/prod_8001_<date>.log`): a restart clears it.

### Authentication boundary and deployment verification

nginx authenticates browser users and forwards both `X-Forwarded-User` and a
private `X-MuSCAT-Proxy-Secret` header to uvicorn. In `--nginx` mode, the
application fails closed unless the request arrives from loopback with both
values valid. This prevents another account on the shared host from bypassing
HTTP Basic Auth by calling `127.0.0.1:8001` directly.

`deploy/setup-nginx.sh` creates the shared secret and the nginx include that
sets its header. The raw secret must be readable only by the account running
muscat-db:

```text
/etc/muscat-db/proxy-secret              0600 jerome:root
/etc/nginx/muscat-db-proxy-secret.conf   0600 root:root
```

Do not print, copy into documentation, or commit either secret value. Verify a
deployment without exposing it:

```bash
# Required ownership and mode for the raw application secret
stat -c '%A %a %U:%G %n' /etc/muscat-db/proxy-secret

# Configuration is valid; this does not reload nginx
sudo nginx -t

# Expected: 401 (nginx requires HTTP Basic Auth)
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/

# Expected: 200 (the deliberately public liveness probe)
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8001/healthz

# Expected: 401 (direct uvicorn access fails closed)
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8001/
```

Changing the secret file's owner/mode and running `nginx -t` do not stop
nginx, uvicorn, or science-pipeline processes, so they do not interrupt running
jobs. A muscat-db restart is a separate operation. Restart only in the correct
tmux session (`muscatdbgui` for production, `muscatdb-test` for staging), after
checking for active photometry/transit jobs. `--reload` is **not** used in
production or staging: the deployment launches uvicorn without it (see issue
#26), because a reload mid-`ingest_date` rolls back a whole night's ingest and
because it lets a dev-tree branch switch restart the live server. Deploys are
driven by `deploy/pull-deploy.sh` from cron, which restarts the matching session
after a `git reset --hard` in the dedicated checkout; since `--reload` is gone,
HTML/JavaScript changes require that deploy restart before they are live.

### Production rollout of release #467, 2026-11-19

The production cron deployed `bf12bd26b51b5607a46cc0ca39053c4ecc8ec043` to ut2 and recorded a healthy web process on port 8001 at 05:25:09 UTC. The release was already merged when the rollout began. The production checkout was still on `54b8136` when the fleet stopped. [Release PR #467](https://github.com/muscat-team/muscatdb/pull/467)

The production job store had no pending, running, cancelling or finalizing rows before shutdown. The guarded `workers.py --profile prod down` stopped all 18 units on ut3 through ut7. Fleet status confirmed all were inactive. After the web health check, `up` started all 18. Systemd activation times ranged from 05:25:16 to 05:26:13 UTC, and fleet status confirmed every configured pipeline was active.

The full-fit canary used the archived Sinistro ELP light curve for TOI-6109.44 from observing night 241113. The submitter received a queued response and worker `muscat-ut6` claimed job `transit_fit:sinistro/241113/TIC384984325.44(TOI6109.44)/elp-tel06-full_frame-release_467_canary`.

With the predicted center blank, the selected data had midpoint BJD 2460628.836783. The nearest transit was cycle 117 of reference epoch 2458792.113800 and period 15.698700 days. For planet e, `meta.yaml` recorded center 2460628.861700, full width 0.080000 days, bounds [2460628.821700, 2460628.901700] and `fixed: false`. The worker log printed the same interval. In `fit.yaml`, `tc_pred` and `tc_pred_unc` reproduced the center and full width.

The production job store recorded `done`, exit code 0, elapsed time 386 s and zero retries. Timer saved the results and reported three divergences after tuning across four chains (maximum reported R-hat 1.00). The queued worker and prior checks passed. Review the sampler warning before using this canary timing for science.

### Release order (test → main)

Merging to `main` deploys nothing by itself; the cron entry for `main` takes the
commit within 5 minutes. Do the steps in this order.

1. **Back up `muscat.db` before the merge**, with SQLite's backup API (not `cp`,
   the file is live and about 2.6 GB). A backup taken after the merge already
   holds the new schema and cannot show the old one.
   ```bash
   backup_dir="${MUSCAT_DB_BACKUP_DIR:-$HOME/.local/share/muscat-db/backups}"
   mkdir -p "$backup_dir"
   python3 -c "import sqlite3; s=sqlite3.connect('file:$MUSCAT_DB_PATH?mode=ro',uri=True); d=sqlite3.connect('$backup_dir/muscat.db.pre-<release>.<date>'); s.backup(d); d.close(); s.close()"
   ```
2. **Merge the release PR (`test` → `main`) with a merge commit**, never a squash,
   once CI is green on the final `test` head. A later push to `test` dismisses the
   approval.
3. **Wait for the cron deploy** and read `$HOME/deploy/main/app/logs/pull-deploy.log`.
   A migration on the live database can push startup past the health-check limit;
   the first attempt then fails (Slack alert) and the next poll retries. The
   `main` cron line sets `PULL_DEPLOY_HEALTH_TIMEOUT_S=120` for that reason (the
   default is 30).
4. **Verify**: the log says `deployed main at <sha>`, that SHA equals
   `git ls-remote origin refs/heads/main`, `curl 127.0.0.1:8001/healthz` returns
   `{"ok":true}`, and any new tables or columns are in the live database.
5. **Run host-side data steps from `deploy/main/app`**, only after step 4, each as
   `--dry-run` first. They need the deployed code, which is why they follow the
   deploy.

When a PR reads data that an earlier PR only writes or that a command backfills,
ship them in separate releases and run the data step between them. Do not merge the
reader until the data step has run on production:

| Writer (released first) | Data step on the host | Reader (released after) |
|---|---|---|
| Product records written per run (#208, #245) | `muscat-db backfill-products` | Visibility read from `_product.json` |
| Group/grant tables (#228 step 1, #247) | `muscat-db access groups-seed` | Call sites switched from the blocklist to groups (#228 step 2); blocklist retired (#228) |

`backfill-products` first walks the `jobs` table, then the run directories on disk
(`prose/<inst>/<date>/_runs/<target>/<run>` and `timer/<inst>/<date>/<target>[/<run>]`),
because runs older than the `jobs` table have no row. A run with no record is
admin-only for everyone else, so the step is complete only when no run directory is
left without one. Check with a second `--dry-run`: it must report `would write 0
record(s)`. Transit fits found on disk take their light curves from `fit.yaml`; an
unreadable `fit.yaml` or a missing light curve leaves the fit undetermined.

The access groups are the only source of visibility, and they are allow-only:
a proposal ingested after the seed is hidden from every non-admin, and from the
published static site, until an admin runs `access unrestrict <proposal_id>`
(everyone) or `access grant <user> <proposal_id>` (one user). `restrict`,
`unrestrict`, `grant`, `revoke` and `scope` write the groups only; the first of
them on a fresh database seeds the groups. `access list` shows what `everyone`
may not see. The old blocklist tables (`restricted_proposals`,
`user_proposal_access`) are no longer read or written, except by `groups-seed`,
the one-time migration of a database from before the groups; such a database
fails closed for non-admins until it runs. The tables are dropped in a later
release. Do not rerun `groups-seed` to share new proposals: it would grant
`everyone` every new proposal at once, so it refuses on a seeded database
without `--force` (a forced reseed keeps every proposal `everyone` has lost, and
every user grant revoked since the migration).

A viewer's grants reach SQL grouped by *shape* (`src/muscat_db/grant_sql.py`):
which of proposal, instrument and target a grant sets, plus its date range.
Grants of one shape share a single `IN (...)` test, so many target grants on one
proposal cost about as much as one. Each distinct date range is its own shape.
Above 500 shapes for one viewer, their pages fail with `GrantShapeLimitError`
rather than sending SQLite a query it would reject; merge date ranges or grant
the proposal instead.

The files under `/etc/nginx/sites-available/` are root-owned copies, not links to
`deploy/`. A change to `deploy/nginx*.conf` does not reach nginx on a deploy: diff
the live file against the repo, copy it over, then `sudo nginx -t && sudo systemctl
reload nginx`.

### Cloudflare Access tunnel (#50)

External collaborators reach production through Cloudflare Access and an
outbound Cloudflare Tunnel. Nothing listens publicly on ut2:

```
browser → Cloudflare Access (email one-time PIN, allowlist)
        → tunnel (cloudflared, outbound only) → nginx 127.0.0.1:8010
        → auth_request /_auth/cf (JWT checked by the app) → uvicorn :8001
```

`:8010` (`deploy/nginx-access.conf`) has no Basic Auth: the identity is the
email in the Access JWT, which the app validates (RS256, audience, issuer,
expiry) and maps to a `users` row by `users.email`. An email with no row, and an
email that belongs to an admin, get a 403. Admins sign in over `ssh -L` and
htpasswd only; `htpasswd set-email` refuses an admin, and `promote` and
`add --admin` refuse a user who has an email. The `ssh -L` + htpasswd listener on
`:8000` is unchanged.

In the repo: `deploy/cloudflared/muscat-db-tunnel.service` (systemd unit) and
`deploy/cloudflared/tunnel-check.sh` (cron health check). The tunnel is managed
from the Zero Trust dashboard and run from its token, so `cloudflared tunnel
login` never runs on this host and no `cert.pem` tied to a personal account
exists.

**Bring-up**, in order. Steps 1–2 are in the Cloudflare dashboard; the rest on ut2.
Steps 5–8 need #310 (security headers, and `X-Forwarded-Proto https` so chat
connects through the tunnel) and #315 (the admin and unknown-email refusals step 8
checks) released and deployed, and #319 (nginx forwards itself, not the
browser, as `X-Forwarded-For`; without it every sign-in gets a 403): step 5
copies `nginx-access.conf` from the deploy checkout, so it must be the post-#319
file. Dashboard menu names below are as of 2026-10 and Cloudflare renames them;
match on the page, not the path.

1. **Access application.** On first entry Zero Trust asks for a team name (it
   becomes `<team>.cloudflareaccess.com`) and a plan; Free covers 50 users, and
   may still ask for a payment method. Add the one-time PIN login method first:
   Settings → Authentication → Login methods (or Integrations → Identity
   providers) → Add new → One-time PIN. Then Access controls → Applications →
   Add → Self-hosted, on the public hostname. Under Login methods, turn off
   *Accept all available identity providers* and tick One-time PIN only. With
   the *Cloudflare* method left on, the login page sends people to
   `dash.cloudflare.com/login` and anyone with a Cloudflare account under an
   allowed email gets in that way. Policy: Allow, Include → Emails, listing each
   person (never *Everyone* or *Emails ending in*). Copy the application's
   *Application Audience (AUD) Tag* from its overview.
2. **Tunnel.** Networks → Tunnels (or Connectors) → Create → Cloudflared. The
   install screen shows `cloudflared service install <token>`: copy only the
   token (it starts with `eyJ` and is about 180 characters; the 36-character
   UUID shown elsewhere is the tunnel ID, and cloudflared rejects it with
   `Provided Tunnel token is not valid`). Never run that command: it installs a
   root `cloudflared.service` with its own auto-update timer, which step 4
   replaces. Public hostname: the same hostname, service HTTP `127.0.0.1:8010`
   (not `localhost`: nginx listens on IPv4 loopback only). Under the hostname's
   Access settings, turn on *Protect with Access* (team name and AUD tag) so
   cloudflared also refuses a request without a valid token.
3. **Install cloudflared** from Cloudflare's apt repository (check
   Cloudflare's current install page for the repository line), so it is patched
   with the host:
   ```bash
   sudo mkdir -p --mode=0755 /usr/share/keyrings
   curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
   echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | sudo tee /etc/apt/sources.list.d/cloudflared.list
   sudo apt-get update && sudo apt-get install cloudflared
   ```
4. **User, token, unit:**
   ```bash
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin cloudflared
   sudo install -d -m 0700 /etc/cloudflared
   sudo install -m 0600 /dev/null /etc/cloudflared/muscat-db.env
   sudoedit /etc/cloudflared/muscat-db.env        # one line: TUNNEL_TOKEN=eyJ... (no quotes, no export)
   # shape only, never the token: expect key=TUNNEL_TOKEN, first_char=e, length > 150
   sudo awk -F= '{print NR": key="$1", value_length="length($2)", first_char="substr($2,1,1)}' /etc/cloudflared/muscat-db.env
   sudo install -m 0644 deploy/cloudflared/muscat-db-tunnel.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now muscat-db-tunnel
   curl -s 127.0.0.1:20241/ready                  # 200 once connected
   ```
   If the dashboard's `service install` was run anyway, the unit fails with
   `bind: address already in use` on `127.0.0.1:20241`: the root service holds
   the metrics port. Remove it and its second copy of the token, then restart
   ours:
   ```bash
   sudo systemctl disable --now cloudflared.service cloudflared-update.timer cloudflared-update.service
   sudo rm /etc/systemd/system/cloudflared.service /etc/systemd/system/cloudflared-update.{service,timer}
   sudo shred -u /etc/cloudflared/token
   sudo systemctl daemon-reload && sudo systemctl reset-failed
   sudo systemctl restart muscat-db-tunnel
   ```
   `ps -eo user,args | grep cloudflared` should then show one process, as user
   `cloudflared`. Until step 5, the public hostname answers 502: nothing listens
   on `:8010` yet.
5. **Enable the Access listener** (a copy, like the other sites, never a link
   into a checkout):
   ```bash
   cd $HOME/deploy/main/app
   sudo cp deploy/nginx-access.conf /etc/nginx/sites-available/muscat-db-access
   sudo ln -sf /etc/nginx/sites-available/muscat-db-access /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   ```
   `pull-deploy.sh` does not touch `/etc/nginx`: repeat this copy whenever a
   release changes `nginx-access.conf` (#319 did).
6. **Configure the app.** Add to production's `.web-env`,
   `$HOME/deploy/main/app/.web-env` (`pull-deploy.sh` sources it before every
   relaunch, so the values survive deploys):
   ```bash
   export MUSCAT_CF_TEAM_DOMAIN=<team>.cloudflareaccess.com
   export MUSCAT_CF_AUD=<AUD tag>
   ```
   Restart `:8001` in its pane, tracing the process to its pane first as
   *Switching an instance over* below describes.
   Until both are set `/_auth/cf` answers 503 and the listener refuses everyone.
7. **Health check cron**, with the public URL so a hostname served without the
   Access login is caught too:
   ```
   */5 * * * * TUNNEL_PUBLIC_URL=https://<hostname>/ bash $MUSCATDB_ROOT/deploy/cloudflared/tunnel-check.sh >> $MUSCATDB_ROOT/logs/tunnel-check.log 2>&1
   ```
   It alerts Slack on a change of state only (down, a different problem,
   recovered). A failed public request includes curl's exit code and error
   text in Slack and the cron log. An unexpected HTTP response includes the
   status and any redirect destination. The local readiness check runs separately.
8. **Verify, team only**, before any collaborator email goes on the allowlist:
   - an unknown email (on the policy, mapped to no user) gets the "no MuSCAT-DB
     account" page; a mapped non-admin sees what `access explain <user>` says.
     There is no admin-email case to try by hand: `set-email` never lets an
     admin hold an email, and CI covers the refusal. An admin who wants to test
     through the tunnel maps their email to a separate non-admin account (there
     is no `demote`, and admin rights are per row, so demoting would also drop
     them on `:8000`). Run the CLI from the deploy checkout with
     `unset VIRTUAL_ENV` first, or uv warns about the dev venv
   - chat connects (Socket.IO) and a running photometry log streams
   - `/var/log/nginx/muscat-db-access.log` shows each request's email and
     `Cf-Connecting-IP`
   - `systemctl stop muscat-db-tunnel` raises the Slack alert within 5 minutes,
     and `start` reports the recovery

**Adding a collaborator.** Not before #310, #312 (re-validated photometry
options, `safe_load`, per-user chat rate limit) and #315 are on `main` and
deployed, and step 8 has passed. Then one at a time:
`muscat-db htpasswd set-email <user> <email>`, the grants (`access group …` or
`access grant-target`), `access explain <user>` to confirm the user sees exactly
what was granted, and only then the email on the Access policy. Remove it from the policy first
when someone leaves. Review the policy against `users.email` every few months.

**Patching.** cloudflared runs with `--no-autoupdate`; it updates with
`sudo apt-get update && sudo apt-get install --only-upgrade cloudflared`, then
`sudo systemctl restart muscat-db-tunnel` and `curl -s 127.0.0.1:20241/ready`.
Do it monthly and on any Cloudflare security advisory for cloudflared; Cloudflare
supports a release for about a year. Record the version in this file when it
changes.

**Rotating the token** (leak, or someone with dashboard access leaves): refresh
the tunnel's token in the dashboard, replace it in
`/etc/cloudflared/muscat-db.env`, restart the unit.

**Rollback** (cuts off every external collaborator, leaves `:8000` alone):
`sudo systemctl disable --now muscat-db-tunnel`, then
`sudo rm /etc/nginx/sites-enabled/muscat-db-access && sudo systemctl reload nginx`.

**Deployed (2026-10-27).** Hostname `db.muscat-team.jp` (zone `muscat-team.jp`,
registered at スタードメイン, nameservers on Cloudflare), Zero Trust team
`green-mouse-b7d3.cloudflareaccess.com`, tunnel route to `:8010`,
cloudflared 2026.10.4 from apt.

### Chat assistant model store on ut4

The chat assistant (`src/muscat_db/chat_agent.py`) calls ollama on muscat-ut4
through `scripts/ollama_tunnel.sh`. The systemd `ollama` service there runs as
user `ollama`, listens on `127.0.0.1:11434`, and by default reads its models from
`/usr/share/ollama/.ollama/models`. That path is a root-owned symlink, created
2026-10-28, to `/mnt_ut2/raid_ut2/services/ollama/models` on ut2. The NFS mount
goes over ut4's 1 GbE `eno1`, so loading a model ran at line rate. The 10 GbE
X550T port (`enp25s0`) has no cable in it. ollama unloads a model after 5 idle
minutes, so the first chat after a quiet spell paid the full load. For
gemma4:latest that came close to `MUSCAT_OLLAMA_TIMEOUT_S` (120 s).

**Change (2026-11-08).** `scripts/ollama_models_local.sh` copies the chat model's
blobs to `/var/lib/ollama/models` on ut4's local SSD and verifies each one
against its sha256. It copies every manifest and symlinks every other blob back
to NFS, so `ollama list` is unchanged. Then it points the service at the new
directory with a drop-in:

```ini
# /etc/systemd/system/ollama.service.d/models-local.conf
[Service]
Environment=OLLAMA_MODELS=/var/lib/ollama/models
```

The NFS store and the 2026-10-28 symlink are untouched. The script restarts
ollama and compares the model list before and after. If ollama does not answer,
or the list changed, it removes the drop-in again on its own. Only gemma4:latest
(8.9 GiB) is local, which put ut4's `/` at 76% (104 GB free).

| | Before (NFS, 1 GbE) | After (local SSD) |
|---|---|---|
| Read throughput, gemma4 blob (O_DIRECT) | 116 MB/s | **537 MB/s** |
| gemma4:latest load (`load_duration`) | 97 s | **7.8 s** |
| Load when the blob is not in page cache | — | ~18 s worst case (9.6 GB ÷ 537 MB/s) |
| Generation | 85 tok/s | 97 tok/s |

The 7.8 s load was served from page cache, because the copy had just been
written. After a reboot, or once the cache evicts the blob, expect up to ~18 s.
A model still on NFS loads at the old speed: qwen3:8b (5.2 GB) took 50 s. The
tunnel and all 8 models were reachable from ut2 after the switch.

Usage, run on ut4:

```bash
sudo bash scripts/ollama_models_local.sh                                # gemma4:latest
sudo bash scripts/ollama_models_local.sh gemma4:latest qwen3.6:latest   # several models
sudo bash scripts/ollama_models_local.sh --rollback                     # NFS only again
```

Rollback keeps `/var/lib/ollama`. Delete it with `sudo rm -rf /var/lib/ollama`.
Side effects:
- `ollama pull` now writes to the local SSD.
- A model whose blob is deleted from NFS breaks its symlink here.
- When you change the chat model (`MUSCAT_OLLAMA_MODEL`), rerun the script with
  the new tag, or that model loads from NFS.

**Engines considered and rejected (2026-11-08).**
- [oLLM](https://github.com/Mega4alik/ollm) streams bf16 weights and the KV
  cache from SSD to fit large contexts into about 8 GB of VRAM. It targets
  offline batch work. It has no HTTP server and does not support gemma4. ut4's
  two 24 GB TITAN RTX cards already hold every installed model.
- [colibri](https://github.com/JustVugg/colibri) v2.1.0 does not support the
  `gemma4` architecture. On qwen3.6 (36B MoE, Q4_K_M), reading ollama's own GGUF
  in place on one TITAN RTX, it decoded at 107–117 tok/s against ollama's 82–86,
  with a shorter time to first token. It serves OpenAI `/v1` only, not
  `/api/chat`. Revisit it only if the chat moves to a Qwen MoE model.

---

## Cluster inventory

Hosts derive from `/etc/hosts` on the gateway. Two subnets: `157.82.46.x` (West) and `157.82.29.x` (East).

| Host | IP | CPU Model | Phys / Log cores | RAM | OS / Python | Load @ probe | Status |
|------|----|-----------|-----------------|----|-------------|--------------|--------|
| **muscat-ut2** | 157.82.46.83 | Xeon Gold 5120 @2.2GHz (1 socket) | 14 / 28 | 44 GiB (+119 GiB swap) | Ubuntu 26.04 / 3.12.8 | low | **up** — NIS gateway, web GUI (tmux `muscatdbgui`), NFS server, NTP |
| **muscat-ut3** | 157.82.46.17 | 2× EPYC 7542 32C | 64 / 128 | 125 GiB | Ubuntu 22.04.5 / 3.10.12 | 2.4 (idle-ish) | **up** — `/raid_ut3` exported |
| **muscat-ut4** | 157.82.46.41 | Core i9-10940X @3.3GHz (1 socket) | 14 / 28 | 125 GiB (+127 GiB swap) | Ubuntu 22.04.5 / 3.10.12 | 0.12 | **up** — `/ut2` NFS, science envs, repo, DB, and NTP verified |
| **muscat-ut5** | 157.82.29.73 | 2× Xeon Gold 6338 32C @2.0GHz | 64 / 128 | 251 GiB | Ubuntu 22.04.5 / 3.10.12 | **~215 (saturated)** | **up but heavily loaded** — `/raid_ut5` exported |
| **muscat-ut6** | 157.82.29.74 | 2× Xeon Gold 6338 32C @2.0GHz | 64 / 128 | 251 GiB | Ubuntu 22.04.5 / 3.10.12 | 0.15 (idle) | **up, most available** |
| **muscat-ut7** | 157.82.46.82 | EPYC 9555 64C (1 socket, no SMT) | 64 / 64 | 246 GiB | Ubuntu 26.04 / 3.14.4 | **~225 (saturated)** | **up but heavily loaded** |

**Note on core counts:**
- ut2 (gateway) = 28 logical threads.
- ut3 is a bonus 128-logical host.
- ut4 = 14 physical / 28 logical threads with 125 GiB RAM; suitable for trial, light, or overflow work after a stability check.
- ut5 & ut6 (the "120-core" workhorses) = 128 logical threads each.
- ut7 = 64 physical cores (no hyper-threading).

---

## Software state

- Python is available everywhere; versions vary by OS (see table above).
- The original cluster probe found **no PostgreSQL server or `psycopg`** on any host. PostgreSQL 18 is now installed on ut2 (see [PostgreSQL control plane on ut2](#postgresql-control-plane-on-ut2)); `psycopg` is still absent on ut3–ut7. These are the `[cluster]` prerequisite for the multi-host control plane (§12). **Redis and Celery are not used** by the §12 design.

### Present on ut2 only
- **`uv` package manager** — used by the web app (`uv run`).
- On workers, either install `uv` per host or run worker entrypoints via the shared conda environments.

### Required before multi-host rollout
- ~~Install PostgreSQL on ut2~~ — done, see below. Still open: `psycopg` in the selected worker environment(s) (`muscatdb[cluster]`).
- Verify clock sync (NTP) across all participating hosts (lease/heartbeat expiry depends on it).

---

## PostgreSQL control plane on ut2

Installed 2026-10-10 from the Ubuntu 26.04 archive (the only candidate is PostgreSQL **18**; there is no `postgresql-16`). Local-only: it listens on `127.0.0.1:5432` and nothing reaches it from the LAN yet.

### Install

```bash
sudo apt update && sudo apt install -y postgresql postgresql-contrib
pg_lsclusters                      # expect: 18  main  5432  online
pg_isready
```

The package creates and enables the `main` cluster (data dir `/var/lib/postgresql/18/main`, on the local `/` disk, not NFS). `systemctl status postgresql` shows `active (exited)`: that is the wrapper unit, the real service is `postgresql@18-main`.

Never put the data directory on NFS (locking and fsync semantics; the same reason SQLite is being replaced).

### Role and databases

```bash
sudo -u postgres createuser --pwprompt muscatdb
sudo -u postgres createdb -O muscatdb muscatdb_prod   # production control plane (:8000/:8001)
sudo -u postgres createdb -O muscatdb muscatdb_dev    # dev server (:8888) and the dev fleet profile
sudo -u postgres createdb -O muscatdb muscatdb_test   # pytest only, safe to truncate, see warning below
```

Names say the **environment**, not the role, so a database name tells you what it is and what may touch it:

| Database | Used by | Safe to truncate |
|---|---|---|
| `muscatdb_prod` | production web app and the fleet under `--profile prod` | no |
| `muscatdb_dev` | dev server `:8888` and the fleet under `--profile dev` (the default) | yes, but it is the dev job history |
| `muscatdb_test` | `tests/test_job_store_postgres.py` and CI only | yes, the suite truncates it |

The first two names replace `muscatdb_control` and `muscatdb_test`, which were the production and dev databases respectively. On a cluster still carrying the old names, stop every web app and worker first (a rename needs no open connections), then:

```bash
sudo -u postgres psql -c 'ALTER DATABASE muscatdb_control RENAME TO muscatdb_prod'
sudo -u postgres psql -c 'ALTER DATABASE muscatdb_test    RENAME TO muscatdb_dev'   # keeps the dev job history
sudo -u postgres createdb -O muscatdb muscatdb_test                                 # fresh, for pytest
# pg_hba.conf names databases: add a muscatdb_dev line for each worker host (below), reload
```

Keep the DSN out of the repo and out of shell history, in a file only the deploy user can read:

```zsh
mkdir -p ~/.config/muscatdb && umask 077
read -rs "PW?password: " && echo
printf 'export MUSCAT_POSTGRES_DSN=postgresql://muscatdb:%s@localhost:5432/muscatdb_dev\n' "$PW" \
  > ~/.config/muscatdb/pg.env; unset PW
```

(In zsh `read -p` means coprocess; use the `"VAR?prompt"` form. URL-encode `@ : /` in the password.)

### Environment variables

| Variable | Value | Notes |
|---|---|---|
| `MUSCAT_CONTROL_PLANE` | `postgres` (default `sqlite`) | Resolved once on the first `get_job_store()` call, then cached: restart to change it. |
| `MUSCAT_POSTGRES_DSN` | `postgresql://muscatdb:<pw>@localhost:5432/muscatdb_dev` (`muscatdb_prod` for production) | Required when the above is `postgres`. |
| `MUSCAT_WORKER_MAX_SLOTS` | `1` on workers; `0` on a web instance that should only queue | Concurrent full jobs per pipeline per host. `0` makes `claim_slot` unsatisfiable, so full runs of every pipeline stay `pending` for a worker. Set from `deploy/workers.toml` (`max_slots`, `[web] queue_only`). |
| `MUSCAT_JOB_MAX_THREADS` | `8` on workers | Thread cap handed to each job. |
| `MUSCAT_JOB_NOTIFY` | `1` | Wake an idle worker through Postgres `LISTEN`/`NOTIFY` instead of waiting out the poll interval. |

`psycopg` comes from the `cluster` extra (`psycopg[binary,pool]`). To use it without touching a server's `.venv`: `uv run --with 'psycopg[binary,pool]>=3.2' ...`.

### Switching an instance over

1. Confirm nothing is queued or running in the SQLite jobs table (`state` of `pending`/`running`). Job history is **not** migrated; the Postgres tables start empty.
2. Identify the pane that hosts the process before sending it anything. Trace the process to its tmux pane (`ps -o ppid=` up to the shell, then `tmux list-panes -a -F '#{session_name} #{pane_pid}'`). Do not assume from the session name: on 2026-10-10 `muscatdbgui` hosted production `:8001`, not the dev server, and an interrupt sent there took production down.
3. Restart in that pane with the variables set, e.g. for the dev server:

   ```bash
   source ~/.config/muscatdb/pg.env && export MUSCAT_CONTROL_PLANE=postgres \
     && uv run muscat-db restart --port=8888 --reload
   ```
4. `uv run` and `--reload` only restart on Python changes; templates and JavaScript need a manual restart (see CLAUDE.md).

### Dev server (`:8888`): who runs its full runs

The worker fleet serves one profile at a time (`deploy/workers.py status` prints `installed profile prod but selected dev` when they differ). While the fleet is installed for `prod`, its workers read `muscatdb_prod`, so a job queued on the dev server (`muscatdb_dev`) has no worker to claim it.

A dev server that was started with `MUSCAT_WORKER_MAX_SLOTS=0` (queue-only) therefore leaves every full run `pending`. Seen on 2026-10-16: a full photometry run queued on 2026-10-15 sat `pending` for a day, and a TTV run from the ephemeris page would have done the same.

Do not switch the fleet to `dev` to fix this: `:8001` is queue-only and depends on the same workers. Let the dev server run its own full jobs instead. In the pane that hosts it (trace the process as in the previous section), with nothing queued or running:

```bash
source ~/.config/muscatdb/pg.env && export MUSCAT_CONTROL_PLANE=postgres \
  MUSCAT_WORKER_MAX_SLOTS=2 MUSCAT_MAX_FULL_JOBS=2 \
  && uv run muscat-db restart --port=8888 --reload
```

`MUSCAT_WORKER_MAX_SLOTS=2` lets this process run two full jobs per pipeline itself; `MUSCAT_MAX_FULL_JOBS=2` matches `max_full_jobs` under `[profiles.dev]` in `deploy/workers.toml` (a server launched before that line existed still carries the default 6). Restarting makes the process claim any row still `pending`, so cancel stale queued jobs first or they start at once.

### Warning: the Postgres test suite truncates its tables

`tests/test_job_store_postgres.py` runs `TRUNCATE jobs, job_concurrency_slots` in its fixture. Point it at a database nothing else uses:

```bash
source ~/.config/muscatdb/pg.env
export MUSCAT_POSTGRES_DSN="${MUSCAT_POSTGRES_DSN%/*}/muscatdb_test"
uv run --with 'psycopg[binary,pool]>=3.2' pytest tests/test_job_store_postgres.py -q
```

Do not run it against the database a live instance is using.

### Control-plane backup

`deploy/nightly.sh run` ends with `muscat-db backup-control-plane` when the checkout has a `.web-env` (production's does; it supplies `MUSCAT_POSTGRES_DSN` for `muscatdb_prod`). It runs after `build-db`, so a Postgres outage alerts on Slack without holding up the catalog rebuild. The dump is `pg_dump --format=custom`, read back with `pg_restore --list` before it replaces anything, and written as `<dbname>.nightly-<stamp>.dump` beside the `muscat.db` snapshots, under the same `MUSCAT_DB_BACKUP_DIR` and `MUSCAT_DB_BACKUP_KEEP` (default 2). The password reaches `pg_dump` through `PGPASSWORD`, never its command line. Log: `logs/pg-backup.log`.

Before deploying the directory change, set `MUSCAT_DB_BACKUP_DIR` to the
absolute durable path in the environment that starts `deploy/nightly.sh run`.
SQLite runs before the PostgreSQL step sources `.web-env`. Check that a
checkout-specific override in that file agrees with the nightly setting.
Copy the existing nightly snapshots (including integrity markers and forensic
copies), dumps, and `dedupe-*.log` files from their current directories.
Keep the originals until a production nightly run writes both a SQLite
snapshot that passes `PRAGMA integrity_check` and a PostgreSQL dump readable
with `pg_restore --list` in the new directory.

Restore, with every worker and the `:8001` web app stopped (they hold connections and would write mid-restore):

```bash
.venv/bin/python deploy/workers.py --profile prod down
source ~/.config/muscatdb/pg.env
backup_dir="${MUSCAT_DB_BACKUP_DIR:-$HOME/.local/share/muscat-db/backups}"
pg_restore --clean --if-exists --dbname "${MUSCAT_POSTGRES_DSN%/*}/muscatdb_prod" "$backup_dir/muscatdb_prod.nightly-<stamp>.dump"
```

Jobs that ran after the dump was taken are missing from the restored `jobs` table; their run directories on NFS are untouched.

### Verification record (2026-10-10, ut2)

- Server: PostgreSQL 18.6, role `muscatdb`, schema initialised by `PostgresJobStore` (`jobs`, `job_concurrency_slots`).
- `tests/test_job_store_postgres.py`: 51 passed against `muscatdb_control` (while empty) and `muscatdb_test`.
- Live dev server (`:8888`, `MUSCAT_CONTROL_PLANE=postgres`): a `transit_fit` run (sinistro / 230618 / `tfn-tel14-full_frame-default`) went `running` → `done`, `returncode` 0, 168 s, `attempts` 0, heartbeat refreshed throughout, and `job_concurrency_slots` returned to 0 rows.

### Done

> The entries below were recorded before the databases were renamed, under `muscatdb_test` (now `muscatdb_dev`) and `muscatdb_control` (now `muscatdb_prod`). Until the rename above is run on ut2 the live cluster still has the old names.

- [x] PostgreSQL 18 installed on ut2 from the Ubuntu 26.04 archive; cluster `main` online and enabled at boot.
- [x] Initially bound to `127.0.0.1:5432` only; since the multi-host test it also listens on `157.82.46.83`, with `pg_hba.conf` and `ufw` entries per worker host (below).
- [x] Role `muscatdb` and databases `muscatdb_control` and `muscatdb_test` created.
- [x] DSN kept in `~/.config/muscatdb/pg.env` (mode 600), outside the repo.
- [x] `PostgresJobStore` connects and initialises its schema (`jobs`, `job_concurrency_slots`).
- [x] `tests/test_job_store_postgres.py`: 51 passed against the live server.
- [x] Dev server (`:8888`) switched to `MUSCAT_CONTROL_PLANE=postgres` against `muscatdb_test`, with no queued or running jobs at switch time.
- [x] Live `transit_fit` run on Postgres: `running` → `done`, rc 0, heartbeat refreshed, `attempts` 0, concurrency slot released.
- [x] Postgres opened to **ut3 only** (`157.82.46.17/32`, database `muscatdb_test`, role `muscatdb`); `muscatdb_control` is refused from ut3 (`no pg_hba.conf entry`).
- [x] The 51 job-store tests pass **from ut3 over the network** against ut2's Postgres.
- [x] A standalone `muscat-db worker --pipeline transit_fit` on ut3 claimed and ran two real full fits end to end (`owner=worker`, `instance_id=muscat-ut3:…`, rc 0, `attempts` 0), with slot accounting per host and release at the end.
- [x] `ttv_fit` and `photometry` (full run, sinistro / 230618) each ran to `done`, rc 0, on a ut3 worker claimed from the queue; all three pipelines have run on Postgres.
- [x] Postgres opened to **ut5** (`157.82.29.73/32`, `muscatdb_test` only; `muscatdb_control` refused) and `psycopg` confirmed there; three workers (`transit_fit`, `ttv_fit`, `photometry`) are connected from ut5 (3 `LISTEN` connections).
- [x] Worker fleet declared in `deploy/workers.toml` and run as systemd user units: unit smoke-tested on ut5 (connected, host guard skips it on ut3, `down` stops and disables it).
- [x] Orphan reclaim (#174) verified once on ut3 (see below).

### Multi-host smoke test (ut2 web → ut3 worker), 2026-10-10

Network exposure for ut3 only (run in a real terminal on ut2; `sudo` has no tty through the agent):

```bash
sudo -u postgres psql -c "ALTER SYSTEM SET listen_addresses = 'localhost,157.82.46.83';"
sudo cp -p /etc/postgresql/18/main/pg_hba.conf /etc/postgresql/18/main/pg_hba.conf.bak-20261010
echo "host  muscatdb_test  muscatdb  157.82.46.17/32  scram-sha-256" | sudo tee -a /etc/postgresql/18/main/pg_hba.conf
sudo ufw allow from 157.82.46.17 to any port 5432 proto tcp comment 'postgres: ut3 worker test'
sudo systemctl restart postgresql@18-main
pg_isready -h 157.82.46.83
```

`ufw` is active on ut2: without the allow rule the connection times out silently. `pg_hba.conf` is readable only by `postgres`.

Workers on ut3 and ut5 are declared in `deploy/workers.toml` and run as systemd user units by `deploy/workers.py`. The password stays in `pg.env`, read at start by `deploy/worker-run.sh`; only the host and database are swapped to ut2's:

```toml
[defaults]
pg_host   = "157.82.46.83"      # ut2
database  = "muscatdb_dev"      # muscatdb_prod via [profiles.prod]
max_slots = 1                   # MUSCAT_WORKER_MAX_SLOTS, per pipeline per host
[web]
queue_only = true               # web app queues full runs for the workers
[hosts.ut3]
ssh = "muscat-ut3"
pipelines = ["transit_fit", "ttv_fit", "photometry"]
[hosts.ut5]
ssh = "muscat-ut5"
pipelines = ["transit_fit", "ttv_fit", "photometry"]
```

```bash
.venv/bin/python deploy/workers.py --dry-run up   # read-only probes; changes nothing
.venv/bin/python deploy/workers.py up ut5         # one host; workers start one at a time
.venv/bin/python deploy/workers.py status
.venv/bin/python deploy/workers.py down ut5       # refuses while jobs run there or under another profile; --force to override
eval "$(.venv/bin/python deploy/workers.py web-env)"   # in the shell that starts the web app
```

Dev and production share this one fleet and one set of unit names; they rarely run together, so `[profiles.dev]` and `[profiles.prod]` in `workers.toml` switch the keys that must change as a pair. `prod` sets `database = "muscatdb_prod"` **and** `repo = /ut2/jerome/deploy/main/app`, because the workers run the code in `repo`: a production database with the dev checkout would run dev code on production jobs. `--profile NAME` (or `MUSCAT_WORKERS_PROFILE`) selects one; `[defaults] profile` is used otherwise, and every command prints the active profile, database and repo. To switch:

```bash
.venv/bin/python deploy/workers.py --profile dev  down    # refuses while jobs run on a host; up skips busy workers likewise
.venv/bin/python deploy/workers.py --profile prod up      # env text changed, so the units restart
eval "$(.venv/bin/python deploy/workers.py --profile prod web-env)"   # in the shell that starts :8001
```

Before the first `prod` switch: allow `muscatdb_prod` for each worker host in `pg_hba.conf` (the old `muscatdb_control` is refused today), and decide `max_full_jobs` (the prod profile sets hosts + 1, currently `6`; the dev profile sets `2`). While `prod` is active, the dev server on `:8888` has no worker claiming from `muscatdb_dev`, so run it with `queue_only = false` or switch back.

`pull-deploy.sh` runs `uv sync --dev --extra cluster`, so `psycopg` survives each deploy (the prod workers run the deploy checkout's interpreter). It also sources `$DEPLOY_PATH/.web-env` (override: `PULL_DEPLOY_WEB_ENV_FILE`) before `muscat-db serve --nginx` when that file exists, so a respawned `:8001` keeps its queue-only and control-plane variables. The file is not committed and absent by default, which changes nothing; to put `:8001` on the Postgres control plane, create it from `workers.py --profile prod web-env` plus the `MUSCAT_CONTROL_PLANE=postgres` and DSN exports. That switch does not migrate job history, so decide it deliberately.

Run it from ut2 (it needs Python >= 3.11; the workers' system python is 3.10). Once per host, `loginctl enable-linger $USER` so the units survive the last logout; `up` warns when it is off.

Adding another host takes two steps on ut2 that need `sudo` in a real terminal, then one command:

```bash
sudo cp -p /etc/postgresql/18/main/pg_hba.conf /etc/postgresql/18/main/pg_hba.conf.bak-$(date +%Y%m%d)
echo "host  muscatdb_dev  muscatdb  <host-ip>/32  scram-sha-256" | sudo tee -a /etc/postgresql/18/main/pg_hba.conf
sudo ufw allow from <host-ip> to any port 5432 proto tcp comment 'postgres: <host> worker'
sudo systemctl reload postgresql@18-main     # reload is enough for pg_hba.conf
# then add [hosts.<name>] to deploy/workers.toml and run: workers.py up <name>
```

ut5 (`157.82.29.73`, a different subnet from ut3) was added this way on 2026-10-10: the `muscatdb` role authenticates to `muscatdb_test` over scram-sha-256 and `muscatdb_control` is refused. Port 5432 was already reachable from ut5 at the TCP level before the new rule, so something broader than the per-host rule is allowing it through `ufw`; check `sudo ufw status numbered`.

Making a job run on a worker: the web process launches a full run itself whenever a slot is free and the worker only claims `pending` rows, so the ut2 web process wins the race for the slot (it drains the queue in the same step that releases it). Set `MUSCAT_WORKER_MAX_SLOTS=0` on the web instance: its `claim_slot` can never satisfy the host cap, full runs go `pending`, and the ut3 worker claims them. Test runs are not slot-gated and still run on ut2.

Observed: with the cap at 0 on the dev server, two full runs submitted from the UI both ran on ut3 (`owner=worker`), the second queued behind the first on the single slot, and `job_concurrency_slots` was empty at the end.

`MUSCAT_WORKER_MAX_SLOTS=0` applies to every pipeline: with it, a full photometry or TTV run also stays `pending` until a worker for that pipeline exists. A `ttv_fit` and a `photometry` run submitted from the UI sat `pending` with no owner until a worker for each pipeline was started; both then ran on ut3 and finished `done`, rc 0 (so all three pipelines have now run on Postgres).

Known limitations seen: the worker process logs only its startup line (the fit's own log is under the run directory on NFS); cancelling a ut3 job from the web UI does not work (process-local registry, documented in `worker.py`).

Two bugs found while doing this, both backend-independent and fixed in muscat-team/muscatdb#218 (not merged; the dev server still runs the old code):

- A queued full run was overwritten by the finished test run it replaces: both share one job key, and the next `sync_jobs` pass wrote the stale in-memory job's `done` over the `pending` row, so no full run ever started and the page showed the previous test output.
- `/jobs` re-run of a run without an explicit name forked a new `run_id` (and a second row): it copied the `run_name`→`run_id` display fallback back into the options, so the site/telescope/mode prefix was applied twice.

### Orphan reclaim (#174) on ut3, 2026-10-10

- [x] A running full fit on ut3 was orphaned (`kill -9` of the worker, then of the fit's process group, identified by pid so no other ut3 job was touched). The row stayed `running` with a stale heartbeat. After a new worker started, it logged `orphaned with no evidence of completion; retrying (attempt 1)`, the row went to `attempts=1` under the new `instance_id`, a fresh `timer-fit` was launched, and the run finished `done` (rc 0) with one row and no slots held.

Findings:

- [x] Only a worker pass reclaims a worker-owned row. The web process never reconciles `owner=worker` rows (role separation), so while no worker is running the job sits `running` with a stale heartbeat (it was 200 s past `MUSCAT_JOB_HEARTBEAT_STALE_S=30` with no reclaim) and the UI keeps showing it as running. Keep a worker supervised (systemd `Restart=`), otherwise orphans wait for a manual restart.
- [x] A worker started as a tmux window's own command takes the pane with it when it dies, and a respawned pane has no `uv` on `PATH` (`exec: uv: not found`, status 127). Run workers as the systemd user units from `deploy/workers.py` (`Restart=on-failure`, no `uv` needed: the unit execs the venv's `muscat-db`) instead of tmux windows.

### Concurrent worker start deadlocks in the schema check, 2026-10-10

Starting the three ut5 workers at the same moment made two of them fail their first connection with `DeadlockDetected` in `_ensure_pg_jobs_schema` (`ALTER TABLE jobs ADD COLUMN IF NOT EXISTS …` from several processes). They survived: the store is created lazily and the next pass succeeded, and all three held a `LISTEN` connection afterwards. What was skipped was the one-time "resolve stale `cancelling` rows" at startup (logged as `could not resolve stale 'cancelling' job rows`), and the photometry worker also logged one failed reconciliation pass.

- [x] Worked around: `workers.py up` starts one host's workers one at a time (`stagger_s`).
- [x] Fixed (#51 step B): `_ensure_pg_jobs_schema` takes a transaction-scoped advisory lock first, so concurrent sessions queue instead of deadlocking. Cause: `CREATE INDEX IF NOT EXISTS` takes a SHARE lock on `jobs` and the `ALTER TABLE` after it needs ACCESS EXCLUSIVE, so two sessions each held the lock the other was upgrading past. `tests/test_job_store_postgres.py::TestSchemaEnsureConcurrency` reproduces it (six sessions, a missing column each round) and fails with `DeadlockDetected` without the lock. `stagger_s` is no longer needed for this, but is harmless.

### Not covered yet

- [ ] Orphan reclaim (#174), retry limit: kill the same job repeatedly and confirm it errors after `MUSCAT_JOB_MAX_RECONCILE_ATTEMPTS` (a single kill and requeue was verified, see above).
- [ ] `MUSCAT_JOB_NOTIFY=1` wake-up latency over real Postgres `LISTEN`/`NOTIFY` (the flag was on for the ut3 worker, but latency was not measured).
- [ ] #209 access gating against a Postgres-backed job list.
- [ ] A job actually claimed and run **on ut5** (its three workers are connected and idle; every job so far ran on ut3 or ut2).
- [ ] Network exposure beyond ut3 and ut5: `pg_hba.conf` and `ufw` entries for ut4, ut6 and ut7, and a least-privilege worker role (the current `muscatdb` role owns both databases).
- [ ] `psycopg` in the worker environments of ut4, ut6 and ut7 (ut3 and ut5 use the shared repo venv).
- [ ] Move the running tmux workers on ut3 and ut5 to the systemd units (`workers.py down`, then `up`), and `loginctl enable-linger` on both (currently `Linger=no`, so units would stop at the last logout). The unit was smoke-tested on ut5 with one extra `ttv_fit` worker; the existing workers were not migrated.
- [ ] Merge muscat-team/muscatdb#218 and restart the dev server: until then a full run queued after a test run on the same key can be overwritten, and `/jobs` re-run of an unnamed run forks a row.
- [ ] Reboot test of the units (needs linger).
- [x] Fix the concurrent schema-check deadlock (see the section above).
- [ ] Real host routing: today it is the `MUSCAT_WORKER_MAX_SLOTS=0` workaround, not a queue that targets a host.
- [ ] Cancelling a job that runs on another host.
- [x] Backups: the control plane is dumped nightly (#51 step C, see *Control-plane backup* below).
- [ ] Decide whether SQLite job history should be migrated or left behind.
- [ ] Switch production (`:8001`) and the test deploy (`:8003`) only after the above and a release.

---

## Database integrity failure

The nightly `build-db` copies `muscat.db` with the SQLite backup API, runs
`PRAGMA integrity_check` on the copy, and refuses to rebuild over a file that
fails (#182). A refusal exits non-zero, so `nightly.sh` posts a Slack alert with
the step name and the end of `logs/build-db.log`.

### Read the reason first

`logs/build-db.log` names the first problems and the kept copy:

- **Only `Page N: never used` lines** are unreferenced pages. Usually they are
  leaked accounting, but a subtree that lost its parent pointer is reported the
  same way and its rows are gone. The rebuild regenerates `frames`, `summaries`
  and `targets` only; the app-owned tables (users, access, groups, jobs, LCO
  requests) remain in the live database. Online builds retain accepted leaked
  pages and log `schedule VACUUM during maintenance`: a live `VACUUM` would
  hold the writer lock for the entire database. The build carries on, Slack
  gets an alert, the snapshot is marked (`<snapshot>.leaked-pages`), and the newest
  clean snapshot is kept however many leaked ones follow it. A leaked copy with
  fewer rows in any app-owned table than that clean snapshot is refused as
  damage. After an alert, compare the app tables against the clean snapshot
  and restore from it if rows are missing. If all application rows are accounted
  for, schedule a maintenance window, pause application writers and the nightly
  job, take another verified backup, and run `VACUUM` before resuming writers.
  Verify `PRAGMA integrity_check` returns `ok` afterward. Do not remove the last
  clean snapshot merely because a rebuild completed.
- **Anything else** is damage. The copy is kept as
  `muscat.db.nightly-<stamp>.sqlite.INTEGRITY-FAILED` in `$MUSCAT_DB_BACKUP_DIR`
  (default `~/.local/share/muscat-db/backups`). Nothing was changed, but no rebuild will run until the file
  is sound.

### A slow run is not a hung run

The copy and the check each read the whole file, and the log records both times
(`copy N s, check N s`) and warns when they total more than 30 minutes. On
2026-10-20 they took 3 h 11 min, because the controller's weekly consistency
check and patrol read (scheduled for 12:00; `storcli64 /c0 show cc`, `show pr`)
were running on the same array. The `.part` file stays at 0 bytes until the copy
commits. Do not kill the job: the verdict arrives at the end.

### Restore from a verified snapshot

1. Find the newest `muscat.db.nightly-*.sqlite` that passes, checking it
   read-only (about 90 minutes on a busy disk):
   `python3 -c "import sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?immutable=1',uri=True); print(c.execute('PRAGMA integrity_check').fetchall())" <snapshot>`
2. List what the damaged file holds that the snapshot lacks. `frames`, `summaries`
   and `targets` are rebuilt by `build-db`; compare the app-owned tables (jobs,
   chat, LCO requests, users, notes) row by row, read-only, and save the
   difference. A table the damaged file cannot read is lost.
3. Stop `nightly.sh` and the servers (they run in tmux panes; save each server's
   command, working directory and environment from `/proc/<pid>/` first so it
   can be restarted as it was). Confirm nothing holds `muscat.db` open.
4. Move `muscat.db`, `-wal` and `-shm` to `muscat.db.CORRUPTED-<date>*`. Never
   delete them.
5. Copy the verified snapshot to `muscat.db`, `chmod 644`, and `cmp` it against the
   snapshot (only SQLite header bytes 19, 20, 28 and 96 may differ once a
   connection has switched it to WAL).
6. Start the servers, insert the saved rows (`INSERT OR IGNORE`), run `muscat-db
   build-db`, then `muscat-db backfill-products --dry-run`, which must report 0
   records if the product records are intact.

### Cause

Unknown. Corruption was found on 2026-09-11, 2026-10-11 (leaked pages, repaired
with `VACUUM INTO`) and 2026-10-19 (`lco_monitor_leases` unreadable, restored
from the 2026-10-19 00:30 snapshot). The RAID 6 array was `Optimal` on
2026-10-20, its CacheVault healthy, with no drive, media or power events logged
since boot, so a hardware fault is not indicated. Look for what interrupts a
write: a killed process, a long-running writer during a backup, or several
servers on one file.

The likeliest cause is NFS (#298). Workers on ut3–ut7 opened the catalog over
the `/mnt_ut2` mount, which SQLite does not support: its POSIX byte-range locks
and WAL shared memory only work between processes on one host. On 2026-10-23
page 31 (`idx_lco_observation_due`) was zeroed overnight. That afternoon, and
again overnight into 2026-10-24, ut6's NFS client lost its state while holding a
SQLite lock on `muscat.db`. Each time nfsd kept the lock on ut6's behalf, and
every writer on ut2 failed with `database is locked`, for 2 h 15 m the first time
and 8 h 16 m the second. Both ended when ut2 expired ut6's client state:

```
sudo sh -c 'for c in /proc/fs/nfsd/clients/*; do grep -q "<client IP>" $c/info && echo expire > $c/ctl; done'
```

Since #298 a worker on the Postgres control plane cannot open the catalog
(`database.forbid_catalog`, set by `worker.run`). The web process on ut2
refreshes target status for jobs workers finish, and a queued row carries the
frame inputs and running cap the drain needs. A worker job that finishes while
the web process is down, or within one reconciliation pass of being queued,
keeps its old Targets-page status until the nightly `build-db`. A row queued
before #298 deployed launches without a product record; run `muscat-db
backfill-products` to write it.

## Shared filesystem

The **linchpin assumption** for multi-host workers: `/ut2` and everything under it resolves identically on every host (the §12 shared-mount invariant).

### How it works
- On **ut2**: `/ut2` is a symlink to `/raid_ut2/home`. The `/raid_ut2` volume is a local ext4 filesystem on ut2.
- ut2 exports `/raid_ut2` via NFSv4 to all `muscat-ut*` hosts with `rw,sync,no_subtree_check,no_root_squash`.
- Worker hosts reach it via autofs (`/etc/auto.ut2`) which mounts `muscat-ut2:/raid_ut2` at `/mnt_ut2/raid_ut2`.
- The symlink `/ut2 → /raid_ut2/home` resolves to the same physical files on every host.

### Verified accessible on workers
- Conda environments: `$HOME/miniconda3/envs/prose`, `$HOME/miniconda3/envs/timer`, `$HOME/miniconda3/envs/harmonic`
  (`deploy/conda/{prose,timer,harmonic}.yml` record each env as exported from ut2, a
  snapshot of what resolved that day rather than a recreation recipe; the pinned
  production installs are recorded under `deploy/conda/production/`)
- External tools: `$HOME/github/research/project/ext_tools/{prose2,timer,harmonic}`
  (see [Engine checkouts](#engine-checkouts) for the remote each must track)
- Repo: `$HOME/github/research/project/muscat-db/`
- Database: `$HOME/github/research/project/muscat-db/muscat.db` (size varies with each nightly `build-db`; ~1.6 GiB as of 2026-09-01 — the previously-recorded 3,066,445,824 bytes is stale, consistent with `build_db` writing a fresh compact file rather than data loss)

### Shared-input paths must be pinned, not left `$HOME`-relative

`MUSCAT_OBSLOG_DIR` (and `MUSCAT_DATA_DIR`) are a different category from the
four paths above: they name data populated by *whatever writes the obslog CSVs
/ raw FITS*, not by the muscat-db deployment account. On ut2 that's a separate,
long-standing `muscat` account running its own `auto_mkobslog.pl`, unrelated to
muscat-db. `instruments.py`'s in-code default for `MUSCAT_OBSLOG_DIR` still
falls back to `Path.home()/muscat/obslog` when unset, so any command run as an
account other than `muscat` (i.e. every manual/GUI invocation here, since the
deployment runs as jerome) silently resolved a different, near-empty tree with
no error — see #71. The daily cron already worked around this by exporting
`MUSCAT_OBSLOG_DIR=/ut2/muscat/obslog` itself (see the [Cron
section](../README.md#cron-daily) of the README), but that override never
covered manual CLI runs or the `muscatdbgui` session, which only read `.env`.
The cron now runs from the **production checkout** (`$HOME/deploy/main/app`),
not the dev tree, so it has no dependency on a dev branch switch (see issue
#26): it runs `deploy/nightly.sh run` (catalogs, prod `scan-yesterday`,
`build-db`, control-plane backup), then reseeds `muscat_test.db` from prod via
SQLite's backup API and runs an isolated staging `scan-yesterday` against
staging's own `MUSCAT_OBSLOG_DIR`. A failed catalog download does not stop that
chain: `nightly.sh run` posts it as a warning and still exits 0. The README's
[Cron section](../README.md#cron-daily) gives the generic, host-agnostic form
for anyone else deploying this repo; the literal nightly and weekly entries
installed on this host, staging refresh included, are (`crontab -l`,
2026-11-25):

```
MUSCAT_OBSLOG_DIR=/ut2/muscat/obslog
MUSCATDB_ROOT=/ut2/jerome/deploy/main/app
MUSCAT_TEST_ROOT=/ut2/jerome/deploy/test/app
MUSCAT_TEST_DB=/ut2/jerome/deploy/test/muscat_test.db
MUSCAT_TEST_OBSLOG_DIR=/ut2/jerome/deploy/test/obslog
30 17 * * * cd $MUSCATDB_ROOT && { /ut2/jerome/.local/bin/uv run muscat-db lco-sync KEY2026B-001 --user jerome --no-ingest >> logs/lco-sync.log 2>&1; UV_BIN=/ut2/jerome/.local/bin/uv bash deploy/nightly.sh run && /usr/bin/python3 -c "import sqlite3; s=sqlite3.connect('file:/ut2/jerome/github/research/project/muscat-db/muscat.db?mode=ro',uri=True); d=sqlite3.connect('$MUSCAT_TEST_DB'); s.backup(d); d.close(); s.close()" >> $MUSCAT_TEST_ROOT/logs/staging-refresh.log 2>&1 && cd $MUSCAT_TEST_ROOT && MUSCAT_OBSLOG_DIR=$MUSCAT_TEST_OBSLOG_DIR /ut2/jerome/.local/bin/uv run muscat-db scan-yesterday >> $MUSCAT_TEST_ROOT/logs/scan.log 2>&1; }
30 21 * * * cd $MUSCATDB_ROOT && UV_BIN=/ut2/jerome/.local/bin/uv MAX_BUILD_AGE_HOURS=24 bash deploy/nightly.sh check
0 3 * * 0 cd $MUSCATDB_ROOT && nice -n 19 ionice -c3 /ut2/jerome/.local/bin/uv run muscat-db sweep --build-db >> $MUSCATDB_ROOT/logs/sweep.log 2>&1
0 6 * * 0 cd $MUSCATDB_ROOT && nice -n 19 ionice -c3 /ut2/jerome/.local/bin/uv run muscat-db audit >> $MUSCATDB_ROOT/logs/audit.log 2>&1
```

The two weekly entries (Sunday 03:00 `sweep --build-db`, 06:00 `audit`) are the
README's [Cron (weekly)](../README.md#cron-weekly-backfill-sweep-and-ingestion-audit) jobs from #196/#200. They
were documented there in October but only installed on this host on
2026-11-24, after #500 found MuSCAT2 and Sinistro nights left partially
ingested by the nightly scan. Before that date neither had ever run here. The
17:30 entry also gained the `lco-sync` prefix (README "LCO proposal sync") since the
2026-10-25 snapshot. The `*/5` pull-deploy and tunnel-check entries are
recorded in their own sections and are not repeated here.

`cronjob.txt` itself is not tracked (it was a root-level file that only ever
made sense as this host's literal crontab, never as example config); this
block is now the record of what the host actually runs, kept alongside the
other deliberately-recorded host state in this file. Update it here, not in a
tracked `cronjob.txt`, the next time the crontab changes.

**Rule:** pin `MUSCAT_OBSLOG_DIR` explicitly in `.env`, on a single host or
many — never rely on its `$HOME`-relative in-code default in production.
`MUSCAT_DATA_DIR`'s in-code default (`/data`) is not `$HOME`-relative and
needs no pin as-is; pin it too only if it's ever pointed somewhere else. The
startup log (`[startup] env config:`) now prints the resolved value whenever
a variable is using its in-code default, so an unpinned shared-input path is
visible instead of silent.

### Persistent staging cutover (#482, pending)

The November 30 snapshot review found 20 user rows, 12 groups, 68,495
observation summaries and 74 terminal jobs in staging. Its prose output
directory occupied 41 GiB. Review both the catalog and the product trees
before opening the hostname. At cutover, stop staging and its previews and
quiesce SQLite writers. Archive the database with any SQLite sidecars,
obslog, prose, timer and harmonic trees under a private mode-0700 directory.
A private cutover candidate was initialized on November 30 at
`~/deploy/test/persistent-next/`. Its catalog passed SQLite quick_check after
mirroring 20 identities and 12 groups. It contains no observations or jobs.
Refresh grants again when switching the service.

Initialize an empty staging catalog and fresh staging product directories at
the configured paths. Preserve the archive until the maintainer retires it.
Set `MUSCAT_STAGING_SOURCE_PROSE_DIR`, `MUSCAT_STAGING_SOURCE_TIMER_DIR`, and
`MUSCAT_STAGING_SOURCE_TTV_DIR` to the read-only production prose, timer, and
harmonic trees respectively. The prose tree supplies photometry runs and fit
input provenance. Ephemeris imports the fits containing the measured times and
can also import a selected harmonic result. Configure the timer tree
to enable **Sync from production** on Transit Fit. The staging process needs
read access to completed fits and write access to its own `MUSCAT_TIMER_DIR`.
The import fingerprints the selected run's configuration, light curves,
provenance and output files. A change to any of these creates a new staging
run. An unchanged source reopens the existing staging copy.

Set `MUSCAT_STAGING_SOURCE_DB` in staging to the production catalog and
`MUSCAT_DB_PATH` to the desired new staging file. Run
`uv run muscat-db access init-staging` once while the destination is absent, then run
`uv run muscat-db access mirror-staging` from the staging checkout at cutover
and every minute from cron. It copies account identities and grants. Staging
rejects protected requests after one hour without a successful refresh.

The default preview uses a dedicated nginx Basic Auth listener on 127.0.0.1:8887
and the worktree backend on 127.0.0.1:8888. Install the following from the
deploy checkout as root. The raw secret must be readable by the account
running the preview. Use that account's name for `preview_user`.

```bash
umask 077
openssl rand -hex 32 > /etc/muscat-db/preview-proxy-secret
chown "$preview_user" /etc/muscat-db/preview-proxy-secret
sed 's/.*/proxy_set_header X-MuSCAT-Proxy-Secret "&";/' /etc/muscat-db/preview-proxy-secret > /etc/nginx/muscat-db-preview-secret.conf
sed -e 's/127\.0\.0\.1:8002/127.0.0.1:8887/g' -e 's/127\.0\.0\.1:8003/127.0.0.1:8888/g' -e 's/muscat-db-proxy-secret.conf/muscat-db-preview-secret.conf/' -e '/proxy_set_header X-Forwarded-User/a\        proxy_set_header Authorization "";' deploy/nginx-staging.conf > /etc/nginx/sites-available/muscat-db-preview
ln -s /etc/nginx/sites-available/muscat-db-preview /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
```

Tunnel SSH to port 8887. For another worktree, provision a separate port pair.
Stop old preview processes before cutover and use worktrees containing the
staging grant check when running against the persistent catalog.

1. In the nightly production cron above, retain the existing command through
   `bash deploy/nightly.sh run` and remove the trailing staging backup and
   staging scan. Keep the production freshness check and the other ingestion
   and backup schedules. Confirm the next nightly build produces its regular
   backup and preserves a staging-only result.
2. Once staging holds only approved data and its job queue is verified, set
   `MUSCAT_MAX_FULL_JOBS=1` in the staging checkout's `.env`. The test-branch
   deploy supplies the per-user ceiling of one, disables LCO submissions and
   displays the deployed revision in the navigation bar.
3. Create a dedicated Cloudflare Access application for
   `db-test.muscat-team.jp`, apply the same ordered policies and identity rules as production (including
   requires and exclusions), and set its
   audience in staging's `MUSCAT_CF_AUD` along with `MUSCAT_CF_TEAM_DOMAIN`.
   Install `deploy/nginx-staging-access.conf` alongside the existing listeners,
   run `nginx -t`, then reload nginx. Point the staging hostname's tunnel
   ingress to `http://127.0.0.1:8011`. Verify an authorized staging identity
   can sign in and the staging validator rejects a production-audience token.

### Engine checkouts

Each pipeline engine must track its owner's repository. Forks exist, so a checkout
pointing somewhere else is not obvious from the directory name alone:

| Engine | Required remote |
|---|---|
| prose2 | `github.com/jpdeleon/prose2` |
| timer | `github.com/john-livingston/timer` |
| harmonic | `github.com/john-livingston/harmonic` |

The conda environments supply each engine's dependencies; the code itself comes from
these checkouts through editable installs, so the ref a checkout sits on is the
version of the engine that runs. `timer` and `harmonic` record `editable: true` in
their `direct_url.json` pointing back here, and `prose` imports from
`ext_tools/prose2/prose/__init__.py`. See #79 for what is missing about the
environments themselves.

A remote alone does not identify what runs, because every engine is checked out on
a branch rather than at a release, and none of those branch names exists on the
remote it tracks. Record the ref and commit alongside the remote, and re-record them
whenever an engine is updated on the host. A branch name is not enough on its own:
it does not let anyone else reproduce a run, and a commit that was never pushed
cannot be recovered at all if this host is lost.

The state observed at any given time is tracked in the issue that covers it rather
than here, so this section does not go stale: see #77.

Record, 2026-10-22: prose2 `github.com/jpdeleon/prose2` @ `main` `8c3b0aa7`
(no tracked changes; one untracked planning note, `INSTRUMENT_DECISION_TABLE_PLAN.md`).
It adds jpdeleon/prose2#22: `SequenceParallel` serializes its blocks once per run
instead of once per image, which lifts photometry from ~4 to ~20 frames/s on this
host with bit-identical fluxes. Local `main` now tracks `origin/main`; before this
it had no upstream, so a bare `git pull` failed.

Record, 2026-10-13: prose2 `github.com/jpdeleon/prose2` @ `main` `eb8e8183`
(clean). It includes jpdeleon/prose2#11 (`ep60` SOPHIA camera name; `up`/`Y`/`w`
sinistro saturation limits) and #12 (opt-in `keyword_gain`/`keyword_read_noise`
header override). Observed on ut2, ut3, ut4 and ut5, which share one checkout
through `/ut2`, so there is one copy to keep current.

Camera definitions come from `~/.prose/*.telescope`, which are **symlinks into
`prose2/data/`**, so a `git pull` of the checkout is the whole refresh.
`prose.CONFIG.update_builtins()` is not part of it: it rewrites only the ten
observatory files in `prose/builtins.py` and never touches `data/*.telescope`. A
`.telescope` file added upstream needs one `ln -s` into `~/.prose` (done for
`qhy600` and `sbig` on 2026-10-13).

A bare `FITSImage(path)` resolves its telescope by matching the header `INSTRUME`,
then `TELESCOP`, against each file's `names`. As of this record only Sinistro
(`faXX`, `ep60`) matches real LCO frames; MuSCAT3/4, SBIG and QHY600 frames fall
back to the default telescope (gain 1, read noise 9), so their `keyword_*` opt-ins
are not reached yet.

Verify before trusting a pipeline result, since a fork can be behind upstream or
carry a patch that exists in no release:

```bash
for e in prose2 timer harmonic; do
  d="$HOME/github/research/project/ext_tools/$e"
  printf '%-9s %s @ %s %s\n' "$e" "$(git -C "$d" remote get-url origin)" \
    "$(git -C "$d" rev-parse --abbrev-ref HEAD)" "$(git -C "$d" rev-parse --short HEAD)"
  git -C "$d" status --short | head -3
done
```

A dirty working tree here is a defect, not a convenience. An engine patched only on
this host is reverted by the next `git pull`, and until then both repositories behave
differently from their source. Commit and push the fix, or revert it and adapt
muscat-db instead. `AGENTS.md` has the rule for deciding which.

**Production should not run out of these `-e` checkouts at all — tracked in #101.**
The editable installs above are correct for interactive engine development (that is
what `-e` is for), but a job subprocess launched against the same env a `pip install
-e` was just run into picks up the next uncommitted save with no error and no
deploy step, which is how #77/#84 happened. The decided approach (see #26's
comment thread, which found and fixed the same problem one layer up for the
muscat-db checkout itself): separate conda envs for production from the ones used
for dev — e.g. `prose-prod`/`timer-prod`/`harmonic-prod`, each `pip install
git+https://github.com/<owner>/<repo>@<sha>` (non-editable) rather than `-e`, left
alongside the existing `prose`/`timer`/`harmonic` dev envs untouched. Point
`MUSCAT_PROSE_CONDA_ENV`/`MUSCAT_TIMER_CONDA_ENV`/`MUSCAT_HARMONIC_CONDA_ENV` at the
`-prod` envs in production's `.env` once they exist; record each engine's pinned
remote+SHA here, next to the dev-checkout table above, when that lands. Not done as
of this writing — see #101 for status. muscat-db's own launch path no longer needs
an engine checkout on `sys.path` via `cwd` to find the code (photometry now resolves
the `photometry` console script from the conda env directly, matching how transit-fit
and TTV already resolved `timer-fit`/`harmonic`), so the env's installed package is
authoritative for all three pipelines once the `-prod` envs exist.

#### Pinned production engines

`deploy/engines.toml` records each engine's repository, full commit, and
revision-specific production environment name. The repository must be the
owner's; `engines.py` rejects a fork. `deploy/engines.py` audits the development baseline,
clones its working dependencies into a **new** environment, replaces the editable
engine with the pinned non-editable Git install, and verifies repository, commit,
interpreter, import location, and `pip check`. It refuses to overwrite an existing
environment. A failed provision leaves an unapproved environment for diagnosis;
do not select it for production. An existing environment must pass `verify` before use.

Use the full prose2 release version for each new Miniconda environment (`prose-prod-<major>.<minor>.<patch>`). The full upstream commit remains the installation pin.

The current pins are:

| Engine | Repository | Commit | Candidate environment |
|---|---|---|---|
| prose2 | `jpdeleon/prose2` | `d1ee10bc58de2d14d0812c350d9ee421f8565b9c` (v3.10.0) | `prose-prod-3.10.0` |
| timer | `john-livingston/timer` | `b8428258c9b62266532173af4abd7fbafee6dcef` | `timer-prod-b8428258` |
| harmonic | `john-livingston/harmonic` | `a32fb8e32ca776e0e6e7dc92ad4232cef1f12194` | `harmonic-prod-a32fb8e3` |

The 2026-10-18 audit below covered prose2 `6029ea87` and timer. prose2
v3.4.0 (`3daed56b`) adds jpdeleon/prose2#16 (read-only configuration loading) and
leaves telescope definitions unchanged; `harmonic-prod-a32fb8e3` is new. Both were
installed and verified on 2026-10-24 (see the activation record below).

These retain the working baseline's Python (prose 3.10.15, timer 3.13.13,
harmonic 3.12.13) and
science dependencies. Prose's one explicit dependency override is
`matplotlib==3.8.4`: the working environment's 3.9.3 violates the current
owner package's `matplotlib<3.9` constraint (the old editable metadata did not
report this). The override is recorded in `engines.toml` and verified against the
installed version. On success,
`<environment>/muscat-engine.json` records the installation identity, exact conda
package URLs, and full pip freeze. Preserve this record with each deployment.
Cloning is a migration from an audited working baseline, not a portable lockfile
installer: a later clone of a changed development environment may have different
dependencies even at the same engine commit. Compare dependency records before
accepting any rebuilt environment.

**Activated on 2026-10-24** for the production web app (`:8001`) and the fleet
(ut3–ut7), with `main` at `5220fef1`:

- `deploy/engines.py install prose harmonic` provisioned `prose-prod-3daed56b` and
  `harmonic-prod-a32fb8e3` on ut2; `timer-prod-b8428258` was reused. `verify` passes
  for all three on ut2 and ut3–ut7, which share `/ut2/jerome/miniconda3`.
- The dependency records are checked in under
  `deploy/conda/production/{prose,timer,harmonic}.json`.
- `tests/test_pinned_engines_slow.py` passed for photometry preview and full
  reduction (the pinned run launched frozen, through the same job environment and
  log header as production) and for timer optimize-only and seeded sampling. The
  real Sinistro/260624 TIC88297141 light curve is identical, and timer's real KIC
  multi-band smoke fit has identical posterior means. The sampling check uses only
  20 tuning and 20 draws; it tests migration compatibility, not scientific
  convergence.
- harmonic has no slow comparison yet. A replay of the recorded TOI7504 two-planet
  fit (`-l bc`, seed 42) against the dev env gave the same ΔBIC (−12.40), χ² equal to
  about 1e-7, and every posterior median within 0.064 posterior SD; the remaining
  difference is the owner's parameter order. A single planet letter without
  `--non-transiting-outer` has no planet pair and so no TTV model; the owner's
  commit fails it with `KeyError: 't0_<letter>'`.
- `deploy/workers.py --profile prod up` rendered the engine selections into the
  worker env files, and the four engine lines from `web-env` were added to
  production's `.web-env` before the web process was restarted in `muscatdbgui`.
  Pinned engines now report `version+git.<SHA>`.

The pre-activation `.web-env` and worker env files are kept in
`~/temp/rollout-20261024/` for the Rollback below; the dev and earlier `-prod`
environments are untouched.

**Production photometry uses a frozen effective telescope configuration.**
With `MUSCAT_PROSE_FROZEN_CONFIG=1`, reductions and postprocessing run
`<pinned env>/bin/python -I -m <module>` with `PROSE_CONFIG_FILE` pointing at the
packaged `_prose_telescopes.yaml` and `PROSE_CONFIG_SHA256` set to its digest.
prose2 (jpdeleon/prose2#16) then loads that file read-only before touching HOME:
it never reads `~/.prose` or development telescope symlinks, never creates shared
config files, never downloads the unused Ballet model, and rejects configuration
writes. A missing or changed file fails without falling back to `~/.prose`.
prose exports both variables, so spawn and forkserver workers load the same file;
the adapter's fork-only restriction is gone. This is one authoritative,
version-controlled configuration, not a configuration directory per environment.
muscat-db checks the packaged checksum before each launch. `-I` keeps cwd,
`PYTHONPATH` and user site-packages from shadowing the pinned install.

Frozen mode refuses to launch unless the selected env reports a pinned,
non-editable prose (`version+git.<SHA>`), and refuses `MUSCAT_PROSE_PYTHON`,
which would bypass the selected env.

The current snapshot preserves 102 effective aliases, including builtin/custom
definitions, the MuSCAT3/4 camera IDs, resolved duplicate-name precedence, and
YAML tuple types. It records the source telescope-file hashes. It was captured
with the pinned prose2 3.5.1 engine; the procedure and changes from the previously
activated snapshot are recorded below. The digest is
written at the top of each run log and stored as
`tool_versions.prose_config_sha256` in `_product.json`. `engines.py verify`
imports the real pinned engine with the file selected the way production launches
it, and requires a read-only configuration with the pinned digest; an engine
without #16 fails this check. The YAML is included in the installed muscat-db wheel.

To prepare a future configuration update, `deploy/engines.py capture-config
--snapshot <new-file>` captures the effective configuration using clean engine
code at the approved commit. It refuses to overwrite an existing snapshot. Review
the candidate's scientific settings, then update the packaged YAML and both
recorded SHA-256 values (`muscat_db/prose_config.py` and `engines.toml`) together.
Never regenerate the production snapshot automatically at launch or by following
live symlinks.

### Prose2 3.10.0 production rollout (2026-12-04)

Release `ddb31c3` activated `prose-prod-3.10.0` on the production web host
(ut2, port 8001) and all five photometry workers (ut3–ut7). All six hosts
verified the pinned `jpdeleon/prose2` commit
`d1ee10bc58de2d14d0812c350d9ee421f8565b9c` and the read-only telescope
configuration with 102 aliases. Keep the previous 3.9.0 environment,
`prose-prod-8598ad47`, for rollback.

The environment was provisioned on ut2 on 2026-11-26 and passed `pip check`.
Compared with 3.9.0, the explicit conda packages are identical and the pip
freeze differs only in the prose commit. The frozen telescope definitions
carry forward with updated release provenance. The configuration SHA-256 is
`8d37fd24fcf8ef4aa98d524ffe83029a2c77a35b3f155f428ecb121957aded6d`.

All four pinned-engine integration tests passed. After activation, ut5
completed the queued full K2-25 canary (`sinistro/211003/K2-25/release_517_canary`).
Its light curve contained all three expected measurements and its product
record identified the pinned engine commit.

The MuSCAT2 WASP104b comparison reproduced all 137 fluxes and timestamps.
For MuSCAT4 TOI-5012, one additional low-signal exposure in `i_narrow`
raised the 10-minute binned scatter from 2,687 to 9,759 ppm, while the largest
normalized-flux difference across the 318 shared exposures was 0.000168.
[Rollout results and benchmark details](https://github.com/muscat-team/muscatdb/pull/517#issuecomment-7407085517)

Behaviour changes to announce, described under
[target identification](../docs/science.md#target-identification):

- An undetected target can be added at a trusted WCS position, and the web
  interface does not flag the run.
- Under `--ref_select quality`, the `--tID` value that adds the target is the
  anchor frame's detection count. Saved values can be rejected or select a
  detected star.

### Prose2 3.9.0 candidate (2026-11-20)

The owner release `jpdeleon/prose2` at `8598ad47c2eb96bc10594fcdd882209d9dc3087d`
writes numbered reference charts for unmatched targets (jpdeleon/prose2#80).
The worker environment is `prose-prod-8598ad47`. Keep `prose-prod-454b3df8`
available for rollback. The frozen telescope configuration carries forward
the 3.8.0 definitions with updated release provenance. Its SHA-256 is
`299b371832128bdcd2fa672a787742b7548b4512fb05d6b29b8c11d49da0b130`.

### Prose2 3.8.0 candidate (2026-11-17)

- Owner repository: `https://github.com/jpdeleon/prose2`.
- Release/tag commit: `454b3df8b446d954de7937826762a264203eaea0` (`v3.8.0`).
- Candidate environment: `prose-prod-454b3df8`; keep `prose-prod-714b4071`
  available for rollback.
- Frozen configuration SHA-256:
  `71d3a5fc82523b32d51fb9377b808175c122c0a178f7f6a1206b3cb5d33e8d5c`.

This incorporates aperture-based source-peak measurement (jpdeleon/prose2#53)
and the jpdeleon/prose2#55 fixes: NaN-safe MAD clipping, capped
comparison-star imputation with validated explicit cIDs, a frame that raises
being discarded instead of aborting `SequenceParallel`, a dead worker raising
instead of hanging, saturation screening of comparison stars in every frame,
and target identification in Gaia at the observing epoch. A band whose target
is not within 5 arcsec of any detected source, or whose saturation screen
leaves no comparison star, now fails rather than reducing another source.

Contract changes muscat-db already handles:

- `run_photometry` exits `3` when only some bands were reduced. muscat-db maps
  the unchanged `photometry PARTIAL FAILURE` log marker to `error` before it
  looks at the return code, so job states are the same as before.
- The light-curve CSV gains `PeakRadius(pix)`; `transit_fit.py` excludes it
  from covariates.
- Each band writes `…_{band}_{date}_band_covariates.png`, displayed under its
  band tab separately from the multi-band covariate summary.
- The photometry page exposes `--save_flux_datacube` as an opt-in and offers the
  resulting `*_flux_datacube.npz` separately from the final light-curve archive.
- The Precision controls forward `--comp_ensemble`, `--comp_criterion`,
  `--comp_min_flux_frac`, `--clip_star_sigma`, and `--clip_star_window` when
  non-default. Defaults preserve the previous behaviour. The page reads the
  saved `{band}__noise__*` scalar diagnostics from the selected main NPZ archive;
  numerical processing stays in prose2. See `docs/science.md`.

The telescope definitions and declared dependencies in prose2 are unchanged
between v3.5.3 and v3.8.0. The frozen settings, aliases, and source-file hashes
are preserved; only the engine commit/version provenance and resulting digest
change. The dependency record differs from `prose-prod-714b4071` only in prose
itself. Provisioning, activation and rollback follow the 3.5.3 procedure below.
Existing light curves remain unchanged; rerun under a new run name to compare.

The light-curve comparison between prose2 releases moved out of muscat-db.
`test_photometry_pinned_matches_production` (prose 3.4.0 with
`tests/data/prose_340_telescopes.yaml`, automatic aperture selection) failed on
intended prose2 changes and compared prose versions, which is prose2's concern.
It is now prose2's release benchmark (jpdeleon/prose2#74,
jpdeleon/prose2#75): a fixed-aperture, fixed-comparison check against the
previous release on TOI-3884 and WASP-104b, plus an automatic-selection report
on the nights compared for this pin. The 3.4.0 fixture was removed; it remains
in git history.
`tests/test_pinned_engines_slow.py` keeps the muscat-db contract checks: the
pinned install produces timer inputs, and timer reproduces its baseline.

### Prose2 3.5.3 candidate (2026-11-06)

- Owner repository: `https://github.com/jpdeleon/prose2`.
- Release/tag commit: `714b4071b8b329d113a6a3ae2d0aeb788ed5fc72` (`v3.5.3`).
- Candidate environment: `prose-prod-714b4071`; keep `prose-prod-dd19c2e2`
  available for rollback.
- Frozen configuration SHA-256:
  `4f6701ae520755f487888c4ea95da92edddc3650b250ee4f47a88722edf796e0`.

This incorporates native-unit saturation thresholds and configuration matching
from jpdeleon/prose2#49 and per-band shared-reference screening from
jpdeleon/prose2#51. BANZAI frames use their header `SATURATE` in electrons;
MuSCAT/MuSCAT2 retain matched telescope limits in ADU. Shared-reference runs
screen comparisons on each band's representative middle frame, using its own
threshold and native pixels. This is not per-exposure saturation masking.

The telescope definitions in prose2 are unchanged between v3.5.1 and v3.5.3.
The reviewed frozen settings, aliases, and source-file hashes are preserved;
only its engine commit/version provenance and resulting digest change.
`deploy/conda/production/prose.json` records the candidate installation.

Provision and verify the candidate with `uv run python deploy/engines.py install
prose` (once) and `uv run python deploy/engines.py verify prose --record` before
activation. Coordinate the web process and production workers using the engine
procedure above; the PR does not restart services or switch running jobs.
For rollback, restore the previous pin, snapshot, checksum, and worker profile
together. Existing light curves remain unchanged; rerun under a new run name
to compare saturation exclusions and photometry.

### Prose2 3.5.1 candidate (2026-10-28)

This candidate follows [jpdeleon/prose2#48](https://github.com/jpdeleon/prose2/pull/48)
and supersedes the 3.5.0 candidate in #322. Preparing it did not activate it on
production or the fleet. The earlier activation record above remains historical.

- Owner repository: `https://github.com/jpdeleon/prose2`.
- Release/tag commit: `dd19c2e238336f3cf25cc9f3af2581c3366ba210` (`v3.5.1`).
- New environment: `prose-prod-dd19c2e2`; earlier environments remain installed.
- Frozen configuration SHA-256:
  `54955f39468408dbd14676ba4943772998c5fc28e2b995f0f5dced548ca26be0`.
- `deploy/conda/production/prose.json` records the actual non-editable installation,
  its dependencies, and the successful read-only configuration verification on ut2.

The configuration was captured with `deploy/engines.py`'s `capture_config` from
the installed 3.5.1 interpreter. Its input was #322's reviewed schema-1 snapshot,
loaded read-only through `PROSE_CONFIG_FILE`, beside copies of the preserved
source telescope files. Every copied file was checked against that snapshot's
SHA-256 manifest before capture. The captured settings, telescope mappings, and
file hashes equal #322's snapshot; only engine provenance changes. Compared with
the activated 3.4.0 snapshot, this retains #322's addition of the MuSCAT3/4
`ep02`–`ep09` aliases and the corresponding band definitions.

The new `time_reference` telescope field defaults to `auto`; no manual timing
setting was added to the snapshot. Header-aware exposure midpoint corrections,
uncertainty corrections, and removal of invalid target frames are performed by
prose2. Consequently old/new light curves need not have identical timestamps,
errors, or row counts. Existing CSV/NPZ products remain readable. The photometry
smoke test checks finite measurements, increasing times, positive errors, and
exact preservation of `BJD_TDB`, `Flux`, and `Err` when staging timer input.

Automatic annulus selection can now reject geometry that encloses a known
contaminant. Inspect the reference image and supply the existing aperture and
annulus overrides for such a field. Do not silently bypass that check. The GUI
continues using the engine defaults for `--workers`, `--chunksize`, and `--plots`;
these optional flags do not require a command-builder change.

Validation on ut2:

- `deploy/engines.py verify prose --record`: non-editable 3.5.1 at the pinned
  commit, Matplotlib 3.8.4, read-only snapshot, 102 aliases, and `pip check` pass.
- Frozen-config, deployment, product-record, and timer CSV tests: 151 passed.
  The new consistency test was first observed failing against the old snapshot.
- Ruff and the strict MkDocs build pass.
- Production-baseline comparison (2026-10-29): full g-band reductions of
  MuSCAT3/230605 TOI-3884 and MuSCAT2/200227 WASP104b use `prose-prod-3daed56b`
  (3.4.0), **not** the unreleased 3.5.0 candidate. The baseline uses production's
  original telescope snapshot (`39503fce…`, preserved in
  `tests/data/prose_340_telescopes.yaml`); the candidate uses the packaged
  `54955f39…` snapshot. Commands supply catalog coordinates and
  `--avoid_nearby_star`, with no clipping options. MuSCAT3 uses automatic
  comparison selection; MuSCAT2 fixes reference frame 417 and comparison IDs
  2 and 3, the ensemble from its recorded successful reduction. Production
  3.4.0's automatic selector returns no comparison stars for this night, so
  the controlled numerical comparison must use an explicit common ensemble.
  MuSCAT2 uses 138 calibrated g frames (137 at `EXPTIME=30`, plus one
  20 s frame). Both engines reject one 30 s frame during alignment; MuSCAT3
  uses BANZAI frames (`EXPTIME=45`). Outputs and logs are isolated under
  `~/temp/pr328-review/`. Both engines are restricted to two CPU cores; 3.5.1
  also uses `--workers 2 --plots none`. No engine installation was modified.
- `tests/test_pinned_engines_slow.py::test_photometry_pinned_matches_production`
  restores baseline-versus-pin checks for both nights. It uses private copies of
  the MuSCAT2 calibration cache, matches retained rows against the expected
  midpoint using each frame's `MJD-STRT` and `EXPTIME` metadata, and requires unique matches, at least 99% frame
  retention, finite timer inputs, positive errors, and increasing times. It
  also fails on target-localization/brightest-star fallback warnings. The
  allowed UTC offset error is 1 ms and BJD offset error is 10 ms (barycentric
  correction changes over an exposure). Absolute normalized-flux tolerance is
  0.001 (1000 ppm), a migration-regression bound, not a science precision claim.
  The check rejects an exposure-start candidate and an injected 2000 ppm flux
  change before passing on both actual 3.5.1 outputs. The default fast suite
  passes: 3615 tests, 80 skips, 2 expected failures, and 22 passing subtests.
- Remote verification completed on 2026-10-29 for `muscat-ut3` through
  `muscat-ut7`: `deploy/engines.py verify prose --conda
  /ut2/jerome/miniconda3/bin/conda` passes on every host, confirming the
  non-editable `dd19c2e2` installation, Matplotlib 3.8.4, read-only snapshot
  `54955f39…`, and 102 aliases. Use the `muscat-utN` SSH names; `utN` aliases
  are not configured. No remote service was modified.

Per-column differences below are **3.5.1 minus production 3.4.0** on matched
rows: 219/219 for MuSCAT3 and 137/137 for MuSCAT2. Median signed difference and
maximum absolute difference use finite pairs; flux differences are in ppm of
normalized flux. No rows are silently dropped from the timing/flux checks.

| CSV column (delta units) | MuSCAT3 median / max absolute | MuSCAT2 median / max absolute |
| --- | ---: | ---: |
| BJD_TDB (s) | 22.497886 / 22.497967 | 15.000039 / 15.000120 |
| Flux (ppm) | -0.370246 / 65.403970 | 0.000000 / 0.000000 |
| Err | 0.004420 / 0.123819 | -0.000337 / 0.000383 |
| Bkg(ADU) | 5.406221 / 143.782413 | 0.000000 / 0.000000 |
| Airmass | 0.000000 / 0.000000 | 0.000000 / 0.000000 |
| Dx(pix) | 0.000000 / 0.000000 | 0.000000 / 0.000000 |
| Dy(pix) | 0.000000 / 0.000000 | 0.000000 / 0.000000 |
| Peak(ADU) | 0.000000 / 0.000000 | 0.000000 / 0.000000 |
| FWHM(pix) | 0.000000 / 0.000000 | 0.000000 / 0.000000 |
| GJD_UTC (s) | 22.500019 / 22.500059 | 14.999999 / 15.000039 |

MuSCAT3's UTC shift is 22.5 s. MuSCAT2 retains one 20 s exposure (10 s shift)
and 136 exposures of 30 s (15 s shift); the regression checks both, rather than
assuming the reference frame's exposure applies to the whole night. Median
`Err` changes by +22.335007% (MuSCAT3) and -20.491283% (MuSCAT2). MuSCAT2 fluxes
are identical. Times, fluxes and uncertainties are finite, uncertainties are
positive, and times increase in both accepted comparisons. MuSCAT3's candidate
has six missing `Bkg(ADU)` diagnostics, versus zero in production; its background
statistics above cover the 213 finite pairs. All MuSCAT2 columns are finite.

Fixture screening matters: the default KIC/260810 trial had missing uncertainties
in 1094/1185 production rows and 1097/1185 candidate rows. In the Kepler-45b/260425
trial, neither engine localized the catalog target; both fell back to the brightest star.
Neither trial is used as acceptance evidence; the regression rejects both cases.
On WASP104b/200227, production's automatic comparison selection returned an empty
ensemble and 137 NaN flux/error rows. The explicit common ensemble above avoids
that production failure without modifying either engine. These findings and the
six missing MuSCAT3 background values are retained as limitations, not filled
with synthetic values to make the checks pass.

For rollout, use the coordinated activation procedure below after the release
reaches `main`. Provision and verify `prose-prod-dd19c2e2` on every worker host
before selecting it. Drain photometry work, apply the prod worker profile, change
production's existing `MUSCAT_PROSE_CONDA_ENV` export to `prose-prod-dd19c2e2`, and
restart the web process in `muscatdbgui`. Keep `MUSCAT_PROSE_FROZEN_CONFIG=1` and
preserve all other exports. Confirm the new version/commit and snapshot digest in
the job log and `_product.json`. Coordinate the web export with the deployed
snapshot so the old engine does not run against the new configuration.

Rerun photometry and its dependent transit/TTV fits under new run names to obtain
the science corrections while retaining old results for comparison. **Do not mix
3.4.0 exposure-start products with 3.5.1 midpoint products in one transit fit,
ephemeris, or TTV analysis.** The convention changes by half of each frame's
`EXPTIME` (22.5 s for 45 s exposures; 15 s for 30 s exposures). muscat-db
applies no additional exposure correction. Before combining epochs, inspect
`tool_versions.prose` in every input's `_product.json` and re-reduce all selected
nights with the same midpoint engine, then regenerate their transit times.
Different run names preserve provenance but do not make mixed epochs safe.
Legacy products without recorded versions need their logs checked or must be
re-reduced; an automatic mixed-version input flag remains follow-up work. Rollback
restores both the previous engine selections and the previous packaged snapshot
and digest; changing the environment alone is insufficient. No database migration
is required.

**Harmonic runs on the owner's upstream with its default Lithwick priors.**
`john-livingston/harmonic` at `a32fb8e32ca776e0e6e7dc92ad4232cef1f12194` has no
`--mu-min-me`, `--mu-max-me` or `--z-max` CLI flags, so muscat-db no longer
offers or sends them (#77). The constraints step uses harmonic's defaults:
log-uniform mass 1–30 M⊕ per M☉ and |Z_free| ~ U(0, 0.1). Those bounds only
affect the post-fit Lithwick mass/eccentricity constraints in `harmonic.log`,
not the MCMC fit, samples, ΔBIC or plots. All earlier runs used exactly these
values. Adding the flags upstream is proposed in john-livingston/harmonic#1;
re-add the GUI inputs only once a pinned upstream commit has them.

**A selected engine env never falls back.** The production profile selects each
engine's env through `MUSCAT_<ENGINE>_CONDA_ENV`. When that env is missing, all
three launchers raise instead of falling back to `conda run`, an executable on
`PATH`, or the prose2 checkout. Development, which leaves these unset, keeps the
fallbacks. A checkout whose `.env` names an env that does not exist on that host
therefore stops launching that engine: provision the env or unset the variable
before deploying this change.

Prepare without changing any live process:

```bash
uv run python deploy/engines.py audit
uv run python deploy/engines.py install
uv run python deploy/engines.py verify
```

Use `--conda /absolute/path/to/miniconda3/bin/conda` for another installation.
Temporary build files go under `~/temp` (`--scratch` overrides this).
Verify on **each** worker host as well as ut2, and exercise the installed
`photometry`, `timer-fit` and `harmonic` entrypoints against isolated output directories.
Check telescope resources and both test/full execution paths. Run the fast suite
with `uv run pytest`; heavyweight integration checks must use separate databases,
output trees and obslog paths, never a default production run directory.

Roll out only after the PR is merged, released and taken by the deploy host:

1. Take a verified SQLite backup; record the current web and worker engine settings.
2. Confirm `deploy/engines.py verify` succeeds everywhere and that no jobs are active.
3. `deploy/workers.toml [profiles.prod].engine_envs` selects pinned prose, timer and
   harmonic for **both** `render_env` and `web-env`; `prose_frozen_config = true`
   enables the frozen configuration in both processes. Development keeps its existing environments
   and exports `MUSCAT_PROSE_FROZEN_CONFIG=0`.
   Apply with `uv run python deploy/workers.py --profile prod up`. Busy workers are
   deliberately left unchanged; re-run after they drain and check all units.
4. Merge the `web-env` engine exports into production's existing `.web-env`, preserving
   its Postgres and control-plane settings. Do not replace that file with only the
   generated fragment. Ensure `MUSCAT_PROSE_PYTHON` is unset in both `.env` and the
   launch environment: frozen mode refuses to launch while it is set.
5. Restart the production web process in `muscatdbgui`, verify `/healthz`, then run
   one queued job per migrated pipeline and check its log and `_product.json`.
   Pinned engines now record `version+git.<full SHA>` in the existing version fields.
   Editable (dev checkout) engines record `version+git.<HEAD SHA>.editable`, with
   `.dirty` appended when tracked files differ from HEAD; a `.editable` version in a
   production `_product.json` means the pinned env was not selected.

Rollback: stop admitting new work and let active jobs finish, restore the recorded
web exports and worker `engine_envs` (an operator-local config can select the old
envs), reapply the fleet configuration, and restart the web process in `muscatdbgui`.
When reverting to editable prose, also set `prose_frozen_config = false` for the
workers and `MUSCAT_PROSE_FROZEN_CONFIG=0` for the web process; the frozen launcher
deliberately refuses editable engines.
No old engine environment is removed by this workflow. Future upgrades provision
new environment names and repeat this process; never upgrade an in-use env in place.

### Cross-mounted raids
Three NFS servers auto-mount each other's storage:
- ut2 exports `/raid_ut2`
- ut3 exports `/raid_ut3` (mounted on ut2/ut6 at `/mnt_ut3/raid_ut3`)
- ut5 exports `/raid_ut5` (mounted on ut2/ut3/ut6 at `/mnt_ut5/raid_ut5`)

### Implication
The §12 shared-path precondition is **already satisfied for ut2/ut3/ut4/ut6**: the conda environments, external tools, repository, and (read-only) catalog database resolve through `/ut2`. Any new worker host needs the same autofs mount and NIS domain first. Logs and science outputs on this shared mount are what let the web host tail worker logs for SSE.

---

## Recommended worker role assignment (§12 durable queue)

Under §12 every worker runs the same `muscatdb worker --pipeline <name>` loop, pulling jobs from the durable queue (SKIP-LOCKED claim + lease). **No broker.** The **control plane** (PostgreSQL, `[cluster]`) lives on ut2.

### LCO archive worker queue (#389)

With `MUSCAT_LCO_FLEET_DOWNLOADS=1`, PostgreSQL deployments enqueue archive
downloads as `lco_archive_download` jobs in the existing jobs table, and the web
process never launches their transfers. Without it, downloads stay on the local
threads. `deploy/workers.toml` includes a separate systemd pipeline unit on ut3,
ut4 and ut7 only; ut5 and ut6 (157.82.29.x) were dropped after the canary below
measured them at about half the speed. Applying this configuration is a separate
deployment step; the change does not itself install/restart units or provision
directories.

**Rollout order.** A merge to `test` reaches staging, and a release to `main`
reaches production, within about 5 minutes, and neither provisions anything.

1. Before merging to `test`: create the limiter database and put
   `MUSCAT_LCO_RATE_DSN` in the staging web environment, `pg.env`, and the
   deploy checkout's `.env` (cron jobs such as `lco-sync` do not inherit the web
   service's environment, but read that `.env`). Without it, every archive
   request returns 503 as soon as the code deploys.
2. Before the release PR: do the same for the production web environment.
3. Apply the worker units and provision the spool for the profile.
4. Set `MUSCAT_LCO_FLEET_DOWNLOADS=1` for that web process and restart it. Run the
   small staging download and worker restart/cancellation checks below first.

The web process prints a `[startup] WARNING` for each setting that will block
archive access. To roll back, unset the flag so new downloads return to the local
threads; existing durable rows stay readable and cancellable while they drain.

**Decisions and bounds.** Transactional claims use a PostgreSQL advisory lock
and per-attempt lease tokens. Capacity is a hard ceiling of two download jobs
across the configured fleet database, one per host, with four concurrent frame
operations per job: at most eight transfers/URL refreshes, equal to the previous
single web job's default frame concurrency. Unpacking is serial within each
job. Neither downloads nor registration consume `MUSCAT_MAX_FULL_JOBS` or
`MUSCAT_WORKER_MAX_SLOTS`; the science pipelines keep their existing scheduling.
The existing one-profile-at-a-time fleet rule still applies: independently
running fleets against different databases would have independent caps and
must not be used to multiply download concurrency. The local SQLite downloader's
worker settings do not increase these fleet ceilings.

**Shared request limits (required before enabling archive access).** Every
application process that uses the archive, including SQLite/local web instances,
must install the `cluster` extra and set `MUSCAT_LCO_RATE_DSN` to the **same
PostgreSQL database**, independently of `MUSCAT_POSTGRES_DSN`. Provision one
dedicated database (for example `muscatdb_lco_limits`) on the existing PostgreSQL
server. Give its service role schema/table creation and read/write access;
tables initialize on first use. Use the same database and schema/search path on
ut2–ut7 and in dev/prod. A profile-specific limiter database would multiply
allowances and is unsupported. Do not reset/restore an older ledger while
requests are running; a lost ledger requires a 24-hour archive pause before
resuming, since its spent allowance cannot be reconstructed.

Store the DSN in the existing service-owned mode-0600 `pg.env`, using a host
reachable from all workers (not `localhost`). `worker-run.sh` exports it unchanged
when changing the queue's profile/database. Export that same secret into each
web service environment as well. The generated `web-env` output and systemd
units intentionally contain no DSN. `MUSCAT_LCO_RATE_DSN` does not fall back to
the queue DSN: absent credentials, missing dependencies, unreachable PostgreSQL
or a malformed stored policy fail closed with a safe HTTP 503, immediately and
without a `Retry-After`: these are configuration faults or outages, not rate
limits, so no caller sleeps on them. Science workers and
Observation Portal scheduling remain usable; archive searches/downloads require
this configuration. No production database or credentials were provisioned as
part of this change.

The fixed fleet policy is one archive API request start per second and 4,000
requests in a rolling 24 hours, aggregated across every app identity/profile.
Anonymous API requests also have a 500-request rolling allowance. These leave
headroom below both conflicting LCO publications: the [archive guide lists
5,000 authenticated / 3,500 anonymous requests per day](https://lco.global/documentation/archive-documentation/),
while the [developer reference lists 50,000 / 1,000 per 24 hours](https://developers.lco.global/#archive)
(checked 2026-11-05). We use the lower limit for each identity class, rather than
assuming which upstream quota is enforced. Neither page says whether LCO counts
the allowance per account, per API token or per IP address, nor whether the day
is rolling or calendar (rechecked 2026-11-07); "all logged in users are limited
to" suggests per user. One aggregate budget is the only choice that stays inside
the limit under all three, so it is shared by every user, the monitor and the
archive panel. If LCO confirms per-account counting, the budget can be split per
identity. All archive metadata searches,
pagination, monitor queries and worker URL refreshes use this ledger; every
redirect hop is charged according to its destination. Failed HTTP requests and
abandoned permits still count. A transaction/advisory lock and PostgreSQL clock
serialize admissions; no midnight reset or process restart replenishes the
budget. Only fixed scope names, timestamps, policy numbers and an anonymous
flag are stored, never tokens, token hashes, users, URLs or signed query strings.
Staging and production run different releases between a merge and a release, so
each process records its policy in `lco_rate_policies` with a last-seen time, and
every process enforces the strictest policy seen within the last hour
(`POLICY_TTL_S`), never laxer than its own. Lowering a limit in code therefore
takes effect everywhere as soon as one release runs it, and lasts only while that
release keeps running: a branch, dev server or laptop with lower limits stops
tightening production an hour after its last archive request. Raising a limit
takes effect an hour after the last process running the old code stops. No
manual update is needed in either direction. The `policy` column of
`lco_rate_state` only shows the policy last applied.

S3/object GETs have a separate shared four-starts-per-second pace and do not
consume the archive API daily allowance. Existing job/frame concurrency ceilings
still apply. API and storage scopes each propagate HTTP 429 cooldowns; storage
503s also trigger cooldowns. `Retry-After` delta seconds and HTTP dates are
honored using database time, with a 60-second fallback for missing/malformed
values and a one-second minimum. A shared cooldown lasts at most 15 minutes
(`MAX_SHARED_COOLDOWN_S`) whatever the header says, because it stops dev,
staging, production and every worker at once: peers re-probe after it, and a
throttle that is still real publishes a new cooldown. A longer stored cooldown,
left by an older release or set by hand, is shortened to 15 minutes from the next
admission. Otherwise a later, shorter `Retry-After` never shortens an existing
cooldown. To clear one by hand, run
`UPDATE lco_rate_state SET cooldown_until = 0 WHERE scope = 'archive'` (or
`'storage'`) in the limiter database.
Peers recheck admission after the wait, so recovery is paced. Already-started
requests cannot be recalled. Frames have at most three attempts (the existing
retry environment setting is clamped to 1–3), with exponential jittered delay
(first retries 1–2 and 2–4 seconds, helper capped at 30 seconds); no nested
metadata retry loop multiplies that budget.

Interactive searches/monitor calls wait at most two seconds for admission,
then return HTTP 429 with `Retry-After` and JSON `retry_after`. The monitor
persists at least that delay before its next poll. Durable workers wait without
holding DB connections, check cancellation/lease ownership every 250ms, and
continue renewing their job lease independently. The transfer deadline begins
after admission. A daily wait remains a durable running job and occupies its
download slot, but no science slot. Unavailable coordination permits no new
outbound requests. External scripts, direct LCO use and Observation Portal
requests are outside this archive allowance; the headroom cannot guarantee a
token's upstream quota if those clients consume it. This is request pacing and
budgeting, not a bandwidth limit.

Leases last 300 seconds and renew every 15 seconds. PostgreSQL statement and
lock waits are bounded to 10 and 5 seconds in archive transactions. A failed
renewal stops new work; a monotonic 150-second safety deadline fences a paused
executor before its next operation or publish. Socket reads have a 10-second
timeout, transfers a total deadline of `MUSCAT_LCO_ARCHIVE_TRANSFER_DEADLINE_S`
(default 120 seconds, longer when the response declares more than 256 KiB/s can
deliver in that time; frame metadata publishes no size), and funpack its existing
300-second timeout. Frame transfers reuse kept-alive HTTPS connections (one pool
per process, `lco_transport`); a fresh TLS connection per frame cost about half
of each transfer over the round trip to the archive's S3 bucket. Request counts
are unchanged: every hop, redirects included, is still validated and admitted by
the shared limiter. Each frame is funpacked as soon as it is on disk, by
`MUSCAT_LCO_ARCHIVE_FUNPACK_WORKERS` (default 2) workers per job, while later
frames transfer; a lost lease cancels queued unpacks. Files are written to attempt-specific sibling temporary
paths and renamed only while ownership remains valid. A hard NFS stall can
delay a thread's exit; it cannot authorize an old attempt to publish after it
resumes. Failed transient transfers retain the existing per-frame retry budget;
jobs have three download attempts, separate from three registration attempts,
with 30/60-second retry delays. Expired leases are reclaimed by the next queue
pass, including after cancellation. A worker that stops cleanly (SIGTERM from
`systemctl restart`, `workers.py up`, a deploy) hands its running job back
instead: `worker.run` calls `lco_download.shutdown()` on exit, the job stops at
its next lease check, and `ArchiveQueue.release` makes it pending at once,
refunds the attempt, sets no retry delay and wakes the other workers. The wait is
bounded at 20 seconds (`_SHUTDOWN_GRACE_S`, below systemd's 90-second stop limit);
a job that does not stop in time, or a worker that is killed, still waits for its
lease to expire. The web process does the same for a registration job on a
graceful shutdown. Permanent errors and exhausted attempts
remain visible as errors. Terminal job history is durable until explicitly
deleted; the old in-memory job TTL does not expire fleet history. Seven days after
a job ends, its per-frame results leave the row and its summary stays. Page and
poll listings read at most 200 rows without per-frame payloads, and progress is
saved at most every 10 seconds, so cost does not grow with history or frame count.

**Paths and credentials.** `archive_root` and `archive_spool` in each fleet
profile are rendered into both the worker environment and `web-env` output.
Production uses `/data` and
`/ut2/jerome/.config/muscatdb/archive-downloads-prod`. Development uses
`/ut2/jerome/deploy/test/lco` and a separate `archive-downloads-dev` spool; the
development data root must be provisioned before use. The root must already
exist. Keep the common path spelling (`/data`) even though its resolved path
differs on the storage server; result paths are converted back to that shared
alias before persistence. Worker and web data-root settings must match.

The control plane resolves the submitting user's archive token using the
existing per-user/global fallback rules. A private per-job JSON file contains
that token and signed frame URLs, following the existing `pg.env` service-user
file-permission model: spool directory mode 0700, credential file mode 0600,
matching service UID across hosts, no symlink files. Insecure permissions fail
closed. Only a random job ID, public summaries, and sanitized progress enter
Postgres; tokens and signed URLs never enter rows, command lines, units, or
logs. Workers do not read user settings or `muscat.db`. A worker refreshes an
expired URL with the same saved token using the documented
[`basename_exact` archive filter](https://developers.lco.global/#list-frames)
and checks the returned filename before downloading. Network/command exception
text is replaced with safe status messages. Terminal jobs lose their private
file; the control plane also removes abandoned submission files after one day.
Spool backups must receive the same protections as other credentials.

**Registration, resume, and monitoring.** Downloads and funpack finish before
the job transitions to `pending` / `awaiting_ingest`. A control-plane thread
claims registration separately, with one registration active across the queue,
so a long scan does not block the normal reconciliation loop. Scanning and
`ingest_date` can be replayed after a control-plane restart. Completed frame
files are skipped on a retried attempt, including when the initial submission
requested overwrite; partial attempt files never count as complete. Existing
unpacked files are reused. Cancellation fences new operations/publication and
leaves completed products in place. `lco_monitor` retains its submit/poll API
and dedicated admission bucket while handing off the original user's token;
it waits through pending/running/cancelling states and accounts for terminal
frame failures in its existing bounded retry policy. Monitor registration stays
on ut2. Completion hooks remain best-effort, claimed once in the durable row.

**Read-only host verification, 2026-11-05.** `id`, `readlink`, `stat`, `test -w`,
and `findmnt` showed UID 1003 / GID 1000 on ut2–ut7. `/data` is ut3's
`/raid_ut3/data` locally and the same ut3 NFS export mounted at
`/mnt_ut3/raid_ut3/data` on the other hosts. `/data/MuSCAT3` is group-writable
and writable to this service identity on all workers. The shared configuration
parent `/ut2/jerome/.config/muscatdb` is visible on all workers. No production
file writes, real downloads, unit changes, or catalog mutations were performed.
These checks do not prove write/rename/fsync behavior, permissions in every
existing night directory, funpack availability on each host, or NFS behavior
during a host/network failure. Verify those with a small staging download and
worker restart/cancellation before promotion. Provision the private spool and
development root, apply the matching web environment, and start the archive
units through the normal deployment procedure; old workers do not claim this
new job kind. On rollback, drain/cancel durable archive jobs before removing
their units; keep their credential spool until jobs are terminal.

**Production rollout, 2026-11-10.** Staging cannot exercise this path (its
control plane is SQLite, and the fleet serves one profile at a time), so the
checks ran as a canary on production.

- Limiter access from the workers: `pg_hba.conf` on ut2 gained one line per
  archive host, `host muscatdb_lco_limits muscatdb <ip>/32 scram-sha-256`, for
  ut3 (157.82.46.17), ut4 (.46.41), ut5 (.29.73), ut6 (.29.74) and ut7 (.46.82)
  (backup `pg_hba.conf.bak-20261110b`, then `systemctl reload postgresql@18-main`).
  No `ufw` change: the refusal was `no pg_hba.conf entry`, so 5432 was reachable.
  The ut5/ut6 lines can go once nothing there needs the limiter.
- `funpack`: ut3 and ut5 have `/usr/local/bin/funpack`; ut4, ut6 and ut7 had it
  only in a conda env, which the worker unit's PATH does not include, so every
  frame there would have failed with "funpack is not installed". Installed
  `libcfitsio-bin` (`/usr/bin/funpack`; cfitsio 4.0.0 on 22.04, 4.6.3 on ut7's 26.04).
- Spool `/ut2/jerome/.config/muscatdb/archive-downloads-prod`, mode 0700; write,
  rename and delete checked from every worker as UID 1003.
- Production `.web-env` gained `MUSCAT_LCO_DOWNLOAD_SPOOL` (rendered by
  `workers.py web-env` but never copied in) and `MUSCAT_LCO_FLEET_DOWNLOADS=1`.
  `MUSCAT_LCO_DIR=/data` was already in `.env`. Units started with
  `workers.py --profile prod up`; ut5/ut6 archive units later stopped and disabled.

**Fleet download canary, 2026-11-10.** MuSCAT3 KEY2026B-001 frames from the night
of 261109 that were not on disk yet, so nothing was fetched that the 17:30
`lco-sync` would not fetch anyway. `auto_ingest` was off; the nightly scan
registers them. Local runs used the same `start_archive_download` path in a
process with the production environment (one local job at a time,
`MUSCAT_LCO_ARCHIVE_DOWNLOAD_WORKERS=1`, 8 transfers per job); fleet jobs run 4
transfers per job and unpack while later frames transfer.

| Run | Frames | Local (ut2) | Fleet |
|---|---|---|---|
| single job | 20 | 12.8 s | 9.6 s (ut3) |
| single job | 60 | 30.3 s, 30.8 s | 30.2 s (ut7), 27.3 s (ut7) |
| single job | 100 (~956 MB) | 49.5 s, 48.7 s, 46.5 s | 44.9 s (ut3), 102.6 s (ut6), 116.7 s (ut5) |
| two jobs submitted together | 2 × 75 | 78.1 s (second waits) | 50.3 s (ut7 + ut3 in parallel) |
| single job | 456 (4.37 GB) | | 302 s (ut4) |

- Fleet speed depends on the host. On ut5 and ut6 the transfers alone took 71 s for
  100 frames (41–50 s elsewhere), and unpacking still had 32–45 s to go after the
  last transfer (0.5 s on ut3, ut4, ut7). Load does not explain it (ut6 was at 13
  on 128 cores, ut7 at 97 on 64 and fast). Both are the 157.82.29.x hosts writing
  to ut3's export across subnets, and unpacking crosses that link twice. They no
  longer run the archive role. ut3, the NFS server, is fastest.
- One local job and one fleet job on a good host take about the same time. The
  fleet wins when downloads overlap, and keeps transfers out of the web process.
- A worker restart mid-download left the job claimed until its 300 s lease
  expired (354.6 s for 60 frames, 325.5 s for 80; completed frames were reused and
  no partial files were left). Fixed by the release on stop described above.
- Cancellation stopped within about 3.5 s and kept completed frames. Fleet jobs
  checkpoint at most every 10 s, so the reported results can lag the disk.
  `funpack_total` was written only after the last transfer, so a cancelled job
  showed "21/0"; it now travels with every progress save.
- NFS visibility on ut2: after a lookup of a file that did not exist yet, ut2
  answered "not found" for 29.2 s (three of three trials) once ut4 created it,
  while `os.listdir` saw it at once. ut2 mounts the export with NFS 4.2 and the
  default attribute caching. Registration is unaffected (`scan_date` lists
  directories). The archive page's "saved locally" flag stat'ed each frame and
  could show frames a worker had just written as missing; it now answers from one
  listing per night directory. Other code that tests a worker-written path by name
  on ut2 should list its directory instead. Mounting with `lookupcache=positive`
  on ut2 would remove the effect for everything, at the cost of more lookups.

### PostgreSQL control plane → **ut2**
- Always-on gateway co-located with the FastAPI web app (minimizes web↔DB latency).
- Lightweight; 44 GiB is ample.
- Bind to the LAN interface; grant workers a **least-privilege** role; firewall TCP 5432 to participating `muscat-ut*` hosts only (both subnets, 46.x ↔ 29.x).

### Photometry workers (`prose` env, high FITS I/O) → **ut6** (primary), **ut3** (secondary), **ut4** (trial/overflow)
- Large RAM + currently available (ut6 load 0.15, ut3 load 2.4); direct NFS access to raw data.
- Per-pipeline concurrency 1 for full reductions (each prose run already fans out internally via `SequenceParallel`).
- Promote ut4 only after a full-reduction smoke test and an availability burn-in.

### Transit-fit / TTV workers (`timer`/`harmonic`, CPU-heavy MCMC) → **ut6**, **ut3** (primary); **ut4**, **ut5/ut7** (capacity-gated)
- High core counts suit MCMC sampling.
- ut5 and ut7 are **currently saturated** by other users (load ~215–225); do not blind-schedule heavy work there.
- Prefer ut6/ut3; use ut4 for tests or moderate overflow; use ut5/ut7 only when live load permits. Apply `nice`/cgroup caps on shared hosts.

### Newly restored host guardrail
- **ut4** passed SSH, `/ut2` autofs, NTP, repo, DB, and science-env checks after returning online, but its uptime was only ~7 minutes at probe. Require a smoke test and stability window before production full-pipeline work.

---

## Operational risks & prerequisites

### 1. Concurrent job-state writes on a shared filesystem
**Risk:** SQLite's file-locking is unreliable over NFS; multiple workers writing the jobs table risk corruption / lost updates.
**§12 resolution:** the mutable **control plane moves to PostgreSQL** (`[cluster]`) — workers write job state transactionally to Postgres, never to SQLite over NFS. The catalog `muscat.db` stays SQLite but is derived, local to ut2, and read-only to workers. No single-writer callback is needed.

### 2. `OMP_NUM_THREADS=100` is set in the environment
**Risk:** makes `nproc` report 100 on a 28-thread machine; a worker oversubscribes ~100× if unset.
**Mitigation:** in each **worker systemd unit**, pin `OMP_NUM_THREADS` / `MKL_NUM_THREADS` / `OPENBLAS_NUM_THREADS` to the host's logical-core budget (e.g. `14` on ut2).

### 3. OS/Python heterogeneity
**Risk:** Ubuntu 22.04 (py3.10) vs 26.04 (py3.12–3.14) differ in glibc; a compiled venv is not portable across major OS versions.
**Mitigation (preferred):** run workers inside the NFS-shared conda envs (`prose`/`timer`/`harmonic`), known to work across ut2/ut3/ut6. Install `psycopg` into a dedicated shared conda env on `/ut2`. **Alternative:** containerize workers with OS-pinned images.

### 4. `uv` missing on workers
**Risk:** the web app uses `uv run`; workers don't have `uv`.
**Mitigation:** install `uv` per host, or run worker entrypoints via conda directly.

### 5. PostgreSQL reachability
**Risk:** firewall/segmentation may block TCP 5432 from workers to ut2.
**Mitigation:** verify ut2 accepts inbound 5432 from `157.82.46.x` and `157.82.29.x`; test `psql -h 157.82.46.83 -p 5432` from each worker; add firewall exceptions for `muscat-ut*` → ut2:5432.

### 6. Existing load on ut5 and ut7
**Risk:** both saturated (load ~215–225); heavy transit-fit work contends with other users.
**Mitigation:** load-aware routing (overflow to ut5/ut7 only when the ut6/ut3 primary is full); `nice`/cgroup caps.

### 7. ut4 recently restored
**Risk:** passed prerequisite checks, but post-restoration availability history is not yet established.
**Mitigation:** run one photometry test and one fit test at low concurrency; confirm logs, outputs, cancellation, and finalizing through the web UI; observe host + NFS stability before promotion.

### 8. Clock synchronization across hosts
**Risk:** worker **lease/heartbeat expiry** (§12) uses wall-clock time; skew between ut2 and workers can cause premature reclaims or confusing errors.
**Mitigation:** verify NTP on all hosts (`timedatectl status`); check drift (`chronyc tracking`); correct drift > 1 s before rollout.

---

## Next steps (tracks MUSCATDB-LITE §12 / port P2 & P9)

1. **Single-host (P2):** run one `muscatdb worker` on ut2 against the SQLite control plane; prove claim / lease / finalize / cancel across the web↔worker boundary.
2. **Multi-host (P9):** install PostgreSQL + `psycopg` (`[cluster]`) on ut2; set `MUSCAT_CONTROL_PLANE=postgres`; run the **unchanged** worker loop on ut6/ut3 as systemd units with core-pinned thread caps; register ut4 on a test queue first; capacity-gate ut5/ut7.
3. **Promote ut4** from test/overflow to regular work after burn-in.

---

## See also
- [MUSCATDB-LITE.md](MUSCATDB-LITE.md) §12 — distributed execution (durable work queue), the authoritative design.
- [CLAUDE.md](../CLAUDE.md) — project standards and environment setup.
- `/etc/hosts` (NIS/IP mapping) and `/etc/exports` (NFS rules) on ut2.
