# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Jira Assets inventory provider config schema."""

from __future__ import annotations

import ast
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from hegemony_inventory_sdk import MaintenanceState

# Assets ships seven global statuses; a schema may add its own. "Gone" is disabled and
# "needs someone" is maintenance. Anything unlisted, or an object with no status, stays
# active. Compared in lower case. Override per provider.
DEFAULT_STATUS_MAP = {
    "closed": "disabled",
    "stopped": "disabled",
    "action needed": "maintenance",
    "support requested": "maintenance",
}

#: The ``field_map`` keys an operator may set: credential-reference and access-flag
#: attribute names on the device object type.
FIELD_MAP_KEYS = frozenset(
    {
        "access_config.ssh.username_ref",
        "access_config.ssh.password_ref",
        "access_config.enable.password_ref",
        "access_config.ssh.private_key_ref",
        "access_config.ssh.allow_legacy_ssh",
    }
)

#: A family id as discovery spells it: ``jira.<schema key>.<object type>``.
FAMILY_ID = re.compile(r"^jira\.[a-z0-9][a-z0-9_]*\.[a-z0-9][a-z0-9_]*$")

#: An object schema key, as Assets allows it: upper-case letters and digits.
_SCHEMA_KEY = re.compile(r"^[A-Za-z0-9]{1,32}$")

#: AQL keywords that end a clause list: a filter carrying one would reorder or page
#: the read the provider builds around it.
_TRAILING_KEYWORDS = re.compile(r"\border\s+by\b", re.IGNORECASE)


def aql_quote(value: str) -> str:
    """``value`` as an AQL string literal.

    AQL reads a backslash as an escape, so a value with ``"`` or ``\\`` is refused
    rather than escaped: no sane attribute name or match value needs either.
    """
    if '"' in value or "\\" in value:
        raise ValueError('a value may not contain " or \\')
    if any(ord(ch) < 0x20 for ch in value):
        raise ValueError("a value may not contain control characters")
    return f'"{value}"'


def check_aql_clause(clause: str) -> str:
    """Refuse an AQL filter that could step outside the parentheses it is put in.

    A filter is ANDed into ``objectTypeId = N AND (<filter>)``. A ``)`` that closes the
    group early would let ``x) OR (y`` widen the read past the object type, so the
    parentheses outside string literals must balance and never close what they did not
    open. ``order by`` is refused: the provider orders the read itself, to page it.
    """
    text = clause.strip()
    if not text:
        raise ValueError("an AQL filter is required")
    depth = 0
    in_string = False
    # The filter with every string literal blanked out, for the keyword check.
    outside: list[str] = []
    index = 0
    while index < len(text):
        ch = text[index]
        if in_string:
            outside.append(" ")
            if ch == "\\":
                # An escaped character, whatever it is, stays inside the literal.
                outside.append(" ")
                index += 2
                continue
            if ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            outside.append(" ")
        else:
            outside.append(ch)
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    raise ValueError("an AQL filter closes a parenthesis it did not open")
        index += 1
    if in_string:
        raise ValueError("an AQL filter leaves a string literal open")
    if depth:
        raise ValueError("an AQL filter leaves a parenthesis open")
    if _TRAILING_KEYWORDS.search("".join(outside)):
        raise ValueError("an AQL filter may not contain ORDER BY; the provider orders reads")
    if any(ord(ch) < 0x20 and ch not in "\t\n\r" for ch in text):
        raise ValueError("an AQL filter may not contain control characters")
    return text


class JiraInventoryFilter(BaseModel):
    """The AQL filters that scope what one provider reads."""

    model_config = ConfigDict(extra="forbid")

    queries: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "An AQL (Assets Query Language) filter per object family, e.g. "
            '{"jira.hnet.network_device": "Status = \\"Active\\""}. The provider reads '
            "objectTypeId = <type> AND (<filter>), so a filter can only narrow the "
            "family. Assets refuses an attribute it does not know, so a misspelled "
            "attribute fails the read rather than widening it."
        ),
    )

    @field_validator("queries")
    @classmethod
    def validate_queries(cls, value: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        invalid: list[str] = []
        for object_type, clause in value.items():
            key = str(object_type).strip()
            # Families are discovered, so a key cannot be checked against them here;
            # it must at least be spelled like one, or it would scope nothing.
            if not FAMILY_ID.match(key):
                invalid.append(key)
                continue
            if str(clause).strip():
                normalized[key] = check_aql_clause(str(clause))
        if invalid:
            raise ValueError(
                "filter queries name object types that are not Jira Assets families: "
                f"{', '.join(sorted(invalid))} (ids look like 'jira.<schema key>.<type>', "
                "for example 'jira.hnet.network_device')"
            )
        return normalized


class JiraDeviceBinding(BaseModel):
    """Which object type becomes the platform's devices, and which attributes fill them.

    Names are as Assets shows them; they are compared after the provider turns them into
    attribute keys (lower case, every run of other characters as one ``_``).
    """

    model_config = ConfigDict(extra="forbid")

    object_type: str | None = Field(
        "Network Device",
        max_length=255,
        description=(
            "The object type whose objects become devices, e.g. Network Device. Write "
            "SCHEMAKEY/Type when more than one configured schema has a type of that "
            "name. Empty: no devices are projected."
        ),
    )
    management_address: str = Field(
        "Management IPv4",
        max_length=255,
        description="Attribute holding the address Hegemony connects to.",
    )
    management_address_fallbacks: list[str] = Field(
        default_factory=lambda: ["Management IPv6"],
        max_length=8,
        description="Attributes tried in order when the management address is empty.",
    )
    hostname: str | None = Field("Hostname", max_length=255, description="DNS name.")
    site: str | None = Field(
        "Location",
        max_length=255,
        description="Reference attribute pointing at the device's site object.",
    )
    status: str | None = Field("Status", max_length=255, description="Status attribute.")
    platform: str | None = Field("Platform", max_length=255)
    serial: str | None = Field("Serial Number", max_length=255)
    role: str | None = Field("Role", max_length=255, description="Copied into the role tag.")


class JiraSiteBinding(BaseModel):
    """An object type whose objects become sites."""

    model_config = ConfigDict(extra="forbid")

    object_type: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="e.g. Location. Write SCHEMAKEY/Type to pick one schema's type.",
    )
    parent: str | None = Field(
        "Parent",
        max_length=255,
        description="Reference attribute pointing at the parent site, for the site tree.",
    )
    address: str | None = Field("Address", max_length=255, description="Address text.")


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


class JiraProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl = Field(
        ...,
        description=(
            "The Jira site, e.g. https://example.atlassian.net. Assets is read through "
            "the site's own gateway, so no other host is contacted."
        ),
    )
    auth_type: Literal["basic", "bearer"] = Field(
        "basic",
        description=(
            "basic: an Atlassian account's email (username) and API token. bearer: a "
            "token sent as Authorization: Bearer."
        ),
    )
    username: str | None = Field(
        None,
        max_length=320,
        description="The account's email, for basic authentication.",
    )
    api_token_ref: str = Field(
        ...,
        description=(
            "Reference to a stored secret holding the API token, e.g. "
            "{{ secret('vault://jira/api-token') }}. The provider sees what that "
            "account may see in Assets."
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    allow_insecure_auth: bool = Field(
        False,
        description="Allow sending credentials over plain http://. Leave off.",
    )
    workspace_id: str | None = Field(
        None,
        max_length=64,
        pattern=r"^[A-Za-z0-9-]+$",
        description=(
            "The Assets workspace id. Empty: read from the site "
            "(/rest/servicedeskapi/assets/workspace)."
        ),
    )
    schemas: list[str] = Field(
        default_factory=list,
        max_length=50,
        description=(
            'Keys of the object schemas to read, e.g. ["HNET"]. Every object type in '
            "them becomes a family. Empty: every schema the account can see."
        ),
    )
    device: JiraDeviceBinding = Field(default_factory=JiraDeviceBinding)
    sites: list[JiraSiteBinding] = Field(
        default_factory=lambda: [JiraSiteBinding(object_type="Location")],
        max_length=8,
        description="Object types whose objects become sites.",
    )
    verify_tls: bool = True
    status_map: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_STATUS_MAP),
        description=(
            "Maps an Assets status name (compared in lower case) to a maintenance "
            "state: active, maintenance or disabled. Statuses left out stay active."
        ),
    )
    field_map: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Attribute names on the device object type holding credential references, "
            "and the name of a boolean attribute that allows legacy SSH for a device."
        ),
    )
    default_access_config: dict[str, Any] = Field(default_factory=dict)
    inventory_filter: JiraInventoryFilter = Field(
        default_factory=JiraInventoryFilter,
        description="AQL filters that scope what this provider reads.",
    )
    public_url: HttpUrl | None = Field(
        default=None,
        description="Browser-accessible Jira site URL for source links; defaults to url.",
    )
    page_size: int = Field(
        100, ge=1, le=1000, description="Number of Assets objects requested per page."
    )
    delta_grace_seconds: int = Field(
        300,
        ge=0,
        le=86_400,
        description=(
            "How far behind the recorded marker a delta read starts, in seconds. A delta "
            "read asks for objects whose Updated time is at or after the newest one the "
            "previous pass saw; an object saved in a transaction that committed after "
            "that pass can carry an older time. The window re-reads the tail of the "
            "previous pass to catch it."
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

    @field_validator("api_token_ref")
    @classmethod
    def token_ref_required(cls, value: str) -> str:
        return _secret_reference(value, "api_token_ref")

    @field_validator("username")
    @classmethod
    def strip_username(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        value = value.strip()
        # Basic authentication joins the two with a colon, so one here would move it.
        if ":" in value or any(ord(ch) < 0x20 for ch in value):
            raise ValueError("username may not contain ':' or control characters")
        return value

    @field_validator("schemas")
    @classmethod
    def validate_schemas(cls, value: list[str]) -> list[str]:
        keys: list[str] = []
        for key in value:
            key = str(key).strip().upper()
            if not _SCHEMA_KEY.match(key):
                raise ValueError(f"schema keys are letters and digits, got {key!r}")
            if key not in keys:
                keys.append(key)
        return keys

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
            normalized[stripped_key] = stripped_name
        return normalized

    @model_validator(mode="after")
    def check_credentials(self) -> JiraProviderConfig:
        if self.auth_type == "basic" and not self.username:
            raise ValueError("basic authentication needs username (the account's email)")
        if self.url.scheme != "https" and not self.allow_insecure_auth:
            raise ValueError("url must be https://, or set allow_insecure_auth")
        return self

    def safe_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
