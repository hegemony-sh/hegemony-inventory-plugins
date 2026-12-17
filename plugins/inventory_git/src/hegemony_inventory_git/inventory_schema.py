# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Public Git inventory YAML schema v1."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from hegemony_inventory_sdk.access import GnmiAccessConfig, WinRMAccessConfig


class GitInventorySiteV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    kind: Literal["site"]
    external_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str | None = None
    location: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    custom_fields: dict[str, Any] = Field(default_factory=dict)

    @field_validator("external_id", "name")
    @classmethod
    def non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator("external_id")
    @classmethod
    def validate_external_id_segment(cls, value: str) -> str:
        if "/" in value or "\\" in value:
            raise ValueError("external_id must describe only the current site path segment")
        return value

    @field_validator("description", "location")
    @classmethod
    def optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, values: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for key, value in values.items():
            if not isinstance(key, str):
                continue
            stripped_key = key.strip()
            if not stripped_key:
                continue
            text_value = str(value).strip()
            if text_value:
                normalized[stripped_key] = text_value
        return normalized


class GitInventoryJumpHostV1(BaseModel):
    """A per-device bastion hop.

    Its own scope rather than a ``dict[str, str | None]`` like ``ssh`` and
    ``enable``, because it mixes credential refs with two plain literals —
    and ``port`` is an int, which the credential-scope type cannot express.
    Fields mirror the platform's access-config validation exactly (secret
    refs plus the ``host``/``port`` literals it carries through); anything
    else is rejected here rather than silently dropped downstream.
    """

    model_config = ConfigDict(extra="forbid")

    host: str | None = None
    port: int | None = Field(None, ge=1, le=65535)
    username_ref: str | None = None
    password_ref: str | None = None
    private_key_ref: str | None = None
    allow_legacy_ssh: StrictBool | None = None


#: The one ssh-scope key that is a boolean, not a reference or a name.
_SSH_BOOLEAN_KEY = "allow_legacy_ssh"


class GitInventoryAccessConfigV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ssh: dict[str, str | StrictBool | None] = Field(default_factory=dict)
    enable: dict[str, str | None] = Field(default_factory=dict)
    # A device may name its own bastion (a site behind a different jump host)
    # or omit the block and inherit the provider's default_access_config —
    # the same per-device override the ssh/enable scopes have always had.
    jump_host: GitInventoryJumpHostV1 = Field(default_factory=GitInventoryJumpHostV1)
    # A Windows device names its WinRM login here; the platform then reaches it
    # over WinRM instead of SSH. The SDK's own model, so the fields and their
    # types are the ones the platform checks. None when the file has no block,
    # so an empty ``winrm: {}`` still asks for WinRM and the platform refuses
    # it for its missing login, instead of the device falling back to SSH.
    winrm: WinRMAccessConfig | None = None
    # The device's own gNMI port, for the gnmi steps (the SDK's model).
    gnmi: GnmiAccessConfig | None = None

    @field_validator("ssh")
    @classmethod
    def only_the_legacy_flag_is_boolean(
        cls, values: dict[str, str | bool | None]
    ) -> dict[str, str | bool | None]:
        """Keep booleans out of references, and text out of the legacy flag.

        The platform drops a non-text reference without a word and refuses a
        text flag, so both are rejected here, where the file is named.
        """
        for key, value in values.items():
            if key == _SSH_BOOLEAN_KEY:
                if isinstance(value, str):
                    raise ValueError(f"ssh.{key} must be true or false")
            elif isinstance(value, bool):
                raise ValueError(f"ssh.{key} must be text, not a boolean")
        return values


class GitInventoryDeviceV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    kind: Literal["device"]
    external_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    mgmt_host: str = Field(min_length=1)
    # Optional: omit to let the core inventory service apply its default management port.
    mgmt_port: int | None = Field(None, ge=1, le=65535)
    # Optional: omit to let the core inventory service apply its default platform.
    platform: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    site: str | None = None
    role: str | None = None
    tags: list[str] = Field(default_factory=list)
    access_config: GitInventoryAccessConfigV1 = Field(default_factory=GitInventoryAccessConfigV1)
    custom_fields: dict[str, Any] = Field(default_factory=dict)

    @field_validator("external_id", "name", "mgmt_host")
    @classmethod
    def non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value.strip()

    @field_validator("site", "role", mode="before")
    @classmethod
    def strip_optional_text(cls, value: object) -> object:
        if not isinstance(value, str):
            # None stays None; anything else is left for the str field to refuse.
            return value
        stripped = value.strip()
        return stripped or None

    @field_validator("tags")
    @classmethod
    def strip_tags(cls, values: list[str]) -> list[str]:
        return [item.strip() for item in values if isinstance(item, str) and item.strip()]
