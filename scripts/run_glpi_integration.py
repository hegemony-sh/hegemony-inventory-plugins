# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run the GLPI provider's integration tests against a real GLPI.

GLPI runs from its official container image, with MariaDB beside it, on a Docker
network made for the run; Docker must be available. The script starts both, waits
until GLPI has installed itself into the empty database, turns on its REST API, gives
the ``glpi`` user an API token and adds an API client with an app token, runs the GLPI
tests in ``tests/integration/`` against it (the shared contract and the large-data
tests; ``GLPI_LARGE_DEVICES`` sizes the latter), and removes both containers and the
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

# Run inside the GLPI container: print each line of stdin encrypted with GLPI's key, the
# way GLPI stores API tokens. Stdin, not arguments: a process listing shows arguments. GLPI 11 and 12 load GLPIKey through Composer; GLPI 10 through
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
foreach (file('php://stdin', FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) as $value) {
    echo $key->encrypt($value), "\\n";
}
"""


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
    """Open a session with the seeded tokens, then close it again."""
    request = urllib.request.Request(
        f"{url}/apirest.php/initSession",
        headers={"Authorization": f"user_token {user_token}", "App-Token": app_token},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        session_token = json.load(response).get("session_token")
    if not isinstance(session_token, str) or not session_token:
        raise RuntimeError("GLPI opened no session with the seeded tokens")
    close = urllib.request.Request(
        f"{url}/apirest.php/killSession",
        headers={"Session-Token": session_token, "App-Token": app_token},
    )
    with urllib.request.urlopen(close, timeout=10):
        pass


def _published_url(glpi: str) -> str:
    """Where Docker published GLPI's port 80 on the loopback address."""
    published = _docker("port", glpi, "80/tcp").split()
    for address in published:
        host, _, port = address.rpartition(":")
        if host == "127.0.0.1" and port.isdigit():
            return f"http://127.0.0.1:{port}"
    raise RuntimeError(f"Docker published no loopback port for GLPI: {published}")


def _remove(containers: tuple[str, ...], network: str) -> list[str]:
    """Remove the containers, their anonymous volumes and the network; name what is left.

    Both removals are tried whatever the first does; something never created counts
    as removed.
    """
    _docker("rm", "-fv", *containers, check=False)
    _docker("network", "rm", network, check=False)
    left = [
        name
        for name in containers
        if subprocess.run(["docker", "container", "inspect", name], capture_output=True).returncode
        == 0
    ]
    if (
        subprocess.run(["docker", "network", "inspect", network], capture_output=True).returncode
        == 0
    ):
        left.append(network)
    return left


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
        "exec", "-i", glpi, "php", "/tmp/hegemony-encrypt.php", stdin=f"{user_token}\n{app_token}\n"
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


def _set_timezone(glpi: str, zone: str) -> None:
    """Make PHP's default zone, which GLPI writes its dates in, ``zone``; reload Apache."""
    if not zone.replace("/", "").replace("_", "").replace("-", "").isalnum():
        raise ValueError(f"not a time zone name: {zone!r}")
    _docker(
        "exec", "-u", "root", glpi, "sh", "-c",
        f"echo 'date.timezone = {zone}' > /usr/local/etc/php/conf.d/zz-hegemony-tz.ini"
        " && apachectl -k graceful",
    )  # fmt: skip
    print(f"GLPI: running in time zone {zone}", flush=True)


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
    parser.add_argument(
        "--php-timezone",
        default=os.environ.get("GLPI_IT_TIMEZONE", ""),
        help=(
            "time zone GLPI runs in, e.g. Asia/Kathmandu (GLPI_IT_TIMEZONE); GLPI then "
            "writes every date_mod in it. Empty keeps the image's UTC"
        ),
    )
    parser.add_argument(
        "--name-prefix",
        default=os.environ.get("GLPI_IT_NAME_PREFIX", "hegemony-glpi"),
        help="prefix of the containers' and the network's names (GLPI_IT_NAME_PREFIX)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("GLPI_IT_PORT", "0")),
        help="loopback port to publish GLPI on (GLPI_IT_PORT); 0 lets Docker pick one",
    )
    args = parser.parse_args(argv)

    run = secrets.token_hex(4)
    prefix = args.name_prefix
    network, db, glpi = (f"{prefix}-it-{run}", f"{prefix}-db-{run}", f"{prefix}-{run}")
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
            # Docker picks the free port unless one is asked for, so none can be taken
            # in between.
            "-p", f"127.0.0.1:{args.port or ''}:80",
            "-e", f"GLPI_DB_HOST={db}",
            "-e", "GLPI_DB_PORT=3306",
            "-e", "GLPI_DB_NAME=glpi",
            "-e", "GLPI_DB_USER=glpi",
            "-e", f"GLPI_DB_PASSWORD={DB_PASSWORD}",
            args.glpi_image,
        )  # fmt: skip
        url = _published_url(glpi)
        _wait("GLPI", lambda: _api_answers(url), args.timeout)
        if args.php_timezone:
            _set_timezone(glpi, args.php_timezone)
            _wait("GLPI", lambda: _api_answers(url), 60)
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
        code = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/integration/test_glpi_contract.py",
                "tests/integration/test_glpi_large.py",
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
            left = []
        else:
            left = _remove((glpi, db), network)
            if left:
                sys.stderr.write(f"GLPI: Docker did not remove {', '.join(left)}\n")
    # A test or setup failure stays the reason; a clean run that leaves Docker
    # resources behind fails too.
    return code or (1 if left else 0)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
