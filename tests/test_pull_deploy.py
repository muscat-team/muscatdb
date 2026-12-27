"""Functional tests for deploy/pull-deploy.sh (issue #131).

Exercises the actual script against a local bare git repo standing in for
`origin`, with stub `uv`/`tmux` binaries on PATH -- not string assertions
against the script text, since the thing worth verifying is behavior: the
no-op path, the deploy-and-relaunch path, that the mid-script re-exec really
reads the post-reset script (not stale bytes), that a failure reaches the
configured Slack webhook and still exits non-zero, that a relaunch which
never becomes healthy is caught instead of trusting tmux's exit status, and
that such a failure does not get recorded as a successful deploy -- the next
poll must retry rather than silently no-op forever.
"""

import contextlib
import http.server
import os
import socket
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "pull-deploy.sh"


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _head_sha(repo) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def _write_stub(path: Path, marker: Path, body: str = "") -> None:
    path.write_text(f'#!/usr/bin/env bash\necho "$@" >> "{marker}"\n{body}')
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _free_port() -> int:
    """A port nothing is listening on yet, for the caller to bind or to pass
    to the script expecting nothing will answer there."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port_num = sock.getsockname()[1]
    sock.close()
    return port_num


@contextlib.contextmanager
def _healthy_server(status=200):
    """A minimal HTTP server standing in for uvicorn's real /healthz -- bound
    for the duration of the `with` block so the script's health-check curl
    gets a real 200 back."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.end_headers()

        def log_message(self, *_a):
            pass

    port_num = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port_num), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port_num
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.fixture
def deploy_env(tmp_path):
    """Bare 'origin' repo, a 'seed' clone to push new commits from, and a
    'checkout' clone with pull-deploy.sh installed under deploy/ -- mirroring
    the real layout where the script lives inside the checkout it deploys.
    """
    origin = tmp_path / "origin.git"
    _git("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)

    seed = tmp_path / "seed"
    _git("clone", str(origin), str(seed), cwd=tmp_path)
    _git("config", "user.email", "t@example.com", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "app.txt").write_text("v1\n")
    _git("add", "app.txt", cwd=seed)
    _git("commit", "-m", "v1", cwd=seed)
    _git("push", "origin", "main", cwd=seed)

    checkout = tmp_path / "checkout"
    _git("clone", str(origin), str(checkout), cwd=tmp_path)
    _git("config", "user.email", "t@example.com", cwd=checkout)
    _git("config", "user.name", "t", cwd=checkout)

    (checkout / "deploy").mkdir()
    script_dst = checkout / "deploy" / "pull-deploy.sh"
    script_dst.write_text(SCRIPT.read_text())
    script_dst.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv_marker = tmp_path / "uv-calls.log"
    tmux_marker = tmp_path / "tmux-calls.log"
    _write_stub(bin_dir / "uv", uv_marker)
    # No session exists yet in this test environment, same as the real first
    # deploy to a fresh checkout: every call that needs one fails, so the
    # relaunch goes through new-session, which succeeds.
    _write_stub(
        bin_dir / "tmux", tmux_marker,
        body='case "$1" in respawn-pane|has-session|list-windows) exit 1;; esac\n',
    )

    return {
        "origin": origin,
        "seed": seed,
        "checkout": checkout,
        "bin_dir": bin_dir,
        "uv_marker": uv_marker,
        "tmux_marker": tmux_marker,
        # A nonexistent path so every test is isolated from whatever webhook
        # file the host it runs on actually has installed (see issue #162) --
        # tests that want a present or unreadable webhook file override this
        # via env_extra.
        "default_env": {"SLACK_WEBHOOK_FILE": str(tmp_path / "no-such-slack-webhook")},
    }


def _run(env, branch="main", session="test-session", port="9999", env_extra=None):
    full_env = dict(os.environ)
    full_env["PATH"] = f"{env['bin_dir']}:{full_env['PATH']}"
    full_env["UV_BIN"] = str(env["bin_dir"] / "uv")
    # Keep the health-check poll short so tests stay fast; a real deploy
    # leaves the 30s/2s production defaults (see PULL_DEPLOY_HEALTH_*_S in
    # the script) untouched.
    full_env["PULL_DEPLOY_HEALTH_TIMEOUT_S"] = "2"
    full_env["PULL_DEPLOY_HEALTH_INTERVAL_S"] = "0.2"
    full_env.update(env["default_env"])
    if env_extra:
        full_env.update(env_extra)
    return subprocess.run(
        ["bash", str(env["checkout"] / "deploy" / "pull-deploy.sh"), branch, session, port],
        cwd=env["checkout"],
        env=full_env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_noop_when_local_matches_remote(deploy_env):
    with _healthy_server() as port:
        result = _run(deploy_env, port=str(port))

    assert result.returncode == 0
    assert not deploy_env["uv_marker"].exists()
    assert not deploy_env["tmux_marker"].exists()


def test_deploys_and_relaunches_on_new_remote_commit(deploy_env):
    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    with _healthy_server() as port_num:
        result = _run(deploy_env, session="test-session", port=str(port_num))

    assert result.returncode == 0, result.stderr
    assert (deploy_env["checkout"] / "app.txt").read_text() == "v2\n"
    assert deploy_env["uv_marker"].exists()
    # --extra cluster: a bare `sync --dev` strips psycopg, which the workers need.
    assert "sync --dev --extra cluster" in deploy_env["uv_marker"].read_text()
    tmux_calls = deploy_env["tmux_marker"].read_text()
    assert "test-session" in tmux_calls
    assert str(port_num) in tmux_calls
    # Both the failed respawn-pane attempt and the new-session fallback ran.
    assert tmux_calls.count("test-session") >= 2
    # The marker only advances past a deploy the health check actually
    # verified -- see the failed-health-check tests below for the other side
    # of this.
    marker_file = deploy_env["checkout"] / "logs" / "pull-deploy-last-good-sha"
    assert marker_file.read_text().strip() == _head_sha(deploy_env["checkout"])


def test_reexec_reads_the_just_updated_script_not_stale_bytes(deploy_env):
    """The mid-script re-exec must run the post-reset file.

    If a stale (pre-reset) copy of the script kept running instead, this
    marker -- only present in the commit pushed below -- would never appear.
    """
    updated = SCRIPT.read_text().replace(
        "deployed $BRANCH at",
        "REEXEC_MARKER deployed $BRANCH at",
    )
    assert "REEXEC_MARKER" in updated
    (deploy_env["seed"] / "deploy").mkdir()
    updated_script = deploy_env["seed"] / "deploy" / "pull-deploy.sh"
    updated_script.write_text(updated)
    # git tracks the executable bit as of `git add` time -- without this, the
    # committed mode would be non-executable and `git reset --hard` would
    # strip +x from the checkout's copy, which is the exact real-world
    # failure mode this test exists to catch (the direct execve() in `exec
    # "$0"` needs +x; `bash script.sh` doesn't, so only the re-exec path
    # would break).
    updated_script.chmod(0o755)
    _git("add", "deploy/pull-deploy.sh", cwd=deploy_env["seed"])
    _git("commit", "-m", "update script", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    with _healthy_server() as port_num:
        result = _run(deploy_env, port=str(port_num))

    assert result.returncode == 0, result.stderr
    assert "REEXEC_MARKER" in result.stdout


def test_failure_reports_to_slack_webhook_and_exits_nonzero(deploy_env, tmp_path):
    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    (deploy_env["bin_dir"] / "uv").write_text("#!/usr/bin/env bash\nexit 3\n")

    received = []
    received_event = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            received.append(self.rfile.read(length))
            self.send_response(200)
            self.end_headers()
            received_event.set()

        def log_message(self, *_a):
            pass

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port_num = sock.getsockname()[1]
    sock.close()
    server = http.server.HTTPServer(("127.0.0.1", port_num), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        webhook_file = tmp_path / "slack-webhook-url"
        webhook_file.write_text(f"http://127.0.0.1:{port_num}/hook")

        result = _run(deploy_env, env_extra={"SLACK_WEBHOOK_FILE": str(webhook_file)})

        assert result.returncode == 3
        assert "FAILED" in result.stderr
        assert received_event.wait(timeout=5)
        assert b"pull-deploy failed" in received[0]
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_missing_webhook_file_still_fails_loudly_not_silently(deploy_env, tmp_path):
    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])
    (deploy_env["bin_dir"] / "uv").write_text("#!/usr/bin/env bash\nexit 3\n")

    result = _run(
        deploy_env,
        env_extra={"SLACK_WEBHOOK_FILE": str(tmp_path / "does-not-exist")},
    )

    assert result.returncode == 3
    assert "FAILED" in result.stderr


def test_health_check_failure_after_relaunch_alerts_and_exits_nonzero(deploy_env):
    """tmux reporting success only means the pane accepted keystrokes, not
    that the process inside it is running -- verified by hand against a real
    tmux session given a nonexistent command (exit 0, pane shows "command not
    found"). A relaunch that never becomes healthy must fail loudly instead.
    """
    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    # Nothing is listening on this port -- uv and tmux both "succeed", but
    # the health check must never see a response.
    result = _run(deploy_env, session="test-session", port=str(_free_port()))

    assert result.returncode != 0
    assert "health check failed" in result.stderr
    assert "FAILED" in result.stderr
    # The deploy really did run up through the relaunch -- this isn't failing
    # for some earlier, unrelated reason.
    assert deploy_env["uv_marker"].exists()
    assert deploy_env["tmux_marker"].exists()


def test_relaunch_prefers_respawn_pane_over_new_session_when_session_exists(deploy_env):
    """Regression for a real staging outage: the old relaunch sent Ctrl-C
    then a launch line via two `tmux send-keys` calls. When the pane's sole
    process is the previously deployed uvicorn (not a wrapping shell), the
    Ctrl-C kills the pane itself -- and tmux still reports success for a
    further send-keys to that now-dead pane, without running anything, so
    the `|| new-session` fallback never fired. Confirmed against a real tmux
    session on the host: three consecutive cron ticks all "relaunched"
    successfully while the pane stayed dead and every health check failed.

    respawn-pane -k must be tried first and, when the session already
    exists, must be the call that actually relaunches -- never falling
    through to new-session just because a session happens to be present.
    """
    tmux_marker = deploy_env["tmux_marker"]
    stub = deploy_env["bin_dir"] / "tmux"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$@" >> "{tmux_marker}"\n'
        'if [ "$1" = "list-windows" ]; then echo "@1 web"; exit 0; fi\n'
        'if [ "$1" = "respawn-pane" ]; then exit 0; fi\n'
        'if [ "$1" = "new-session" ]; then\n'
        '  echo "new-session must not run when respawn-pane already succeeded" >&2\n'
        "  exit 1\n"
        "fi\n"
    )
    stub.chmod(0o755)

    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    with _healthy_server() as port_num:
        result = _run(deploy_env, session="test-session", port=str(port_num))

    assert result.returncode == 0, result.stderr
    tmux_calls = tmux_marker.read_text()
    assert "respawn-pane" in tmux_calls
    assert "-k" in tmux_calls
    assert "new-session" not in tmux_calls


def test_relaunch_goes_through_serve_nginx_not_bare_uvicorn(deploy_env):
    """Regression for #135: a bare `uvicorn` launch skipped
    `_prepare_nginx_auth()`, so a missing or unreadable proxy secret started
    cleanly, passed /healthz, and then 401'd every request with no hint why.
    `muscat-db serve --nginx --port <port>` runs that check at launch, where
    the failure is one unambiguous line, and the deploy health check catches it.
    """
    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    with _healthy_server() as port_num:
        result = _run(deploy_env, session="test-session", port=str(port_num))

    assert result.returncode == 0, result.stderr
    tmux_calls = deploy_env["tmux_marker"].read_text()
    assert f"run muscat-db serve --nginx --port {port_num}" in tmux_calls
    assert "uvicorn" not in tmux_calls


def test_failed_health_check_does_not_advance_marker_so_next_poll_retries(deploy_env):
    """The composite bug from review: gating the "up to date" decision on
    HEAD instead of on a verified deploy means `git reset --hard` already
    made HEAD match the remote before the health check can even run, so a
    failed relaunch would otherwise be indistinguishable from a successful
    one on the next poll -- forever, with no further alert. The marker file
    must stay behind until a deploy is actually verified healthy, so the very
    next poll retries instead of silently no-op'ing.
    """
    old_head = _head_sha(deploy_env["checkout"])
    marker_file = deploy_env["checkout"] / "logs" / "pull-deploy-last-good-sha"

    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    # Run 1: the existing listener accepts connections but fails /healthz.
    marker_file.parent.mkdir(exist_ok=True)
    marker_file.write_text(old_head + "\n")
    with _healthy_server(status=503) as port:
        result1 = _run(deploy_env, session="test-session", port=str(port))
    assert result1.returncode != 0

    assert marker_file.exists()
    assert marker_file.read_text().strip() == old_head, (
        "a failed health check must not advance the marker past the last "
        "verified-good deploy"
    )
    assert (deploy_env["checkout"] / "app.txt").read_text() == "v2\n", (
        "git reset --hard already put the new commit on disk even though "
        "the deploy is not yet considered successful"
    )

    # Run 2 (the next cron tick): nothing new was pushed, but the marker
    # still shows the pre-deploy commit, so this must retry -- not no-op.
    with _healthy_server() as port_num:
        result2 = _run(deploy_env, session="test-session", port=str(port_num))

    assert result2.returncode == 0, result2.stderr
    uv_calls = deploy_env["uv_marker"].read_text().splitlines()
    assert len(uv_calls) == 2, "the retry must actually re-run uv sync, not skip it"
    assert marker_file.read_text().strip() == _head_sha(deploy_env["checkout"])


def test_launch_sources_optional_web_env_file_at_launch_time(deploy_env, tmp_path):
    """The relaunched pane must pick up the per-checkout env file (queue-only
    web app, control plane) -- and must not fail when the file is absent."""
    web_env = tmp_path / "web-env"
    (deploy_env["seed"] / "app.txt").write_text("v2\n")
    _git("add", "app.txt", cwd=deploy_env["seed"])
    _git("commit", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])

    with _healthy_server() as port_num:
        result = _run(
            deploy_env,
            port=str(port_num),
            env_extra={"PULL_DEPLOY_WEB_ENV_FILE": str(web_env)},
        )

    assert result.returncode == 0, result.stderr
    launch = deploy_env["tmux_marker"].read_text()
    # Guarded: a missing file is skipped rather than aborting the launch.
    assert f"[ ! -f '{web_env}' ] || . '{web_env}'" in launch


