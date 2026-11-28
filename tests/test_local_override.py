import copy
import json
from pathlib import Path

import pytest

from sota_3xui_gateway.groups import GROUPS
from sota_3xui_gateway.local_override import (
    LocalXrayOverride,
    apply_local_xray_override,
    override_xray_template,
    render_local_xray_config,
)
from sota_3xui_gateway.xui import XuiError

FAKE_LINK = (
    "vless://00000000-0000-4000-8000-000000000001@192.0.2.50:443"
    "?type=tcp&security=reality&flow=xtls-rprx-vision&sni=example.test"
    "&fp=chrome&pbk=fake-public-key&sid=0123456789abcdef#fake"
)


def fake_override(tmp_path):
    source = tmp_path / "local.vless"
    source.write_text(FAKE_LINK + "\n", encoding="utf-8")
    return LocalXrayOverride(
        group_id="group-3",
        listen="127.0.0.1",
        port=12120,
        vless_file=source,
    )


def fake_template():
    return {
        "log": {"loglevel": "warning", "preserved": True},
        "outbounds": [
            {
                "tag": f"{group.tag}-xray",
                "protocol": "socks",
                "settings": {
                    "servers": [{
                        "address": group.listen,
                        "port": group.port,
                        "users": [],
                    }]
                },
            }
            for group in GROUPS
        ] + [{"tag": "foreign", "protocol": "freedom", "settings": {"keep": True}}],
        "routing": {
            "rules": [{"type": "field", "outboundTag": "foreign", "domain": ["example.internal"]}],
            "preserved": [1, 2, 3],
        },
    }


def test_render_local_xray_config_contains_only_fake_vless(tmp_path):
    override = fake_override(tmp_path)

    config = render_local_xray_config(override)

    assert config["log"] == {"access": "none", "error": "", "loglevel": "warning"}
    assert config["inbounds"] == [{
        "tag": "local-socks",
        "listen": "127.0.0.1",
        "port": 12120,
        "protocol": "socks",
        "settings": {"auth": "noauth", "udp": False},
    }]
    assert len(config["outbounds"]) == 1
    outbound = config["outbounds"][0]
    assert outbound["protocol"] == "vless"
    assert outbound["settings"]["vnext"][0]["address"] == "192.0.2.50"
    assert outbound["settings"]["vnext"][0]["users"][0]["flow"] == "xtls-rprx-vision"
    assert outbound["streamSettings"]["security"] == "reality"
    assert outbound["streamSettings"]["network"] == "tcp"
    assert "observatory" not in config
    assert "healthCheck" not in json.dumps(config)


def test_override_changes_only_selected_group_socks_server(tmp_path):
    override = fake_override(tmp_path)
    template = fake_template()
    expected = copy.deepcopy(template)
    expected["outbounds"][2]["settings"]["servers"][0]["port"] = 12120

    candidate = override_xray_template(template, override)

    assert candidate == expected
    assert template == fake_template()
    assert candidate["routing"] == template["routing"]
    assert candidate["outbounds"][-1] == template["outbounds"][-1]


def test_template_api_apply_tests_candidate_before_update_and_preserves_test_url(tmp_path):
    override = fake_override(tmp_path)
    template = fake_template()
    events = []

    class FakeApi:
        def get_xray_template(self):
            events.append("get")
            return copy.deepcopy(template), "https://example.test/generate_204"

        def update_xray_template(self, candidate, test_url):
            events.append(("update", candidate, test_url))

    def runner(arguments):
        events.append(("test", list(arguments)))
        candidate = json.loads(Path(arguments[-1]).read_text(encoding="utf-8"))
        assert candidate["outbounds"][2]["settings"]["servers"][0]["port"] == 12120
        return ""

    result = apply_local_xray_override(FakeApi(), override, runner)

    assert result == {
        "group_id": "group-3",
        "listen": "127.0.0.1",
        "port": 12120,
        "changed": True,
        "applied": True,
    }
    assert events[0] == "get"
    assert events[1][0] == "test"
    assert events[2][0] == "update"
    assert events[2][2] == "https://example.test/generate_204"
    assert events[2][1]["outbounds"][:2] == template["outbounds"][:2]
    assert events[2][1]["outbounds"][3:] == template["outbounds"][3:]


def test_override_rejects_reserved_listener_and_unexpected_current_route(tmp_path):
    override = fake_override(tmp_path)
    with pytest.raises(XuiError):
        LocalXrayOverride("group-3", 12102, override.vless_file)

    template = fake_template()
    template["outbounds"][2]["settings"]["servers"][0]["port"] = 12102
    with pytest.raises(XuiError):
        override_xray_template(template, override)


def test_manifest_round_trip_contains_no_vless_secrets(tmp_path):
    override = fake_override(tmp_path)
    manifest = tmp_path / "override.json"
    manifest.write_text(json.dumps(override.to_dict()), encoding="utf-8")

    loaded = LocalXrayOverride.load(manifest)

    assert loaded == override
    assert FAKE_LINK not in manifest.read_text(encoding="utf-8")
    assert "fake-public-key" not in manifest.read_text(encoding="utf-8")
