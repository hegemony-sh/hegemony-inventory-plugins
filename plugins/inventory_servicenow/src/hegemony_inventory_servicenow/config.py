# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ServiceNow inventory provider config schema."""

from __future__ import annotations

import ast
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from hegemony_inventory_sdk import MaintenanceState

# ServiceNow's install_status choices, by the label an instance shows (compared in lower
# case). "Gone" is disabled; "not in service yet or for now" is maintenance. Installed,
# anything unlisted, and a device with no status stay active. Override per provider.
DEFAULT_STATUS_MAP = {
    "retired": "disabled",
    "absent": "disabled",
    "stolen": "disabled",
    "in maintenance": "maintenance",
    "in stock": "maintenance",
    "on order": "maintenance",
    "pending install": "maintenance",
    "pending repair": "maintenance",
}

#: The ``field_map`` keys an operator may set: credential-reference paths into a
#: device's stored attributes. No CMDB column holds these out of the box, so none is set
#: by default. Access flags are not among them: the platform takes a flag only from a
#: stored boolean, and ServiceNow sends every column as text.
FIELD_MAP_KEYS = frozenset(
    {
        "access_config.ssh.username_ref",
        "access_config.ssh.password_ref",
        "access_config.enable.password_ref",
        "access_config.ssh.private_key_ref",
    }
)

#: Encoded-query operators by lookup. ServiceNow compares text without regard to case.
LOOKUP_OPERATORS = {
    "exact": "=",
    "contains": "LIKE",
    "starts_with": "STARTSWITH",
    "ends_with": "ENDSWITH",
    "one_of": "IN",
}


def check_query_value(value: str, *, in_list: bool = False) -> str:
    """``value`` stripped, or ``ValueError`` when an encoded query cannot carry it.

    ``^`` joins the conditions of an encoded query, so a value holding one would end its
    condition early and start another, ``^OR`` and ``^NQ`` (a whole new query) included,
    which widens the read. Line breaks are refused with it. ``IN`` splits its value on
    commas, so a value inside a list may not hold one either. ServiceNow runs a value
    that starts with ``javascript:`` as a server-side script rather than comparing it, so
    such a value is refused too.
    """
    value = value.strip()
    if not value:
        raise ValueError("filter values are required")
    if "^" in value:
        raise ValueError("ServiceNow joins query conditions with ^; a value may not hold one")
    if value.lower().startswith("javascript:"):
        raise ValueError("ServiceNow runs a javascript: value as a script; a value may not be one")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError("a filter value may not hold control characters")
    if in_list and "," in value:
        raise ValueError("ServiceNow splits a one_of value on commas; a value may not hold one")
    return value


class ServiceNowFilterRule(BaseModel):
    """One filter rule on a family, sent as one encoded-query condition.

    ``field`` is a column of the family's table that the provider reads (see the README's
    families table), compared with its stored value: a reference by its sys_id, a choice
    by its value (``install_status`` 7 is Retired). ServiceNow drops a condition on a
    column it does not know and returns every row, so a column the provider does not
    read is refused when the rule is applied rather than sent.
    """

    model_config = ConfigDict(extra="forbid")

    field: str = Field(
        ...,
        min_length=1,
        max_length=80,
        pattern=r"^[a-z_][a-z0-9_]*$",
        description="A column of the family's table, e.g. name, install_status or location.",
    )
    lookup: Literal["exact", "contains", "starts_with", "ends_with", "one_of"] = "exact"
    value: str | list[str] = Field(..., description="A value, or a list of them for one_of.")

    @model_validator(mode="after")
    def validate_value(self) -> ServiceNowFilterRule:
        if self.lookup == "one_of":
            values = [self.value] if isinstance(self.value, str) else list(self.value)
            if not values or len(values) > 500:
                raise ValueError("one_of takes between 1 and 500 values")
            self.value = [check_query_value(str(v), in_list=True) for v in values]
            return self
        if not isinstance(self.value, str):
            raise ValueError("a list of values needs lookup one_of")
        if len(self.value) > 2048:
            raise ValueError("a filter value may be at most 2048 characters")
        self.value = check_query_value(self.value)
        return self

    @property
    def condition(self) -> str:
        """The rule as one encoded-query condition."""
        value = ",".join(self.value) if isinstance(self.value, list) else self.value
        return f"{self.field}{LOOKUP_OPERATORS[self.lookup]}{value}"


