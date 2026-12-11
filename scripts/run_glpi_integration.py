# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run the GLPI provider's integration tests against a real GLPI.

GLPI runs from its official container image, with MariaDB beside it, on a Docker
network made for the run; Docker must be available. The script starts both, waits
until GLPI has installed itself into the empty database, turns on its REST API, gives
the ``glpi`` user an API token and adds an API client with an app token, runs the GLPI
tests in ``tests/integration/`` against it, and removes both containers and the
network, whatever the outcome. CI and ``task test:integration:glpi`` both call it, so a
run on a laptop is the run CI does.

    uv run python scripts/run_glpi_integration.py --glpi-image ghcr.io/glpi-project/glpi:11.0.14

GLPI stores both tokens encrypted with its own key, which only exists inside the
container, so they are encrypted there with GLPI's own ``GLPIKey`` class and written
to the database with MariaDB's client. Nothing here touches a GLPI or a database the
run did not start.

Extra arguments after ``--`` go to pytest::

    uv run python scripts/run_glpi_integration.py --glpi-image ... -- -k filters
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

#: Test use only: a throwaway database on a network that lives for one run.
DB_PASSWORD = "glpi-integration"

# Run inside the GLPI container: print each argument encrypted with GLPI's key, the way
# GLPI stores API tokens. GLPI 11 and 12 load GLPIKey through Composer; GLPI 10 through
# its own autoloader.
ENCRYPT_PHP = """<?php
chdir('/var/www/glpi');
require 'vendor/autoload.php';
if (!class_exists('GLPIKey')) {
    define('GLPI_ROOT', '/var/www/glpi');
    require_once 'inc/based_config.php';
    require_once 'inc/autoload.function.php';
}
if (!defined('GLPI_CONFIG_DIR')) {
    define('GLPI_CONFIG_DIR', getenv('GLPI_CONFIG_DIR') ?: '/var/glpi/config');
}
$key = new GLPIKey();
foreach (array_slice($argv, 1) as $value) {
    echo $key->encrypt($value), "\\n";
}
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _docker(*args: str, check: bool = True, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, text=True, check=False
    )
    if check and result.returncode != 0:
        sys.stderr.write(result.stdout[-4000:] + result.stderr[-4000:])
        result.check_returncode()
    return result.stdout


def _wait(what: str, check, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(2)
    raise RuntimeError(f"{what} was not ready within {timeout:.0f}s")


def _database_up(db: str) -> bool:
    probe = ["exec", db, "mariadb-admin", "ping", "-uroot", f"-p{DB_PASSWORD}", "--silent"]
    return subprocess.run(["docker", *probe], capture_output=True).returncode == 0


def _api_answers(url: str) -> bool:
    """GLPI has installed itself once its API answers, even to refuse: it starts off."""
    try:
        with urllib.request.urlopen(f"{url}/apirest.php/", timeout=5) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
        return False
    try:
        return isinstance(json.loads(body), list | dict)
    except ValueError:
        return False


def _init_session(url: str, user_token: str, app_token: str) -> None:
    request = urllib.request.Request(
        f"{url}/apirest.php/initSession",
        headers={"Authorization": f"user_token {user_token}", "App-Token": app_token},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        if "session_token" not in json.load(response):
            raise RuntimeError("GLPI opened no session with the seeded tokens")


def _enable_api(glpi: str, db: str, user_token: str, app_token: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".php", delete=False) as script:
        script.write(ENCRYPT_PHP)
    # Readable by the container's own user: a temporary file starts readable by us alone.
    os.chmod(script.name, 0o644)
    try:
        _docker("cp", script.name, f"{glpi}:/tmp/hegemony-encrypt.php")
    finally:
        os.unlink(script.name)
    encrypted = _docker(
        "exec", glpi, "php", "/tmp/hegemony-encrypt.php", user_token, app_token
    ).split()
    if len(encrypted) != 2:
        raise RuntimeError("GLPI did not encrypt the tokens")
    user_secret, app_secret = encrypted
    # The values are hex and base64: nothing in them needs quoting beyond the quotes.
    sql = f"""
UPDATE glpi_configs SET value='1' WHERE context='core' AND name='enable_api';
UPDATE glpi_configs SET value='1'
  WHERE context='core' AND name='enable_api_login_external_token';
UPDATE glpi_users SET api_token='{user_secret}' WHERE name='glpi';
INSERT INTO glpi_apiclients (entities_id, is_recursive, name, is_active, app_token, dolog_method)
  VALUES (0, 1, 'hegemony-integration', 1, '{app_secret}', 0);
"""
    _docker("exec", "-i", db, "mariadb", "-uroot", f"-p{DB_PASSWORD}", "glpi", stdin=sql)


def main(argv: list[str]) -> int:
    pytest_args: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, pytest_args = argv[:split], argv[split + 1 :]
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--glpi-image", required=True, help="e.g. ghcr.io/glpi-project/glpi:11.0.14"
    )
    parser.add_argument("--mariadb-image", default="mariadb:11.4", help="MariaDB image")
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds to wait for GLPI")
    parser.add_argument(
        "--keep", action="store_true", help="leave the containers running afterwards"
    )
    args = parser.parse_args(argv)

    run = secrets.token_hex(4)
    network, db, glpi = (
        f"hegemony-glpi-it-{run}",
        f"hegemony-glpi-db-{run}",
        f"hegemony-glpi-{run}",
    )
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    user_token = secrets.token_hex(20)
    app_token = secrets.token_hex(20)
    _docker("network", "create", network)
    try:
        print(f"GLPI: starting MariaDB ({args.mariadb_image})", flush=True)
        _docker(
            "run", "-d", "--name", db, "--network", network,
            "-e", f"MARIADB_ROOT_PASSWORD={DB_PASSWORD}",
            "-e", "MARIADB_DATABASE=glpi",
            "-e", "MARIADB_USER=glpi",
            "-e", f"MARIADB_PASSWORD={DB_PASSWORD}",
            args.mariadb_image,
        )  # fmt: skip
        _wait("MariaDB", lambda: _database_up(db), 120)
        print(f"GLPI: starting {args.glpi_image}; it installs itself (a few minutes)", flush=True)
        _docker(
            "run", "-d", "--name", glpi, "--network", network,
            "-p", f"127.0.0.1:{port}:80",
            "-e", f"GLPI_DB_HOST={db}",
            "-e", "GLPI_DB_PORT=3306",
            "-e", "GLPI_DB_NAME=glpi",
            "-e", "GLPI_DB_USER=glpi",
            "-e", f"GLPI_DB_PASSWORD={DB_PASSWORD}",
            args.glpi_image,
        )  # fmt: skip
        _wait("GLPI", lambda: _api_answers(url), args.timeout)
        _enable_api(glpi, db, user_token, app_token)
        _init_session(url, user_token, app_token)
        version = args.glpi_image.rpartition(":")[2]
        print(f"GLPI {version} answering at {url}", flush=True)
        test_env = {
            **os.environ,
            "GLPI_URL": url,
            "GLPI_USER_TOKEN": user_token,
            "GLPI_APP_TOKEN": app_token,
            "GLPI_VERSION": version,
        }
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/integration/test_glpi_contract.py",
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
        logs = subprocess.run(
            ["docker", "logs", "--tail", "200", glpi], capture_output=True, text=True, check=False
        )
        sys.stderr.write(logs.stdout + logs.stderr)
        raise
    finally:
        if args.keep:
            print(f"GLPI: left running: {glpi}, {db} on network {network}", flush=True)
        else:
            _docker("rm", "-f", glpi, db, check=False)
            _docker("network", "rm", network, check=False)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