@pytest.fixture
def recovery_env(deploy_env, tmp_path):
    """A verified checkout with no listener and an unreachable origin, driven
    through a private real tmux server so pane and window state is genuine."""
    import shutil
    import sys
    import uuid

    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("tmux is required for the recovery integration test")
    checkout = deploy_env["checkout"]
    (checkout / "logs").mkdir(exist_ok=True)
    marker = checkout / "logs/pull-deploy-last-good-sha"
    marker.write_text(_head_sha(checkout) + "\n")
    _git("remote", "set-url", "origin", str(tmp_path / "unavailable"), cwd=checkout)
    socket_name = "recover-" + uuid.uuid4().hex
    _write_stub(deploy_env["bin_dir"] / "tmux", deploy_env["tmux_marker"],
                f'exec "{tmux}" -L "{socket_name}" -f /dev/null "$@"\n')
    (checkout / ".web-env").write_text("export INSTANCE=staging\n")
    bindir = checkout / ".venv/bin"
    bindir.mkdir(parents=True)
    python = bindir / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    (checkout / ".env").write_text("MUSCAT_DB_PATH=staging.db\n")

    def real_tmux(*args):
        return subprocess.run([tmux, "-L", socket_name, "-f", "/dev/null", *args],
                              capture_output=True, text=True)

    yield {**deploy_env, "port": str(_free_port()), "bindir": bindir, "tmux": real_tmux}
    real_tmux("kill-server")


