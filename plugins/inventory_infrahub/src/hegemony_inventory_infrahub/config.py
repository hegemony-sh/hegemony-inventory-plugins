# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Infrahub inventory provider config schema."""

from __future__ import annotations

import ast
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from hegemony_inventory_sdk import MaintenanceState

from .naming import KIND

# The device statuses of Infrahub's demo schema (active, provisioning, maintenance,
# drained) and of its schema library (active, reserved, provisioning, maintenance,
# deprecated). Anything unlisted, or a device with no status, stays active. Compared
# in lower case. Override per provider.
DEFAULT_STATUS_MAP = {
    "maintenance": "maintenance",
    "drained": "maintenance",
    "provisioning": "maintenance",
    "reserved": "disabled",
    "deprecated": "disabled",
}

#: The ``field_map`` keys an operator may set: credential-reference and access-flag
#: attribute names on the device kind.
FIELD_MAP_KEYS = frozenset(
    {
        "access_config.ssh.username_ref",
        "access_config.ssh.password_ref",
        "access_config.enable.password_ref",
        "access_config.ssh.private_key_ref",
        "access_config.ssh.allow_legacy_ssh",
    }
)

#: A family id as discovery spells it: ``infrahub.<namespace>.<name>``.
FAMILY_ID = re.compile(r"^infrahub\.[a-z0-9][a-z0-9_]*\.[a-z0-9][a-z0-9_]*$")

#: An attribute or relationship name, as Infrahub allows one.
#: Infrahub's own rule for a name, though it also asks for three characters at least.
_NAME = re.compile(r"^[a-z0-9_]{1,64}$")

#: A branch name: what Infrahub accepts, less anything that could leave the path.
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,249}$")


def _kind(value: str) -> str:
    text = str(value).strip()
    if not KIND.match(text):
        raise ValueError(
            f"{text!r} is not an Infrahub kind (a namespace and a name, e.g. InfraDevice)"
        )
    return text


def _kinds(value: list[str]) -> list[str]:
    kinds: list[str] = []
    for item in value:
        kind = _kind(item)
        if kind not in kinds:
            kinds.append(kind)
    return kinds


def _name(value: str | None) -> str | None:
    """An attribute or relationship name, or ``None`` for an empty one."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    if not _NAME.match(text):
        raise ValueError(
            f"{text!r} is not an Infrahub attribute or relationship name "
            "(lower case letters, digits and _)"
        )
    return text


class InfrahubKinds(BaseModel):
    """Which node kinds become families."""

    model_config = ConfigDict(extra="forbid")

    include: list[str] = Field(
        default_factory=list,
        max_length=500,
        description=(
            'Kinds to read, e.g. ["InfraDevice", "LocationSite"]. Empty: every node '
            "kind in a namespace users can edit, which leaves out Infrahub's own (Core, "
            "Builtin, Internal, Lineage, Profile, Template). A kind listed here, or named "
            "by a device or site binding, is read whatever its namespace."
        ),
    )
    exclude: list[str] = Field(
        default_factory=list,
        max_length=500,
        description="Kinds never read, even when included or bound.",
    )

    @field_validator("include", "exclude")
    @classmethod
    def validate_kinds(cls, value: list[str]) -> list[str]:
        return _kinds(value)


class InfrahubDeviceBinding(BaseModel):
    """Which kind becomes the platform's devices, and which attributes fill them.

    A name is an attribute or a relationship of that kind. A relationship to one peer is
    stored as the peer's display label, so ``primary_address`` reads ``192.0.2.10/24``
    and ``platform`` reads the platform's name.
    """

    model_config = ConfigDict(extra="forbid")

    kinds: list[str] = Field(
        default_factory=lambda: ["InfraDevice", "DcimDevice"],
        max_length=16,
        description=(
            "Kinds tried in order; the first one discovered becomes devices. The "
            "defaults are the device kinds of Infrahub's demo schema (InfraDevice) and "
            "schema library (DcimDevice). Empty: no devices are projected."
        ),
    )
    management_address: str | None = Field(
        "primary_address",
        description="Attribute or relationship holding the address Hegemony connects to.",
    )
    management_address_fallbacks: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="Attributes tried in order when the management address is empty.",
    )
    hostname: str | None = Field(None, description="Attribute holding the DNS name.")
    site: str | None = Field(
        "site",
        description=(
            "Relationship pointing at the device's site. The schema library calls it location."
        ),
    )
    status: str | None = Field("status", description="Status attribute.")
    platform: str | None = Field("platform", description="Platform attribute or relationship.")
    serial: str | None = Field("serial_number", description="Serial number attribute.")
    role: str | None = Field("role", description="Copied into the role tag.")

    @field_validator("kinds")
    @classmethod
    def validate_kinds(cls, value: list[str]) -> list[str]:
        return _kinds(value)

    @field_validator(
        "management_address", "hostname", "site", "status", "platform", "serial", "role"
    )
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return _name(value)

    @field_validator("management_address_fallbacks")
    @classmethod
    def validate_fallbacks(cls, value: list[str]) -> list[str]:
        return [name for item in value if (name := _name(item))]


class InfrahubSiteBinding(BaseModel):
    """A kind whose objects become sites."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., description="e.g. LocationSite.")
    parent: str | None = Field(
        "parent",
        description=(
            "Relationship pointing at the parent site, for the site tree. A hierarchical "
            "kind has one called parent. The parent's kind must be bound too."
        ),
    )
    address: str | None = Field(None, description="Address attribute.")

    @field_validator("kind")
    @classmethod
    def validate_kind(cls, value: str) -> str:
        return _kind(value)

    @field_validator("parent", "address")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return _name(value)


