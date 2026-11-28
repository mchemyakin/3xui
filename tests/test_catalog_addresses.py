import json

import pytest

from sota_3xui_gateway.helper_sanitize import sanitized_endpoint_host
from tests.conftest import make_snapshots
from tests.test_custom import import_three
from tests.test_helper_api import helper_setup, request
from tests.test_helper_latency import cached_documents_with_gateway_targets


@pytest.mark.parametrize("host", [
    "192.0.2.10",
    "2001:db8::1",
    "edge.example.test",
    "xn--80ak6aa92e.test",
])
def test_endpoint_host_validation_accepts_ip_and_domain(host):
    assert sanitized_endpoint_host(host) == host


@pytest.mark.parametrize("host", [
    "",
    "192.0.2.1:443",
    "https://example.test",
    "example.test/path",
    "bad host.test",
    "bad_host.test",
    "x" * 254,
    "example.test\n",
])
def test_endpoint_host_validation_rejects_non_host_values(host):
    assert sanitized_endpoint_host(host) is None


def test_catalog_addresses_include_sota_custom_and_unassigned_without_other_secrets(helper_setup):
    helper = helper_setup[0]
    nodes = import_three(helper)

    catalog = helper.handle(request("group.list"))
    custom_list = helper.handle(request("custom.list"))

    assert catalog["ok"] is True
    servers = [
        server for group in catalog["result"]["groups"]
        for country in group["countries"] for server in country["servers"]
    ]
    assert {server["address"] for server in servers} == {"192.0.2.10"}
    assert {entry["address"] for entry in custom_list["result"]["upstreams"]} == {
        "192.0.2.11", "192.0.2.12", "192.0.2.13"
    }
    serialized = json.dumps(catalog) + json.dumps(custom_list)
    for secret in (
        "11111111-1111-4111-8111-111111111111",
        "00000000-0000-4000-8000-000000000001",
        "test-public-key",
        "fake-public-key",
        "vless://",
        "socks5://",
        '"uuid"',
        '"pbk"',
        '"sid"',
    ):
        assert secret not in serialized
    assert all("port" not in server for server in servers)
    assert all("port" not in entry for entry in custom_list["result"]["upstreams"])


def test_ipv6_and_domain_addresses_from_normalized_snapshots(helper_setup):
    helper = helper_setup[0]
    documents = [snapshot.to_dict() for snapshot in make_snapshots(revision="addresses")]
    first = documents[0]["countries"][0]["outbounds"][0]
    first["server"] = "2001:db8::5"
    second = documents[0]["countries"][1]["outbounds"][0]
    second["server"] = "edge.example.test"
    helper.generations.stage("address-generation", documents)

    catalog = helper._generation_layout_catalog("address-generation")

    servers = {
        server["node_id"]: server
        for group in catalog["groups"] for country in group["countries"]
        for server in country["servers"]
    }
    assert servers[first["tag"]]["address"] == "2001:db8::5"
    assert servers[second["tag"]]["address"] == "edge.example.test"
    assert helper._server_catalog("legacy-node", None, {})["address"] is None


def test_latency_listed_address_does_not_replace_vless_server(helper_setup, tmp_path):
    helper = helper_setup[0]
    records, outbounds = cached_documents_with_gateway_targets(tmp_path)
    imported = helper.handle(request("generation.import", {
        "connection_list": records,
        "sing_box_outbounds": outbounds,
        "generation_id": "address-vs-latency",
    }))
    assert imported["ok"] is True

    catalog = helper._generation_layout_catalog("address-vs-latency")
    servers = catalog["unassigned"]

    assert servers
    assert all(server["address"].startswith("198.51.100.") for server in servers)
    assert "192.0.2." not in json.dumps(catalog)