def _install_fake_server(recovery_env):
    (recovery_env["checkout"] / "staging.db").write_bytes(b"mounted")
    server = recovery_env["bindir"] / "muscat-db"
    server.write_text(
        "#!/usr/bin/env python3\n"
        "import http.server, os, sys\n"
        "assert os.environ['INSTANCE'] == 'staging'\n"
        "assert sys.argv[1:4] == ['serve', '--nginx', '--port']\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        " def do_GET(self):\n"
        "  self.send_response(200 if self.path == '/healthz' else 404)\n"
        "  self.end_headers()\n"
        "  self.wfile.write(str(os.getpid()).encode())\n"
        "http.server.HTTPServer(('127.0.0.1', int(sys.argv[4])), Handler).serve_forever()\n"
    )
    server.chmod(0o755)


def test_recovers_verified_checkout_offline(recovery_env):
    deploy_env, port = recovery_env, recovery_env["port"]
    # On the first boot poll the required database mount is still absent.
    missing = _run(deploy_env, port=port)
    assert missing.returncode != 0
    assert "Recovery database is missing" in missing.stderr
    assert not deploy_env["tmux_marker"].exists()
    _install_fake_server(recovery_env)
    result = _run(deploy_env, port=port)
    assert result.returncode == 0, result.stderr
    calls = deploy_env["tmux_marker"].read_text()
    assert "new-session" in calls
    assert not deploy_env["uv_marker"].exists()
    # A healthy listener survives the next poll even if origin is offline.
    assert _run(deploy_env, port=port).returncode != 0
    assert deploy_env["tmux_marker"].read_text() == calls