def _default_sites() -> list[InfrahubSiteBinding]:
    """The location tree of Infrahub's demo schema: continent, country, site."""
    return [
        InfrahubSiteBinding(kind="LocationContinent"),
        InfrahubSiteBinding(kind="LocationCountry"),
        InfrahubSiteBinding(kind="LocationSite", address="address"),
    ]


def _secret_reference(value: str, name: str) -> str:
    """Accept only a secret(), env() or file() reference, never a literal token."""
    value = value.strip()
    if not value:
        raise ValueError(f"{name} is required")
    if "://" in value and not value.startswith("{{"):
        scheme, _, path = value.partition("://")
        if (
            scheme.replace("_", "").replace("-", "").isalnum()
            and path
            and not any(c.isspace() for c in value)
        ):
            value = "{{ secret(" + repr(value) + ") }}"
    if not (value.startswith("{{") and value.endswith("}}")):
        raise ValueError(f"{name} must be a secret(), env(), or file() reference")
    try:
        expression = ast.parse(value[2:-2].strip(), mode="eval").body
    except SyntaxError as exc:
        raise ValueError(f"{name} must be a valid secret reference") from exc
    if not (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Name)
        and expression.func.id in {"secret", "env", "file"}
        and len(expression.args) == 1
        and isinstance(expression.args[0], ast.Constant)
        and isinstance(expression.args[0].value, str)
        and expression.args[0].value.strip()
        and not expression.keywords
    ):
        raise ValueError(f"{name} must be a secret(), env(), or file() reference")
    return value


class InfrahubProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl = Field(..., description="The Infrahub server, e.g. https://infrahub.example.")
    token_ref: str = Field(
        ...,
        description=(
            "Reference to a stored secret holding an Infrahub API token, e.g. "
            "{{ secret('vault://infrahub/api-token') }}. It is sent as X-INFRAHUB-KEY. "
            "The provider sees what that account may read."
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    allow_insecure_auth: bool = Field(
        False,
        description="Allow sending the token over plain http://. Leave off.",
    )
    branch: str = Field(
        "main",
        description="The Infrahub branch to read. Every read and the schema come from it.",
    )
    kinds: InfrahubKinds = Field(default_factory=InfrahubKinds)
    device: InfrahubDeviceBinding = Field(default_factory=InfrahubDeviceBinding)
    sites: list[InfrahubSiteBinding] = Field(
        default_factory=_default_sites,
        max_length=16,
        description=(
            "Kinds whose objects become sites. The defaults are the demo schema's "
            "continent, country and site; a default kind the schema lacks is skipped."
        ),
    )
    verify_tls: bool = True
    status_map: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_STATUS_MAP),
        description=(
            "Maps a device status (compared in lower case) to a maintenance state: "
            "active, maintenance or disabled. Statuses left out stay active."
        ),
    )
    field_map: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Attribute names on the device kind holding credential references, and the "
            "name of a boolean attribute that allows legacy SSH for a device."
        ),
    )
    default_access_config: dict[str, Any] = Field(default_factory=dict)
    public_url: HttpUrl | None = Field(
        default=None,
        description="Browser-accessible Infrahub URL for source links; defaults to url.",
    )
    page_size: int = Field(
        100, ge=1, le=1000, description="Number of Infrahub objects requested per page."
    )
    delta_grace_seconds: int = Field(
        300,
        ge=0,
        le=86_400,
        description=(
            "How far behind the recorded marker a delta read starts, in seconds. A delta "
            "read asks for objects updated after the newest time the previous pass saw; "
            "an object saved in a transaction that committed after that pass can carry "
            "an older time. The window re-reads the tail of the previous pass to catch it."
        ),
    )
    timeout_seconds: float = Field(30.0, gt=0, le=300)
    max_response_bytes: int = Field(
        64 * 1024 * 1024,
        ge=64 * 1024,
        le=512 * 1024 * 1024,
        description=(
            "Largest response body this provider will read, in bytes. The schema of an "
            "empty Infrahub is about half a megabyte. A body that reaches the limit is "
            "abandoned unparsed."
        ),
    )

    @field_validator("token_ref")
    @classmethod
    def token_ref_required(cls, value: str) -> str:
        return _secret_reference(value, "token_ref")

    @field_validator("branch")
    @classmethod
    def validate_branch(cls, value: str) -> str:
        text = str(value).strip()
        parts = text.split("/")
        if (
            not _BRANCH.match(text)
            or text.endswith(("/", "."))
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise ValueError(f"{text!r} is not a branch name this provider can read")
        return text

    @field_validator("status_map")
    @classmethod
    def validate_status_map(cls, value: dict[str, str]) -> dict[str, str]:
        """Normalize to lower case and reject states the platform does not model."""
        allowed = {state.value for state in MaintenanceState}
        normalized: dict[str, str] = {}
        for status, state in value.items():
            status_key = str(status).strip().lower()
            state_value = str(state).strip().lower()
            if not status_key or not state_value:
                continue
            if state_value not in allowed:
                raise ValueError(
                    f"status_map['{status_key}'] must be one of {sorted(allowed)}, "
                    f"got '{state_value}'"
                )
            normalized[status_key] = state_value
        return normalized

    @field_validator("field_map")
    @classmethod
    def validate_field_map(cls, value: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for key, name in value.items():
            stripped_key, stripped_name = str(key).strip(), str(name).strip()
            if not stripped_key or not stripped_name:
                continue
            if stripped_key not in FIELD_MAP_KEYS:
                raise ValueError(f"field_map has unknown key: {stripped_key}")
            normalized[stripped_key] = str(_name(stripped_name))
        return normalized

    @model_validator(mode="after")
    def check_transport(self) -> InfrahubProviderConfig:
        if self.url.scheme != "https" and not self.allow_insecure_auth:
            raise ValueError("url must be https://, or set allow_insecure_auth")
        return self

    @property
    def sites_configured(self) -> bool:
        """Whether the operator named the site kinds, rather than taking the defaults."""
        return "sites" in self.model_fields_set

    def safe_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
