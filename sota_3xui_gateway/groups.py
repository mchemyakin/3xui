from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

LOOPBACK_ADDRESS = "127.0.0.1"
GROUP_COUNT = 5
COUNTRY_COUNT = 20
VLESS_COUNT = 115
_GROUP_ID_PATTERN = re.compile(r"group-[1-5]")


@dataclass(frozen=True, slots=True)
class CountrySpec:
    country_id: str
    display_name: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Z]{2}", self.country_id):
            raise ValueError("country_id must be a stable ISO 3166-1 alpha-2 code")
        if not self.display_name:
            raise ValueError("Country display name must not be empty")


@dataclass(frozen=True, slots=True)
class GroupSpec:
    group_id: str
    port: int
    tag: str
    countries: tuple[CountrySpec, ...]
    listen: str = LOOPBACK_ADDRESS

    def __post_init__(self) -> None:
        if not _GROUP_ID_PATTERN.fullmatch(self.group_id):
            raise ValueError("Invalid stable group_id")
        if self.listen != LOOPBACK_ADDRESS:
            raise ValueError("Group listeners must bind to loopback")
        if not 1024 <= self.port <= 65535:
            raise ValueError("Group port is outside the unprivileged TCP range")
        if self.tag != f"sota-{self.group_id}":
            raise ValueError("Group tag must be derived from stable group_id")
        if not self.countries:
            raise ValueError("Group must contain countries")


GROUPS: tuple[GroupSpec, ...] = (
    GroupSpec(
        "group-1",
        12101,
        "sota-group-1",
        (
            CountrySpec("LV", "Латвия"),
            CountrySpec("AT", "Австрия"),
            CountrySpec("RO", "Румыния"),
            CountrySpec("ES", "Испания"),
            CountrySpec("SK", "Словакия"),
        ),
    ),
    GroupSpec(
        "group-2",
        12102,
        "sota-group-2",
        (
            CountrySpec("FI", "Финляндия"),
            CountrySpec("DK", "Дания"),
            CountrySpec("FR", "Франция"),
            CountrySpec("CH", "Швейцария"),
            CountrySpec("CZ", "Чехия"),
        ),
    ),
    GroupSpec(
        "group-3",
        12103,
        "sota-group-3",
        (
            CountrySpec("NL", "Нидерланды"),
            CountrySpec("PL", "Польша"),
            CountrySpec("GB", "Великобритания"),
            CountrySpec("IT", "Италия"),
        ),
    ),
    GroupSpec(
        "group-4",
        12104,
        "sota-group-4",
        (
            CountrySpec("DE", "Германия"),
            CountrySpec("BG", "Болгария"),
            CountrySpec("NO", "Норвегия"),
            CountrySpec("BE", "Бельгия"),
        ),
    ),
    GroupSpec(
        "group-5",
        12105,
        "sota-group-5",
        (
            CountrySpec("SE", "Швеция"),
            CountrySpec("HR", "Хорватия"),
        ),
    ),
)

EXPECTED_VLESS_COUNTS: Mapping[str, int] = MappingProxyType({
    "group-1": 15,
    "group-2": 16,
    "group-3": 25,
    "group-4": 26,
    "group-5": 33,
})
EXCLUDED_COUNTRY_IDS = frozenset({"RU", "LT", "TR"})


def validate_groups(groups: tuple[GroupSpec, ...] = GROUPS) -> None:
    if len(groups) != GROUP_COUNT:
        raise ValueError("Exactly five device groups are required")
    group_ids = [group.group_id for group in groups]
    if len(set(group_ids)) != GROUP_COUNT or set(group_ids) != {
        f"group-{index}" for index in range(1, GROUP_COUNT + 1)
    }:
        raise ValueError("Group identities must be group-1 through group-5")
    if len({group.port for group in groups}) != GROUP_COUNT:
        raise ValueError("Group ports must be unique")
    if len({group.tag for group in groups}) != GROUP_COUNT:
        raise ValueError("Group tags must be unique")
    country_ids = [
        country.country_id for group in groups for country in group.countries
    ]
    if len(country_ids) != COUNTRY_COUNT or len(set(country_ids)) != COUNTRY_COUNT:
        raise ValueError("The five groups must contain 20 unique countries")
    if set(country_ids) & EXCLUDED_COUNTRY_IDS:
        raise ValueError("Excluded countries cannot be assigned to a group")
    if set(EXPECTED_VLESS_COUNTS) != set(group_ids):
        raise ValueError("Expected VLESS profile does not match group identities")
    if sum(EXPECTED_VLESS_COUNTS.values()) != VLESS_COUNT:
        raise ValueError("Expected VLESS profile must contain 115 servers")


def require_group(group_id: str) -> GroupSpec:
    try:
        return GROUP_BY_ID[group_id]
    except KeyError as exc:
        raise ValueError("Unknown group_id") from exc


def require_country(country_id: str) -> tuple[GroupSpec, CountrySpec]:
    try:
        group = GROUP_BY_COUNTRY_ID[country_id]
    except KeyError as exc:
        raise ValueError("Country is not assigned to a device group") from exc
    country = next(
        item for item in group.countries if item.country_id == country_id
    )
    return group, country


validate_groups()
GROUP_BY_ID: Mapping[str, GroupSpec] = MappingProxyType({
    group.group_id: group for group in GROUPS
})
GROUP_BY_COUNTRY_ID: Mapping[str, GroupSpec] = MappingProxyType({
    country.country_id: group for group in GROUPS for country in group.countries
})