def test_recovery_keeps_live_panes_in_an_existing_session(recovery_env):
    """After the app's pane exits, the session can survive with someone's shell
    in another pane. Recovery must start the app beside it, not kill it."""
    _install_fake_server(recovery_env)
    recovery_env["tmux"]("new-session", "-d", "-s", "test-session", "sleep 300")
    result = _run(recovery_env, port=recovery_env["port"])
    assert result.returncode == 0, result.stderr
    panes = recovery_env["tmux"]("list-panes", "-s", "-t", "test-session",
                                 "-F", "#{pane_current_command}").stdout.split()
    assert "sleep" in panes
    assert len(panes) == 2


def _answering_pid(port):
    import urllib.request

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
        return response.read().decode()


def _publish_release(recovery_env):
    """Bring origin back with a new commit, and let `uv run` start the app."""
    _git("remote", "set-url", "origin", str(recovery_env["origin"]), cwd=recovery_env["checkout"])
    _git("commit", "--allow-empty", "-m", "v2", cwd=recovery_env["seed"])
    _git("push", "origin", "main", cwd=recovery_env["seed"])
    _write_stub(recovery_env["bin_dir"] / "uv", recovery_env["uv_marker"],
                f'if [ "$1" = run ]; then shift; exec "{recovery_env["bindir"]}/$@"; fi\n')
    return _head_sha(recovery_env["seed"])


