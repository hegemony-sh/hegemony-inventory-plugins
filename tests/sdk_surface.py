# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The SDK's public surface, written down so a change to it cannot go unnoticed.

Out-of-tree providers and the platform both program against ``hegemony_inventory_sdk``.
A renamed export, a dropped dataclass field or a changed enum value breaks them at run
time, long after this repository's own tests have passed. ``public_surface()`` describes
everything a caller can depend on; ``tests/fixtures/sdk_public_surface.json`` is the
version last reviewed, and ``tests/test_sdk_contract.py`` fails when the two differ.

After a deliberate change, rewrite the snapshot and review its diff::

    uv run python -m tests.sdk_surface --write
"""

from __future__ import annotations

import dataclasses
import enum
import inspect
import json
import pathlib
import re
import sys
import types
import typing
from typing import Any

from pydantic import BaseModel

import hegemony_inventory_sdk as sdk

SNAPSHOT = pathlib.Path(__file__).parent / "fixtures" / "sdk_public_surface.json"


def _signature(func: Any) -> str:
    return str(inspect.signature(func))


_PUBLIC_DUNDERS = {"__init__", "__call__"}


def _public_methods(cls: type) -> dict[str, str]:
    """Hand-written methods and properties a caller can reach, with their signatures."""
    methods: dict[str, str] = {}
    for name, member in vars(cls).items():
        if name.startswith("_") and name not in _PUBLIC_DUNDERS:
            continue
        if isinstance(member, property):
            getter = member.fget
            methods[name] = "property" + (f" -> {_signature(getter)}" if getter else "")
            continue
        if isinstance(member, staticmethod | classmethod):
            member = member.__func__
        if inspect.isfunction(member):
            methods[name] = _signature(member)
    return methods


def _json_value(value: Any) -> Any:
    """``value`` if it survives a JSON round trip unchanged, else ``None``."""
    try:
        return json.loads(json.dumps(value, sort_keys=True)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _describe_class(cls: type) -> dict[str, Any]:
    if issubclass(cls, enum.Enum):
        return {"kind": "enum", "members": {m.name: m.value for m in cls}}
    if dataclasses.is_dataclass(cls):
        # A list, not a mapping: field order is the positional constructor's order,
        # and swapping two fields breaks every caller that passes them by position.
        return {
            "kind": "dataclass",
            "fields": [
                {
                    "name": f.name,
                    "type": str(f.type),
                    "required": f.default is dataclasses.MISSING
                    and f.default_factory is dataclasses.MISSING,
                    "kw_only": bool(f.kw_only),
                }
                for f in dataclasses.fields(cls)
            ],
            # The generated __init__ repeats the fields; only hand-written methods count.
            "methods": {k: v for k, v in _public_methods(cls).items() if k != "__init__"},
        }
    if issubclass(cls, BaseModel):
        # The whole validation schema, nested models and constraints included: what a
        # model accepts is its contract, not only its top-level field names.
        return {"kind": "pydantic", "schema": cls.model_json_schema()}
    if getattr(cls, "_is_protocol", False):
        return {
            "kind": "protocol",
            "runtime_checkable": getattr(cls, "_is_runtime_protocol", False),
            "attributes": sorted(typing.get_type_hints(cls, include_extras=False)),
            # typing supplies a Protocol's __init__, and its shape varies by Python.
            "methods": {k: v for k, v in _public_methods(cls).items() if k != "__init__"},
        }
    description: dict[str, Any] = {
        "kind": "class",
        "bases": [base.__name__ for base in cls.__bases__],
        "methods": _public_methods(cls),
    }
    if inspect.isabstract(cls):
        description["abstract_methods"] = sorted(cls.__abstractmethods__)
        description["attributes"] = sorted(cls.__annotations__)
    return description


def _describe(value: Any) -> Any:
    if inspect.isclass(value):
        return _describe_class(value)
    if inspect.isfunction(value):
        return {"kind": "function", "signature": _signature(value)}
    if isinstance(value, str | int | float | bool):
        return {"kind": "constant", "value": value}
    if isinstance(value, frozenset | set | tuple | list):
        return {"kind": "constant", "value": sorted(str(item) for item in value)}
    if isinstance(value, dict):
        # Data (a JSON schema) is recorded whole; a table of callables (the transform
        # registry) by its keys, which are what callers name.
        data = _json_value(value)
        if data is not None:
            return {"kind": "mapping", "value": data}
        return {"kind": "mapping", "keys": sorted(str(key) for key in value)}
    if isinstance(value, re.Pattern):
        return {"kind": "pattern", "value": value.pattern}
    if isinstance(value, types.GenericAlias) or typing.get_origin(value) is not None:
        return {"kind": "alias", "value": repr(value)}
    return {"kind": type(value).__name__}


def public_surface() -> dict[str, Any]:
    """Everything ``hegemony_inventory_sdk`` exports, described for comparison."""
    exports = sorted(name for name in sdk.__all__ if name != "__version__")
    return {
        "sdk_abi_version": sdk.SDK_ABI_VERSION,
        "exports": {name: _describe(getattr(sdk, name)) for name in exports},
    }


def render(surface: dict[str, Any]) -> str:
    return json.dumps(surface, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    text = render(public_surface())
    if "--write" in argv:
        SNAPSHOT.write_text(text, encoding="utf-8")
        print(f"wrote {SNAPSHOT}")
        return 0
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
