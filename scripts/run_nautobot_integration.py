# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run the Nautobot provider's integration tests against a real Nautobot.

Nautobot is installed from PyPI into an interpreter of its own (it pins versions the
workspace does not share); give its ``nautobot-server`` command as
``--nautobot-server``. PostgreSQL and Redis come from the environment (CI service
containers, or the ones on a laptop).

The script writes a test-only configuration, empties the database (it drops the
``public`` schema), applies Nautobot's migrations from the start, creates a superuser and an API token, starts Nautobot's development server on a free loopback
port, waits until the API answers, runs the Nautobot tests in ``tests/integration/``
(the contract, and the large-data tests over ``NAUTOBOT_LARGE_DEVICES`` devices)
against it and stops the server, whatever the outcome. CI and
``task test:integration:nautobot`` both call it, so a run on a laptop is the run CI
does.

    uv run python scripts/run_nautobot_integration.py \\
        --nautobot-server ~/venvs/nautobot/bin/nautobot-server \\
        --empty-database nautobot_it

Database and Redis settings come from ``NAUTOBOT_DB_HOST``, ``NAUTOBOT_DB_PORT``,
``NAUTOBOT_DB_NAME``, ``NAUTOBOT_DB_USER``, ``NAUTOBOT_DB_PASSWORD``,
``NAUTOBOT_REDIS_HOST`` and ``NAUTOBOT_REDIS_PORT``, which Nautobot itself reads
(defaults: a local ``nautobot`` database, Redis on 6379). **The database is emptied**:
point it at one made for the tests, and name it with ``--empty-database``. The run
refuses to start unless that name is the database it would empty, so a laptop's own
Nautobot on the default names is never emptied by accident.

``--app nautobot_floor_plan`` (repeatable) enables an installed Nautobot app, so the
app-model discovery is tested against a real one; the app's package must be installed
in Nautobot's interpreter. The tests read the enabled apps from ``NAUTOBOT_APPS``.

Extra arguments after ``--`` go to pytest::

    uv run python scripts/run_nautobot_integration.py --nautobot-server ... -- -k delta
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Read by Nautobot at start. Everything else (database, Redis) comes from the
# NAUTOBOT_* variables Nautobot's own settings read. Test use only: the database is
# throwaway and the server listens on loopback for the length of one run.
CONFIGURATION = '''\
"""Nautobot configuration for the Hegemony inventory integration tests. Test use only."""

import os

from nautobot.core.settings import *  # noqa: F403

ALLOWED_HOSTS = ["*"]
SECRET_KEY = os.environ["NAUTOBOT_SECRET_KEY"]
INSTALLATION_METRICS_ENABLED = False
MAX_PAGE_SIZE = 1000
'''

# Code for ``nautobot-server shell`` goes in on standard input: on Nautobot 2.4 the
# command's own ``-c`` is read as the server's ``--config``.
#
# Run inside Nautobot: empty the database. The owner of a
# database owns its ``public`` schema (PostgreSQL 15 and later), so it may drop it.
DROP_SCHEMA = """
from django.db import connection

with connection.cursor() as cursor:
    cursor.execute("DROP SCHEMA public CASCADE")
    cursor.execute("CREATE SCHEMA public")
"""

