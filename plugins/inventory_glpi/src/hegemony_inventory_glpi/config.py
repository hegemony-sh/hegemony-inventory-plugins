# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GLPI inventory provider config schema."""

from __future__ import annotations

import ast
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from hegemony_inventory_sdk import MaintenanceState

logger = logging.getLogger(__name__)

#: Accepted by GLPI provider 0.9.0 and 0.10.0 but never effective (see FIELD_MAP_KEYS).
#: A stored config may still hold it, so it is dropped with a warning, not refused.
_RETIRED_FIELD_MAP_KEY = "access_config.ssh.allow_legacy_ssh"

# GLPI ships no statuses: an operator names their own (Setup > Dropdowns > Status of
# items). These are the names most installs use, compared in lower case. "Gone or
# going" is disabled; "not in service yet or for now" is maintenance. Anything unlisted,
# or a device with no status, stays active. Override per provider.
DEFAULT_STATUS_MAP = {
    "retired": "disabled",
    "decommissioned": "disabled",
    "out of order": "disabled",
    "broken": "maintenance",
    "in stock": "maintenance",
    "stock": "maintenance",
    "maintenance": "maintenance",
    "in maintenance": "maintenance",
    "planned": "maintenance",
}

#: The ``field_map`` keys an operator may set: credential-reference paths into a
#: device's stored attributes. Core GLPI has no custom fields, so none is set by
#: default. ``access_config.ssh.allow_legacy_ssh`` is not one: GLPI sends its flags as
#: the numbers 0 and 1, and the platform takes that flag only as a boolean, so a mapped
#: path would leave it unset on every device. It is dropped with a warning.
FIELD_MAP_KEYS = frozenset(
    {
        "access_config.ssh.username_ref",
        "access_config.ssh.password_ref",
        "access_config.enable.password_ref",
        "access_config.ssh.private_key_ref",
    }
)

#: Characters a filter value may not carry. GLPI matches ``searchText`` with SQL LIKE
#: and passes ``%`` through as a wildcard, so a value with one would match more than it
#: says; ``^`` and ``$`` at the ends are GLPI's own anchors, which a lookup adds.
_FORBIDDEN_VALUE_CHARACTERS = frozenset("%")


class GlpiFilterRule(BaseModel):
    """One visible GLPI filter rule, sent as ``searchText[<field>]``.

    GLPI compares text without regard to case, and a number as its text: ``exact``
    ``1`` on ``states_id`` matches status 1 and not 10.
    """

    model_config = ConfigDict(extra="forbid")

    field: str = Field(
        ...,
        min_length=1,
        max_length=128,
        pattern=r"^[a-z_][a-z0-9_]*$",
        description="A column of the GLPI item, e.g. name, serial, states_id or locations_id.",
    )
    lookup: Literal["exact", "contains", "starts_with", "ends_with"] = "exact"
    value: str = Field(..., max_length=2048)

    @model_validator(mode="after")
    def validate_value(self) -> GlpiFilterRule:
        if self.field == "is_deleted":
            # Items in the trash are never inventory; a rule may not reach for them.
            raise ValueError("is_deleted cannot be filtered; items in the trash are never read")
        value = self.value.strip()
        if not value:
            raise ValueError("filter values are required")
        if set(value) & _FORBIDDEN_VALUE_CHARACTERS:
            raise ValueError("GLPI reads % in a filter value as a wildcard; leave it out")
        if value.startswith("^") or value.endswith("$"):
            raise ValueError("a filter value may not start with ^ or end with $; set lookup")
        if value.lower() == "null":
            raise ValueError("GLPI reads the value NULL as no value at all; it cannot be matched")
        self.value = value
        return self

    @property
    def search_text(self) -> str:
        """The value as GLPI's ``searchText`` reads it, anchored for the lookup."""
        prefix = "^" if self.lookup in {"exact", "starts_with"} else ""
        suffix = "$" if self.lookup in {"exact", "ends_with"} else ""
        return f"{prefix}{self.value}{suffix}"


