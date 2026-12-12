# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Nautobot inventory provider config schema."""

from __future__ import annotations

import ast
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from hegemony_inventory_sdk import MaintenanceState

# Nautobot's default device statuses -> the platform's MaintenanceState. Nautobot
# statuses are records with a free-form name, so keys are compared in lower case.
# "Gone or going" is disabled; "not yet in service" is maintenance. Anything unlisted
# (including "active") leaves the device active. Override per provider.
DEFAULT_STATUS_MAP = {
    "active": "active",
    "offline": "disabled",
    "decommissioning": "disabled",
    "planned": "maintenance",
    "staged": "maintenance",
    "failed": "maintenance",
    "inventory": "maintenance",
}

#: Credential-reference and access-flag paths into a device's stored attributes. A
#: Nautobot custom field is keyed by its ``key`` and served under ``custom_fields``.
DEFAULT_FIELD_MAP = {
    "access_config.ssh.username_ref": "custom_fields.hegemony_ssh_username_ref",
    "access_config.ssh.password_ref": "custom_fields.hegemony_ssh_password_ref",
    "access_config.enable.password_ref": "custom_fields.hegemony_enable_password_ref",
    "access_config.ssh.private_key_ref": "custom_fields.hegemony_ssh_private_key_ref",
    # A boolean custom field, not a reference: true lets steps reach the device with
    # weak SSH algorithms and small keys.
    "access_config.ssh.allow_legacy_ssh": "custom_fields.hegemony_ssh_allow_legacy_ssh",
}


#: Ids of the families discovered from Nautobot apps start with this (see apps.py).
APP_ID_PREFIX = "nautobot.app."
_APP_ID = re.compile(r"^nautobot\.app\.[a-z0-9][a-z0-9_-]*\.[a-z0-9][a-z0-9_-]*$")


def _names_a_family(key: str, catalogue: Any) -> bool:
    """A catalogue family, or the shape of an app family's id (those are discovered)."""
    return key in catalogue or bool(_APP_ID.fullmatch(key))