class ServiceNowInventoryFilter(BaseModel):
    """The rule set that scopes what one provider reads."""

    model_config = ConfigDict(extra="forbid")

    queries: dict[str, list[ServiceNowFilterRule]] = Field(
        default_factory=dict,
        description=(
            "Filters keyed by inventory object type, e.g. "
            '{"servicenow.network_gear": [{"field": "install_status", "lookup": "one_of", '
            '"value": ["1", "3"]}]}. Rules on one family are ANDed.'
        ),
    )

    @field_validator("queries")
    @classmethod
    def validate_queries(
        cls, value: dict[str, list[ServiceNowFilterRule]]
    ) -> dict[str, list[ServiceNowFilterRule]]:
        # Imported here: the catalogue reads this module's defaults.
        from .catalogue import BY_ID

        normalized: dict[str, list[ServiceNowFilterRule]] = {}
        invalid: list[str] = []
        unknown: list[str] = []
        duplicate: list[str] = []
        seen: set[str] = set()
        for object_type, rules in value.items():
            key = str(object_type).strip()
            family = BY_ID.get(key)
            # A key naming no family would scope nothing, and the read would widen to
            # everything without a word: refused, as an unknown column is.
            if family is None:
                invalid.append(key)
                continue
            unknown.extend(
                f"{key}.{rule.field}" for rule in rules if rule.field not in family.columns_read
            )
            # Two spellings of one family would each overwrite the other's rules, and
            # the read would lose the conditions of the first: refused.
            if key in seen:
                duplicate.append(key)
            seen.add(key)
            if rules:
                normalized[key] = rules
        if duplicate:
            raise ValueError(
                f"filter queries name an object type more than once: {', '.join(sorted(duplicate))}"
            )
        if invalid:
            raise ValueError(
                "filter queries name object types this provider does not serve: "
                f"{', '.join(sorted(invalid))} (ids start with 'servicenow.', "
                "for example 'servicenow.network_gear')"
            )
        if unknown:
            raise ValueError(
                "filter rules name columns this provider does not read, which ServiceNow "
                f"would ignore and so widen the read: {', '.join(sorted(unknown))}"
            )
        return normalized


def _secret_reference(value: str, name: str) -> str:
    """Accept only a secret(), env() or file() reference, never a literal secret."""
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


class ServiceNowProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl = Field(
        ...,
        description=(
            "The instance's address, e.g. https://example.service-now.com. The Table API "
            "is read at api/now/table under it."
        ),
    )
    auth_type: Literal["basic", "bearer", "api_key"] = Field(
        "basic",
        description=(
            "basic: a ServiceNow user's name and password. bearer: an OAuth access "
            "token, sent as Authorization: Bearer. api_key: a REST API key, sent as "
            "x-sn-apikey."
        ),
    )
    username: str | None = Field(
        None, max_length=200, description="The user's name, for basic authentication."
    )
    secret_ref: str = Field(
        ...,
        description=(
            "Reference to a stored secret holding the password, the access token or the "
            "API key, as auth_type says, e.g. {{ secret('vault://servicenow/password') }}. "
            "The provider sees what that user's roles and ACLs allow: cmdb_read and "
            "read access to cmn_location are enough."
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    allow_insecure_auth: bool = Field(
        False,
        description="Allow sending credentials over plain http://. Leave off.",
    )
    verify_tls: bool = True
    status_map: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_STATUS_MAP),
        description=(
            "Maps a device's install status, by its label (compared in lower case), to "
            "a maintenance state: active, maintenance or disabled. Statuses left out "
            "stay active."
        ),
    )
    field_map: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Paths into a device's stored attributes holding credential references. None "
            "by default. allow_legacy_ssh cannot be mapped (ServiceNow sends text, the flag "
            "needs a boolean): set it in default_access_config."
        ),
    )
    default_access_config: dict[str, Any] = Field(default_factory=dict)
    inventory_filter: ServiceNowInventoryFilter = Field(
        default_factory=ServiceNowInventoryFilter,
        description="Filters that scope what this provider reads.",
    )
    public_url: HttpUrl | None = Field(
        default=None,
        description="Browser-accessible instance URL for source links; defaults to url.",
    )
    page_size: int = Field(
        100, ge=1, le=1000, description="Number of records requested per Table API page."
    )
    ci_relationships: bool = Field(
        False,
        description=(
            "Read CI relationships (cmdb_rel_ci) and give each CI an edge to every CI it "
            "is the parent of, named after the relationship type's parent side "
            "(Depends on::Used by becomes depends_on). Off by default: it reads "
            "cmdb_rel_ci for every page of CIs, and in a delta read also every "
            "relationship changed since the marker."
        ),
    )
    delta_grace_seconds: int = Field(
        300,
        ge=0,
        le=86_400,
        description=(
            "How far behind the recorded marker a delta read starts, in seconds. A delta "
            "read asks for records whose sys_updated_on is at or after the newest one "
            "the previous pass saw; a record saved in a transaction that committed after "
            "that pass can carry an older stamp. The window re-reads the tail of the "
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

    @field_validator("secret_ref")
    @classmethod
    def secret_ref_required(cls, value: str) -> str:
        return _secret_reference(value, "secret_ref")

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
            if stripped_key == "access_config.ssh.allow_legacy_ssh":
                raise ValueError(
                    "field_map cannot set access_config.ssh.allow_legacy_ssh: ServiceNow "
                    "sends every column as text and the flag needs a boolean; set it in "
                    "default_access_config"
                )
            if stripped_key not in FIELD_MAP_KEYS:
                raise ValueError(f"field_map has unknown key: {stripped_key}")
            normalized[stripped_key] = stripped_path
        return normalized

    @model_validator(mode="after")
    def check_credentials(self) -> ServiceNowProviderConfig:
        if self.auth_type == "basic" and not self.username:
            raise ValueError("basic authentication needs username")
        if self.url.scheme != "https" and not self.allow_insecure_auth:
            raise ValueError("url must be https://, or set allow_insecure_auth")
        # A URL is shown in the configuration and in every object's link: a credential
        # in one would be shown with it. Credentials come from secret_ref only.
        for name, url in (("url", self.url), ("public_url", self.public_url)):
            if url is not None and (url.username or url.password):
                raise ValueError(f"{name} may not hold a user name or password; use secret_ref")
        return self

    def safe_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