# Run inside Nautobot (``nautobot-server shell``): make the API user and print its token.
MAKE_TOKEN = """
import json
from django.contrib.auth import get_user_model
from nautobot.users.models import Token

user = get_user_model().objects.create_superuser("hegemony-it", "it@example.com", "unused-password")
token = Token.objects.create(user=user, write_enabled=True)
print("HEGEMONY_TOKEN=" + json.dumps(token.key))
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _server(
    command: str, config: Path, env: dict[str, str], *args: str, stdin: str | None = None
) -> str:
    result = subprocess.run(
        [command, "--config", str(config), *args],
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # The output says why (a schema from a newer Nautobot, a missing setting);
        # without it the traceback names only the command.
        sys.stderr.write(result.stdout[-4000:] + result.stderr[-4000:])
        result.check_returncode()
    return result.stdout


def _wait_until_ready(url: str, token: str, server: subprocess.Popen, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    request = urllib.request.Request(
        f"{url}/api/status/",
        headers={"Authorization": f"Token {token}", "Accept": "application/json"},
    )
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError(f"Nautobot exited with status {server.returncode} before answering")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            last_error = exc
            time.sleep(1)
    raise RuntimeError(f"Nautobot did not answer within {timeout:.0f}s: {last_error}")


def main(argv: list[str]) -> int:
    pytest_args: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, pytest_args = argv[:split], argv[split + 1 :]
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--nautobot-server", required=True, help="the nautobot-server command to run"
    )
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds to wait for Nautobot")
    parser.add_argument(
        "--empty-database",
        required=True,
        metavar="NAME",
        help="the database the run may empty; must match NAUTOBOT_DB_NAME (default nautobot)",
    )
    parser.add_argument(
        "--app",
        action="append",
        default=[],
        metavar="PACKAGE",
        help="an installed Nautobot app to enable, e.g. nautobot_floor_plan (repeatable)",
    )
    args = parser.parse_args(argv)
    database = os.environ.get("NAUTOBOT_DB_NAME", "nautobot")
    if args.empty_database != database:
        parser.error(
            f"--empty-database {args.empty_database!r} does not match the database this run "
            f"would empty ({database!r}, from NAUTOBOT_DB_NAME); the run empties it"
        )

    command = args.nautobot_server
    with tempfile.TemporaryDirectory() as home:
        config = Path(home) / "nautobot_config.py"
        config.write_text(
            CONFIGURATION + f"PLUGINS = {[str(app) for app in args.app]!r}\n", encoding="utf-8"
        )
        env = {
            **os.environ,
            "NAUTOBOT_ROOT": home,
            "NAUTOBOT_SECRET_KEY": secrets.token_urlsafe(50),
            "PYTHONUNBUFFERED": "1",
        }

        # Not `flush`: Nautobot creates its built-in statuses, roles and the Global
        # namespace in data migrations, which a flush removes for good. The schema is
        # dropped instead and every migration applied to an empty one.
        print("Nautobot: emptying the database", flush=True)
        _server(command, config, env, "shell", stdin=DROP_SCHEMA)
        print("Nautobot: applying migrations (a few minutes)", flush=True)
        _server(command, config, env, "migrate", "--no-input")
        output = _server(command, config, env, "shell", stdin=MAKE_TOKEN)
        token_lines = [line for line in output.splitlines() if line.startswith("HEGEMONY_TOKEN=")]
        if not token_lines:
            raise RuntimeError("Nautobot did not print an API token")
        token = json.loads(token_lines[-1].removeprefix("HEGEMONY_TOKEN="))

        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryFile() as log:
            server = subprocess.Popen(
                [command, "--config", str(config), "runserver", "--noreload", f"127.0.0.1:{port}"],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                status = _wait_until_ready(url, token, server, args.timeout)
                version = str(status.get("nautobot-version", ""))
                print(f"Nautobot {version} answering at {url}", flush=True)
                test_env = {
                    **os.environ,
                    "NAUTOBOT_URL": url,
                    "NAUTOBOT_TOKEN": token,
                    "NAUTOBOT_VERSION": version,
                    "NAUTOBOT_APPS": ",".join(args.app),
                }
                return subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "tests/integration/test_nautobot_contract.py",
                        "tests/integration/test_nautobot_large.py",
                        "-m",
                        "integration",
                        "-v",
                        "--tb=short",
                        *pytest_args,
                    ],
                    cwd=ROOT,
                    env=test_env,
                ).returncode
            except BaseException:
                log.seek(0)
                sys.stderr.write(log.read().decode(errors="replace")[-20000:])
                raise
            finally:
                server.terminate()
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server.kill()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