class GlpiInventoryFilter(BaseModel):
    """The rule set that scopes what one provider reads."""

    model_config = ConfigDict(extra="forbid")

    queries: dict[str, list[GlpiFilterRule]] = Field(
        default_factory=dict,
        description=(
            "Filters keyed by inventory object type, e.g. "
            '{"glpi.network_equipment": [{"field": "states_id", "value": "1"}]}. Rules on '
            "one family are ANDed, and two rules on one field must agree. GLPI refuses a "
            "field it does not know, so a misspelled field fails the read rather than "
            "widening it."
        ),
    )

    @field_validator("queries")
    @classmethod
    def validate_queries(
        cls, value: dict[str, list[GlpiFilterRule]]
    ) -> dict[str, list[GlpiFilterRule]]:
        # Imported here: the catalogue reads this module's defaults.
        from .catalogue import BY_ID

        normalized: dict[str, list[GlpiFilterRule]] = {}
        invalid: list[str] = []
        for object_type, rules in value.items():
            key = str(object_type).strip()
            # A key naming no family would scope nothing, and the read would widen to
            # everything without a word: refused, as a misspelled field is.
            if key not in BY_ID:
                invalid.append(key)
                continue
            if rules:
                normalized[key] = rules
        if invalid:
            raise ValueError(
                "filter queries name object types this provider does not serve: "
                f"{', '.join(sorted(invalid))} (ids start with 'glpi.', "
                "for example 'glpi.network_equipment')"
            )
        return normalized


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


class GlpiProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl = Field(
        ...,
        description=(
            "GLPI's base URL, the address its login page is served at, e.g. "
            "https://glpi.example/ or https://intranet.example/glpi/. The REST API is "
            "read at apirest.php under it."
        ),
    )
    token_ref: str = Field(
        ...,
        description=(
            "Reference to a stored secret holding the API token of the GLPI user this "
            "provider reads as (My settings > Remote access keys > API token), e.g. "
            "{{ secret('vault://glpi/user-token') }}. The provider sees what that user's "
            "default profile and entities allow."
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    app_token_ref: str | None = Field(
        None,
        description=(
            "Reference to a stored secret holding the app token of a GLPI API client "
            "(Setup > General > API). Leave empty only when the API client GLPI matches "
            "this provider's address against has no app token."
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    verify_tls: bool = True
    entity_id: int | None = Field(
        None,
        ge=0,
        le=2**32 - 1,
        description=(
            "The id of the GLPI entity to read (Administration > Entities; 0 is the root "
            "entity). Leave empty to read what the user's default entity and profile "
            "show, as GLPI does at login. The user must have a profile in that entity."
        ),
    )
    entity_recursive: bool = Field(
        True,
        description=(
            "With entity_id set, also read the entities below it. Off reads that entity "
            "alone; items made visible in it from a parent entity (recursive items) are "
            "still read."
        ),
    )
    status_map: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_STATUS_MAP),
        description=(
            "Maps a GLPI status name (Status of items, compared in lower case) to a "
            "maintenance state: active, maintenance or disabled. Statuses left out stay "
            "active."
        ),
    )
    field_map: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Paths into a device's stored attributes holding credential references. Core "
            "GLPI has no custom fields, so none is set by default. allow_legacy_ssh cannot "
            "be mapped (GLPI sends 0 or 1, the flag needs a boolean) and is dropped: set "
            "it in default_access_config."
        ),
    )
    default_access_config: dict[str, Any] = Field(default_factory=dict)
    inventory_filter: GlpiInventoryFilter = Field(
        default_factory=GlpiInventoryFilter,
        description="Filters that scope what this provider reads.",
    )
    public_url: HttpUrl | None = Field(
        default=None,
        description=("Browser-accessible GLPI base URL for source links; defaults to url."),
    )
    page_size: int = Field(
        100, ge=1, le=1000, description="Number of GLPI records requested per API page."
    )
    delta_grace_seconds: int = Field(
        300,
        ge=0,
        le=86400,
        description=(
            "How far behind the recorded marker a delta read starts, in seconds, besides "
            "the two hours every delta read looks back for daylight-saving changes. GLPI "
            "stamps date_mod when a change starts, not when it commits, so a long change "
            "can carry a stamp older than the marker the previous pass saw; this "
            "re-reads that tail, at the cost of a few upserts that change nothing. A "
            "delta read cannot see an edit to a port or an address that does not touch "
            "the device carrying it; the scheduled full reconciliation bounds that."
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
        return _secret_reference(value, "token_ref")

    @field_validator("app_token_ref")
    @classmethod
    def app_token_ref_reference(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return _secret_reference(value, "app_token_ref")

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
            if stripped_key == _RETIRED_FIELD_MAP_KEY:
                # Refusing it would stop a provider saved under 0.9.0 or 0.10.0 from
                # loading; it never took effect, so dropping it changes no device.
                logger.warning(
                    "GLPI field_map entry %s ignored: GLPI sends its flags as 0 or 1 and "
                    "the flag needs a boolean; set it in default_access_config",
                    _RETIRED_FIELD_MAP_KEY,
                )
                continue
            if stripped_key not in FIELD_MAP_KEYS:
                raise ValueError(f"field_map has unknown key: {stripped_key}")
            normalized[stripped_key] = stripped_path
        return normalized

    def safe_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
