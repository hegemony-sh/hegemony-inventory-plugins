# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The SDK's access-config contract for WinRM devices."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hegemony_inventory_sdk import ACCESS_CONFIG_JSON_SCHEMA, AccessConfigModel


def test_access_config_carries_a_winrm_block() -> None:
    block = {
        "username_ref": "{{ secret('vault://win/username') }}",
        "password_ref": "{{ secret('vault://win/password') }}",
        "port": 5986,
        "https": True,
        "verify_tls": False,
        "auth": "ntlm",
    }

    dumped = AccessConfigModel.model_validate({"winrm": block}).model_dump(exclude_none=True)

    assert dumped == {"winrm": block}
    assert "winrm" in ACCESS_CONFIG_JSON_SCHEMA["properties"]


@pytest.mark.parametrize(
    "block",
    [
        {"verify_tls": "false"},
        {"https": 0},
        {"port": "5986"},
        {"port": 70000},
        {"auth": ""},
        {"username": "admin"},
        # The platform's trusted CAs apply; a per-device CA is not a field.
        {"ca_cert_ref": "{{ secret('vault://win/ca') }}"},
    ],
)
def test_access_config_refuses_a_winrm_block_the_platform_could_not_use(
    block: dict[str, Any],
) -> None:
    """Text flags, a text or out-of-range port and unknown keys are refused.

    A text ``"false"`` read as a flag could send credentials without TLS, and
    an unknown key would be dropped without a word.
    """
    with pytest.raises(ValidationError):
        AccessConfigModel.model_validate({"winrm": block})
