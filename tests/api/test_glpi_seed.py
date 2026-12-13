# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The GLPI seed's reading of a bulk create's answer, without a GLPI."""

from __future__ import annotations

import pytest

from tests.integration.glpi_seed import bulk_entries


def test_a_full_success_is_the_list_itself():
    assert bulk_entries([{"id": 1}, {"id": 2}]) == [{"id": 1}, {"id": 2}]


def test_a_partial_success_is_unwrapped_from_its_error_envelope():
    """GLPI answers 207 with ``["ERROR_GLPI_PARTIAL_ADD", entries]``."""
    body = ["ERROR_GLPI_PARTIAL_ADD", [{"id": 12}, {"id": False, "message": "refused"}]]
    assert bulk_entries(body) == [{"id": 12}, {"id": False, "message": "refused"}]


@pytest.mark.parametrize("body", [{"id": 1}, None, "ERROR"])
def test_an_answer_that_is_not_a_list_holds_no_entries(body):
    assert bulk_entries(body) == []