def test_deploy_after_recovery_replaces_the_app_and_keeps_other_panes(recovery_env):
    """Recovery starts the app in a window beside someone's pane. The next
    deploy must replace that app, not the other pane: otherwise the old app
    keeps the port, the new one cannot bind, and the old process passes the
    health check for the new commit."""
    _install_fake_server(recovery_env)
    port = recovery_env["port"]
    recovery_env["tmux"]("new-session", "-d", "-s", "test-session", "sleep 300")
    assert _run(recovery_env, port=port).returncode == 0
    recovered = _answering_pid(port)

    release = _publish_release(recovery_env)
    result = _run(recovery_env, port=port)
    assert result.returncode == 0, result.stderr
    assert _answering_pid(port) != recovered
    panes = recovery_env["tmux"]("list-panes", "-s", "-t", "test-session",
                                 "-F", "#{pane_current_command}").stdout.split()
    assert "sleep" in panes
    marker = recovery_env["checkout"] / "logs/pull-deploy-last-good-sha"
    assert marker.read_text().strip() == release


def _start_unnamed_app_beside(recovery_env, other_window):
    """A session from before the app had a named window: the app in window 0
    (named `uv`, as on the host), and another window (a dev server, a shell) left current."""
    port = recovery_env["port"]
    tmux = recovery_env["tmux"]
    tmux("new-session", "-d", "-s", "test-session", "-n", "uv",
         f"cd '{recovery_env['checkout']}' && INSTANCE=staging "
         f"'{recovery_env['bindir']}/muscat-db' serve --nginx --port {port}")
    tmux("new-window", "-t", "test-session:", "-n", other_window, "sleep 300")
    for _ in range(50):
        try:
            return _answering_pid(port)
        except OSError:
            time.sleep(0.1)
    pytest.fail("the pre-existing app never answered")