class NautobotFilterRule(BaseModel):
    """One visible Nautobot filter rule."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(
        ...,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Nautobot filter field, e.g. status, role, location or tags.",
    )
    lookup: Literal[
        "exact",
        "not",
        "contains",
        "not_contains",
        "starts_with",
        "ends_with",
        "gt",
        "gte",
        "lt",
        "lte",
    ] = "exact"
    value: str | list[str] = Field(..., max_length=2048)

    @model_validator(mode="after")
    def validate_values(self) -> NautobotFilterRule:
        values = self.value if isinstance(self.value, list) else [self.value]
        if not values or any(not value.strip() or len(value) > 2048 for value in values):
            raise ValueError("filter values are required and must be at most 2048 characters")
        self.value = (
            [value.strip() for value in values]
            if isinstance(self.value, list)
            else self.value.strip()
        )
        return self


class NautobotInventoryFilter(BaseModel):
    """The tenant mapping and rule set that scope what one provider reads."""

    model_config = ConfigDict(extra="forbid")

    tenant: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description=(
            "Optional Nautobot tenant, by name or UUID. It scopes the tenant family to "
            "that tenant and every family that filters by tenant to its objects; other "
            "families are not read unless listed in tenant_scope_exemptions."
        ),
    )
    tenant_scope_exemptions: list[str] = Field(
        default_factory=list,
        max_length=128,
        description=(
            "Families read in full although a tenant is set, because they have no tenant "
            "filter. Use only for shared reference data or when the Nautobot token "
            "enforces the boundary."
        ),
    )

    queries: dict[str, list[NautobotFilterRule]] = Field(
        default_factory=dict,
        description=(
            "Filters keyed by inventory object type, e.g. "
            '{"device": [{"field": "tags", "value": "managed"}]}. Rules on one family '
            "are ANDed. Nautobot refuses a filter it does not know, so a misspelled "
            "field fails the read rather than widening it."
        ),
    )

    @field_validator("queries")
    @classmethod
    def validate_queries(
        cls, value: dict[str, list[NautobotFilterRule]]
    ) -> dict[str, list[NautobotFilterRule]]:
        # Imported here: the catalogue reads this module's defaults.
        from .catalogue import BY_ID

        normalized: dict[str, list[NautobotFilterRule]] = {}
        invalid: list[str] = []
        for object_type, rules in value.items():
            key = str(object_type).strip()
            # A key naming no family would scope nothing, and the read would widen to
            # everything without a word: refused, as a misspelled field is.
            if not _names_a_family(key, BY_ID):
                invalid.append(key)
                continue
            if rules:
                normalized[key] = rules
        if invalid:
            raise ValueError(
                "filter queries name object types this provider does not serve: "
                f"{', '.join(sorted(invalid))} (ids start with 'nautobot.', "
                "for example 'nautobot.device')"
            )
        return normalized

    @field_validator("tenant", mode="before")
    @classmethod
    def normalize_tenant(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("tenant_scope_exemptions")
    @classmethod
    def validate_tenant_scope_exemptions(cls, value: list[str]) -> list[str]:
        from .catalogue import BY_ID

        normalized: list[str] = []
        invalid: list[str] = []
        for object_type in value:
            key = str(object_type).strip()
            if not _names_a_family(key, BY_ID):
                invalid.append(key)
            elif key not in normalized:
                normalized.append(key)
        if invalid:
            raise ValueError(
                "tenant scope exemptions name object types this provider does not serve: "
                f"{', '.join(sorted(invalid))} (ids start with 'nautobot.', "
                "for example 'nautobot.platform')"
            )
        return normalized


class NautobotProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl
    token_ref: str = Field(
        ...,
        description=(
            "Reference to a stored secret holding the Nautobot API token, "
            "e.g. {{ secret('vault://nautobot/token') }}."
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    verify_tls: bool = True
    tag_key_prefix: str = Field(
        "tag:",
        max_length=32,
        description=(
            "Prefix for Nautobot tag names surfaced as filterable device tags, e.g. the "
            "tag 'core' becomes tags['tag:core'] = 'true'. The prefix keeps a tag named "
            "'role' from colliding with the mapped device role; set it to an empty "
            "string to map tags onto bare keys."
        ),
    )
    status_map: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_STATUS_MAP),
        description=(
            "Maps a Nautobot device status name (compared in lower case) to a "
            "maintenance state: active, maintenance or disabled. Statuses left out "
            "stay active."
        ),
    )
    field_map: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_FIELD_MAP),
        description=(
            "Paths of the custom fields holding credential references, and of the "
            "boolean custom field that allows legacy SSH for a device."
        ),
    )
    default_access_config: dict[str, Any] = Field(default_factory=dict)
    inventory_filter: NautobotInventoryFilter = Field(
        default_factory=NautobotInventoryFilter,
        description="Filters that scope what this provider reads.",
    )
    public_url: HttpUrl | None = Field(
        default=None,
        description=(
            "Browser-accessible Nautobot base URL for source links; defaults to the "
            "API connection URL."
        ),
    )
    discover_app_models: bool = Field(
        False,
        description=(
            "Also offer the models of installed Nautobot apps (plugins) as object "
            "families, with their scalar attributes. Discovery then reads Nautobot's "
            "OpenAPI document (/api/swagger.json, several megabytes) when an app is "
            "installed."
        ),
    )
    page_size: int = Field(
        100, ge=1, le=1000, description="Number of Nautobot records requested per API page."
    )
    delta_grace_seconds: int = Field(
        300,
        ge=0,
        description=(
            "How far behind the recorded marker a delta read starts, in seconds. A delta "
            "read asks Nautobot for objects whose last_updated is at or after the "
            "highest marker the previous pass saw; a long transaction can take its "
            "timestamp before that marker and commit after the read. The grace window "
            "re-reads the tail of the previous pass to catch it."
        ),
    )
    timeout_seconds: float = Field(10.0, gt=0, le=120)
    max_response_bytes: int = Field(
        64 * 1024 * 1024,
        ge=64 * 1024,
        le=512 * 1024 * 1024,
        description=(
            "Largest response body this provider will read, in bytes. A timeout bounds "
            "how long a read may take; this bounds how much it may return. A body that "
            "reaches it is abandoned unparsed."
        ),
    )

    @field_validator("token_ref")
    @classmethod
    def token_ref_required(cls, value: str) -> str:
        """Accept only a secret(), env() or file() reference, never a literal token."""
        value = value.strip()
        if not value:
            raise ValueError("token_ref is required")
        if "://" in value and not value.startswith("{{"):
            scheme, _, path = value.partition("://")
            if (
                scheme.replace("_", "").replace("-", "").isalnum()
                and path
                and not any(c.isspace() for c in value)
            ):
                value = "{{ secret(" + repr(value) + ") }}"
        if not (value.startswith("{{") and value.endswith("}}")):
            raise ValueError("token_ref must be a secret(), env(), or file() reference")
        try:
            expression = ast.parse(value[2:-2].strip(), mode="eval").body
        except SyntaxError as exc:
            raise ValueError("token_ref must be a valid secret reference") from exc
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
            raise ValueError("token_ref must be a secret(), env(), or file() reference")
        return value

    @field_validator("tag_key_prefix", mode="before")
    @classmethod
    def normalize_tag_key_prefix(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()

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
        for key, path in value.items():
            stripped_key, stripped_path = str(key).strip(), str(path).strip()
            if not stripped_key or not stripped_path:
                continue
            if stripped_key not in DEFAULT_FIELD_MAP:
                raise ValueError(f"field_map has unknown key: {stripped_key}")
            normalized[stripped_key] = stripped_path
        return normalized

    def safe_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
