from dataclasses import FrozenInstanceError, replace

import pytest

from sota_3xui_gateway.groups import (
    COUNTRY_COUNT,
    EXPECTED_VLESS_COUNTS,
    GROUPS,
    VLESS_COUNT,
    require_country,
    validate_groups,
)


def test_fixed_mapping_has_five_groups_twenty_countries_and_115_vless():
    validate_groups()
    assert len(GROUPS) == 5
    assert sum(len(group.countries) for group in GROUPS) == COUNTRY_COUNT == 20
    assert EXPECTED_VLESS_COUNTS == {
        "group-1": 15,
        "group-2": 16,
        "group-3": 25,
        "group-4": 26,
        "group-5": 33,
    }
    assert sum(EXPECTED_VLESS_COUNTS.values()) == VLESS_COUNT == 115
    assert [group.group_id for group in GROUPS] == [f"group-{index}" for index in range(1, 6)]
    assert [group.port for group in GROUPS] == [12101, 12102, 12103, 12104, 12105]
    assert [group.tag for group in GROUPS] == [f"sota-group-{index}" for index in range(1, 6)]
    assert all(group.listen == "127.0.0.1" for group in GROUPS)


def test_country_identity_uses_stable_codes_not_display_names():
    assigned = {
        country.country_id: group.group_id
        for group in GROUPS
        for country in group.countries
    }
    assert assigned == {
        "LV": "group-1", "AT": "group-1", "RO": "group-1", "ES": "group-1", "SK": "group-1",
        "FI": "group-2", "DK": "group-2", "FR": "group-2", "CH": "group-2", "CZ": "group-2",
        "NL": "group-3", "PL": "group-3", "GB": "group-3", "IT": "group-3",
        "DE": "group-4", "BG": "group-4", "NO": "group-4", "BE": "group-4",
        "SE": "group-5", "HR": "group-5",
    }
    assert require_country("DE")[0].group_id == "group-4"
    with pytest.raises(ValueError, match="not assigned"):
        require_country("Германия")
    for excluded in ("RU", "LT", "TR", "US", "JP", "BST"):
        assert excluded not in assigned
        with pytest.raises(ValueError, match="not assigned"):
            require_country(excluded)


def test_group_specs_are_immutable_and_fail_closed_on_overlap_or_missing_groups():
    with pytest.raises(FrozenInstanceError):
        GROUPS[0].port = 13000
    with pytest.raises(ValueError, match="Exactly five"):
        validate_groups(GROUPS[:-1])
    overlap = list(GROUPS)
    first_countries = list(overlap[0].countries)
    first_countries[0] = first_countries[1]
    overlap[0] = replace(overlap[0], countries=tuple(first_countries))
    with pytest.raises(ValueError, match="20 unique"):
        validate_groups(tuple(overlap))
    duplicate_port = list(GROUPS)
    duplicate_port[1] = replace(duplicate_port[1], port=duplicate_port[0].port)
    with pytest.raises(ValueError, match="ports must be unique"):
        validate_groups(tuple(duplicate_port))