def _assert_refused_without_touching_windows(recovery_env, result, old, windows):
    assert result.returncode != 0
    assert "tmux rename-window" in result.stderr
    assert _answering_pid(recovery_env["port"]) == old
    names = recovery_env["tmux"]("list-windows", "-t", "test-session",
                                 "-F", "#{window_name}").stdout.splitlines()
    assert names == windows
    marker = recovery_env["checkout"] / "logs/pull-deploy-last-good-sha"
    assert marker.read_text().strip() != _head_sha(recovery_env["seed"])


def test_deploy_refuses_a_session_without_a_web_window(recovery_env):
    """Without a `web` window the deploy cannot know which window holds the
    app. Replacing the current one killed a dev server left current, the new
    app could not bind, and the old app passed the health check for the new
    commit. Refuse and name the fix instead."""
    _install_fake_server(recovery_env)
    old = _start_unnamed_app_beside(recovery_env, "web8888")
    _publish_release(recovery_env)
    result = _run(recovery_env, port=recovery_env["port"])
    _assert_refused_without_touching_windows(recovery_env, result, old,
                                             ["uv", "web8888"])


def test_app_window_name_must_match_exactly(recovery_env):
    """A window named `web dev` is not the app's window."""
    _install_fake_server(recovery_env)
    old = _start_unnamed_app_beside(recovery_env, "web dev")
    _publish_release(recovery_env)
    result = _run(recovery_env, port=recovery_env["port"])
    _assert_refused_without_touching_windows(recovery_env, result, old,
                                             ["uv", "web dev"])


def test_recovery_does_not_leak_guard_variables_into_tmux(recovery_env):
    """A tmux server started by the poll must not carry the lock and re-exec
    guards, or a manual run from inside it would skip the lock and the gate."""
    _install_fake_server(recovery_env)
    assert _run(recovery_env, port=recovery_env["port"]).returncode == 0
    env = recovery_env["tmux"]("show-environment", "-g").stdout
    assert "PULL_DEPLOY_LOCKED=" not in env
    assert "PULL_DEPLOY_REEXECED=" not in env


