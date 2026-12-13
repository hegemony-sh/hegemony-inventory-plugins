# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Contract tests for the inventory SDK and the plugins' registration.

The SDK is what out-of-tree providers and the platform agree on. These tests fail
when its public surface changes without a reviewed snapshot, when it starts importing
something heavy, and when a shipped plugin's ``register`` hands the platform something
it would refuse.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from importlib.metadata import entry_points
from typing import Any

import pytest
from pydantic import BaseModel

import hegemony_inventory_sdk as sdk
from tests import sdk_surface
from tests.inventory_fakes import FakePlatformServices

ENTRY_POINT_GROUP = "hegemony.inventory_plugins"

# A configuration each shipped provider type accepts, so its factory can be called.
MINIMAL_CONFIG: dict[str, dict[str, Any]] = {
    "git": {"git_repo_id": "00000000-0000-4000-8000-000000000000", "path": "inventory"},
    "netbox": {
        "url": "https://netbox.example",
        "token_ref": "{{ secret('vault://inventory/netbox/token') }}",
    },
    "nautobot": {
        "url": "https://nautobot.example",
        "token_ref": "{{ secret('vault://inventory/nautobot/token') }}",
    },
    "glpi": {
        "url": "https://glpi.example",
        "token_ref": "{{ secret('vault://inventory/glpi/user-token') }}",
    },
    "jira": {
        "url": "https://jira.example",
        "username": "inventory@example.com",
        "api_token_ref": "{{ secret('vault://inventory/jira/api-token') }}",
    },
    "servicenow": {
        "url": "https://servicenow.example",
        "username": "inventory",
        "secret_ref": "{{ secret('vault://inventory/servicenow/password') }}",
    },
    "infrahub": {
        "url": "https://infrahub.example",
        "token_ref": "{{ secret('vault://inventory/infrahub/token') }}",
    },
}


def _diff(old: Any, new: Any, path: str = "") -> list[str]:
    if isinstance(old, dict) and isinstance(new, dict):
        lines: list[str] = []
        for key in sorted(old.keys() | new.keys()):
            where = f"{path}.{key}" if path else str(key)
            if key not in new:
                lines.append(f"removed  {where}")
            elif key not in old:
                lines.append(f"added    {where}")
            else:
                lines.extend(_diff(old[key], new[key], where))
        return lines
    return [] if old == new else [f"changed  {path}: {old!r} -> {new!r}"]


def test_public_surface_matches_snapshot():
    """A change to the SDK's public surface must be deliberate.

    On failure: if the change is intended, rewrite the snapshot with
    ``uv run python -m tests.sdk_surface --write`` and commit it with the change. A
    removed or changed entry breaks existing providers: release it as a breaking
    change (``feat!``), and bump ``SDK_ABI_VERSION`` if it changes what ``register``
    receives or calls.
    """
    snapshot = json.loads(sdk_surface.SNAPSHOT.read_text(encoding="utf-8"))
    differences = _diff(snapshot, sdk_surface.public_surface())
    assert not differences, "SDK public surface changed:\n" + "\n".join(differences)


def test_every_export_is_importable():
    for name in sdk.__all__:
        assert hasattr(sdk, name), name


def test_abi_version_is_a_positive_int():
    assert isinstance(sdk.SDK_ABI_VERSION, int)
    assert sdk.SDK_ABI_VERSION >= 1


def test_sdk_imports_nothing_heavy():
    """Importing the SDK must not pull FastAPI, SQLAlchemy, Temporal, httpx or the platform."""
    code = (
        "import sys, hegemony_inventory_sdk\n"
        "heavy = {'fastapi', 'sqlalchemy', 'temporalio', 'httpx', 'yaml', 'apps', 'packages'}\n"
        "leaked = heavy & set(sys.modules)\n"
        "assert not leaked, leaked\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_registry_is_runtime_checkable_protocol():
    assert isinstance(_RecordingRegistry(), sdk.InventoryPluginRegistry)


def test_fake_platform_services_satisfy_the_protocol():
    """The unit tests' fake must stay a faithful PlatformServices."""
    assert isinstance(FakePlatformServices(), sdk.PlatformServices)


# --- Plugin registration -------------------------------------------------------------


class _RecordingRegistry:
    """What the platform's registry receives, recorded and checked as it would be."""

    def __init__(self, api_version: int = sdk.SDK_ABI_VERSION) -> None:
        self.api_version = api_version
        self.provider_types: list[dict[str, Any]] = []
        self.object_types: list[sdk.ObjectTypeSpec] = []

    def register_provider_type(self, **kwargs: Any) -> None:
        # Bind against the SDK's own signature, so a misspelt or retired keyword fails
        # here as it would on the platform.
        signature = inspect.signature(sdk.InventoryPluginRegistry.register_provider_type)
        bound = signature.bind(self, **kwargs)
        bound.apply_defaults()
        self.provider_types.append({k: v for k, v in bound.arguments.items() if k != "self"})

    def register_object_type(self, spec: sdk.ObjectTypeSpec) -> None:
        self.object_types.append(spec)


def _plugins() -> list[Any]:
    found = sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda ep: ep.name)
    return [pytest.param(ep, id=ep.name) for ep in found]


def test_every_shipped_plugin_is_an_entry_point():
    names = {ep.name for ep in entry_points(group=ENTRY_POINT_GROUP)}
    assert set(MINIMAL_CONFIG) <= names


@pytest.mark.parametrize("entry_point", _plugins())
def test_plugin_registers_what_the_platform_accepts(entry_point):
    registry = _RecordingRegistry()
    entry_point.load()(registry)

    assert len(registry.provider_types) == 1
    registration = registry.provider_types[0]
    provider_type = registration["provider_type"]
    assert provider_type == entry_point.name
    assert registration["display_name"].strip()
    assert registration["description"].strip()

    capabilities = registration["capabilities"]
    assert capabilities
    assert set(capabilities) <= {c.value for c in sdk.Capability}
    assert sdk.Capability.READ.value in capabilities

    registered_types = {spec.id for spec in registry.object_types}
    for spec_id in registered_types:
        sdk.validate_object_type_id(spec_id)
    assert len(registered_types) == len(registry.object_types), "object type registered twice"
    builtin_types = {r.value for r in sdk.ResourceType}
    for resource in registration["supported_resources"]:
        assert resource in builtin_types or resource in registered_types, resource

    config_model = registration.get("config_model")
    if config_model is not None:
        assert issubclass(config_model, BaseModel)
        config_model.model_validate(
            {**(registration.get("default_config") or {}), **MINIMAL_CONFIG[provider_type]}
        )

    provider = registration["factory"](
        provider_id=f"{provider_type}:contract",
        config=MINIMAL_CONFIG[provider_type],
        services=FakePlatformServices(
            provider_id=f"{provider_type}:contract", provider_type=provider_type
        ),
    )
    assert isinstance(provider, sdk.InventoryProvider)
    assert provider.id == f"{provider_type}:contract"
    assert provider.provider_type == provider_type
    assert {c.value for c in provider.capabilities} == set(capabilities)


@pytest.mark.parametrize("entry_point", _plugins())
def test_plugin_refuses_a_different_abi(entry_point):
    registry = _RecordingRegistry(api_version=sdk.SDK_ABI_VERSION + 1)
    with pytest.raises(RuntimeError, match="ABI"):
        entry_point.load()(registry)
    assert registry.provider_types == []
    assert registry.object_types == []
