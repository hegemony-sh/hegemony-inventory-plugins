# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run the Infrahub provider's integration tests against a real Infrahub.

Infrahub runs from its container image with Neo4j, RabbitMQ, Redis and its task
manager beside it, as ``tests/integration/infrahub-compose.yml`` (derived from
Infrahub's own compose file) describes; Docker with the compose plugin must be
available. The script makes a fresh admin token, agent token and secret key, starts
the stack as a compose project of its own, waits until Infrahub answers with the admin
token, runs the Infrahub tests in ``tests/integration/`` against it (the shared
contract and the large-data tests; ``INFRAHUB_LARGE_DEVICES`` sizes the latter), and
removes the project with its volumes, whatever the outcome. CI and
``task test:integration:infrahub`` both call it, so a run on a laptop is the run CI
does.

    uv run python scripts/run_infrahub_integration.py \\
        --infrahub-image registry.opsmill.io/opsmill/infrahub:1.12.5

The images of the services beside Infrahub come from the compose file's defaults, or
from ``RABBITMQ_IMAGE``, ``REDIS_IMAGE``, ``NEO4J_IMAGE`` and ``POSTGRES_IMAGE`` when
those are set (a registry mirror, say). Nothing here touches an Infrahub the run did not
start.

Extra arguments after ``--`` go to pytest::

    uv run python scripts/run_infrahub_integration.py --infrahub-image ... -- -k delta
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "tests" / "integration" / "infrahub-compose.yml"
DEFAULT_IMAGE = "registry.opsmill.io/opsmill/infrahub:1.12.5"


def _free_port() -> int:
    """A loopback port nothing listens on now; compose cannot pick one and report it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _compose(project: str, env: dict[str, str], *args: str, check: bool = True) -> int:
    command = ["docker", "compose", "-p", project, "-f", str(COMPOSE_FILE), *args]
    code = subprocess.run(command, env=env, check=False).returncode
    if check and code:
        raise RuntimeError(f"docker compose {args[0]} failed with exit code {code}")
    return code


def _version(url: str, token: str) -> str | None:
    """Infrahub's version once it answers an authenticated request, else ``None``."""
    request = urllib.request.Request(f"{url}/api/info", headers={"X-INFRAHUB-KEY": token})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.load(response)
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, ValueError):
        return None
    version = body.get("version") if isinstance(body, dict) else None
    return str(version) if version else None


def _wait(url: str, token: str, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        version = _version(url, token)
        if version:
            return version
        time.sleep(3)
    raise RuntimeError(f"Infrahub was not ready within {timeout:.0f}s")


def main(argv: list[str]) -> int:
    pytest_args: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, pytest_args = argv[:split], argv[split + 1 :]
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--infrahub-image",
        default=os.environ.get("INFRAHUB_IMAGE", DEFAULT_IMAGE),
        help=f"Infrahub image (INFRAHUB_IMAGE); default {DEFAULT_IMAGE}",
    )
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds to wait for Infrahub")
    parser.add_argument("--keep", action="store_true", help="leave the stack running afterwards")
    parser.add_argument(
        "--project-prefix",
        default=os.environ.get("INFRAHUB_IT_PROJECT_PREFIX", "hegemony-infrahub"),
        help="prefix of the compose project's name (INFRAHUB_IT_PROJECT_PREFIX)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("INFRAHUB_IT_PORT", "0")),
        help="loopback port to publish Infrahub on (INFRAHUB_IT_PORT); 0 picks a free one",
    )
    args = parser.parse_args(argv)

    project = f"{args.project_prefix}-{secrets.token_hex(4)}"
    port = args.port or _free_port()
    url = f"http://127.0.0.1:{port}"
    # Infrahub takes any string as the initial admin token; a UUID is what it issues.
    token = str(uuid.uuid4())
    env = {
        **os.environ,
        "INFRAHUB_IMAGE": args.infrahub_image,
        "INFRAHUB_PORT": str(port),
        "INFRAHUB_INITIAL_ADMIN_TOKEN": token,
        "INFRAHUB_INITIAL_AGENT_TOKEN": str(uuid.uuid4()),
        "INFRAHUB_SECURITY_SECRET_KEY": secrets.token_hex(32),
    }
    code = 1
    try:
        print(f"Infrahub: starting {args.infrahub_image} as project {project}", flush=True)
        _compose(project, env, "up", "-d", "--quiet-pull")
        version = _wait(url, token, args.timeout)
        print(f"Infrahub {version} answering at {url}", flush=True)
        test_env = {
            **os.environ,
            "INFRAHUB_URL": url,
            "INFRAHUB_TOKEN": token,
            "INFRAHUB_VERSION": version,
        }
        code = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/integration/test_infrahub_contract.py",
                "tests/integration/test_infrahub_large.py",
                "-m",
                "integration",
                "-v",
                "--tb=short",
                *pytest_args,
            ],
            cwd=ROOT,
            env=test_env,
        ).returncode
        if code:
            _compose(project, env, "logs", "--tail", "200", "infrahub-server", check=False)
    except BaseException:
        _compose(project, env, "logs", "--tail", "200", check=False)
        raise
    finally:
        if args.keep:
            print(f"Infrahub: left running as compose project {project} at {url}", flush=True)
            left = 0
        else:
            left = _compose(
                project, env, "down", "--volumes", "--remove-orphans", "--timeout", "10",
                check=False,
            )  # fmt: skip
            if left:
                sys.stderr.write(f"Infrahub: docker compose did not remove project {project}\n")
    # A test or setup failure stays the reason; a clean run that leaves Docker
    # resources behind fails too.
    return code or (1 if left else 0)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