def test_stalled_remote_fails_instead_of_holding_the_lock(deploy_env):
    """A hung git network call would hold the lock indefinitely, and every
    later poll, including local recovery, would exit 0 without a word."""
    real_git = subprocess.run(["bash", "-c", "command -v git"], capture_output=True,
                              text=True, check=True).stdout.strip()
    stub = deploy_env["bin_dir"] / "git"
    stub.write_text(
        '#!/usr/bin/env bash\n'
        'case "$1" in ls-remote|fetch) exec sleep 60;; esac\n'
        f'exec "{real_git}" "$@"\n'
    )
    stub.chmod(0o755)
    _git("commit", "--allow-empty", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])
    with _healthy_server() as port:
        result = _run(deploy_env, port=str(port),
                      env_extra={"PULL_DEPLOY_GIT_TIMEOUT_S": "1"})
    assert result.returncode != 0
    assert "FAILED" in result.stderr


def test_stalled_uv_sync_fails_instead_of_holding_the_lock(deploy_env):
    """A hung `uv sync` would hold the lock as a hung git call would, and every
    later poll, including local recovery, would exit 0 without a word."""
    _write_stub(deploy_env["bin_dir"] / "uv", deploy_env["uv_marker"],
                body='if [ "$1" = sync ]; then exec sleep 60; fi\n')
    _git("commit", "--allow-empty", "-m", "v2", cwd=deploy_env["seed"])
    _git("push", "origin", "main", cwd=deploy_env["seed"])
    with _healthy_server() as port:
        result = _run(deploy_env, port=str(port),
                      env_extra={"PULL_DEPLOY_UV_TIMEOUT_S": "1"})
    assert result.returncode != 0
    assert "FAILED" in result.stderr
    marker = deploy_env["checkout"] / "logs/pull-deploy-last-good-sha"
    assert marker.read_text().strip() != _head_sha(deploy_env["seed"])


def test_busy_listener_survives_poll(deploy_env):
    checkout = deploy_env["checkout"]
    (checkout / "logs").mkdir()
    (checkout / "logs/pull-deploy-last-good-sha").write_text(_head_sha(checkout))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()  # TCP works, but no HTTP request is ever answered.
        result = _run(deploy_env, port=str(listener.getsockname()[1]))
    assert result.returncode == 0, result.stderr
    assert not deploy_env["tmux_marker"].exists()


def test_overlapping_poll_skips_checkout(deploy_env):
    import fcntl

    logs = deploy_env["checkout"] / "logs"
    logs.mkdir()
    (logs / "pull-deploy-last-good-sha").write_text(_head_sha(deploy_env["checkout"]))
    with (logs / "pull-deploy.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert _run(deploy_env, port=str(_free_port())).returncode == 0
    assert not deploy_env["tmux_marker"].exists()


def test_failed_recovery_alerts_once_and_clears_when_healthy(deploy_env, tmp_path):
    logs = deploy_env["checkout"] / "logs"
    logs.mkdir()
    (logs / "pull-deploy-last-good-sha").write_text(_head_sha(deploy_env["checkout"]))
    hook = tmp_path / "webhook"
    hook.write_text("https://example.invalid/hook")
    calls = tmp_path / "posts"
    stub = deploy_env["bin_dir"] / "curl"
    stub.write_text(
        '#!/bin/sh\ncase "$*" in *example.invalid*) echo "$*" >> '
        f'"{calls}"; exit 0;; esac\nexec /usr/bin/curl "$@"\n'
    )
    stub.chmod(0o755)
    env = {"SLACK_WEBHOOK_FILE": str(hook)}
    port = str(_free_port())
    for _ in range(2):
        assert _run(deploy_env, port=port, env_extra=env).returncode != 0
    assert len(calls.read_text().splitlines()) == 1
    with _healthy_server() as healthy_port:
        for _ in range(2):
            assert _run(deploy_env, port=str(healthy_port), env_extra=env).returncode == 0
    assert len(calls.read_text().splitlines()) == 2
