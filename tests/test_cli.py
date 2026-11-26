import json
import os
import zipfile

import pytest

from sota_3xui_gateway.cli import convert_archive, main
from sota_3xui_gateway.gateway import build_gateway


def write_archive(path, gateway, integration):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("sing-box-gateway.json", json.dumps(gateway))
        archive.writestr("3x-ui-gateway.json", json.dumps(integration))


def test_cli_converts_existing_archive_and_preserves_server_tags(tmp_path, fake_api):
    gateway, integration = build_gateway(fake_api)
    source = tmp_path / "source.zip"
    write_archive(source, gateway, integration)

    outputs = convert_archive(source, tmp_path / "output")

    assert [path.name for path in outputs] == [
        "sing-box-gateway.json",
        "3x-ui-gateway.json",
        "xray-outbounds.json",
    ]
    assert json.loads(outputs[0].read_text(encoding="utf-8")) == gateway
    assert json.loads(outputs[1].read_text(encoding="utf-8")) == integration
    converted = json.loads(outputs[2].read_text(encoding="utf-8"))["outbounds"]
    expected_tags = [outbound["tag"] for outbound in gateway["outbounds"] if outbound["type"] == "vless"]
    assert [outbound["tag"] for outbound in converted] == expected_tags
    assert all(outbound["protocol"] == "vless" for outbound in converted)
    if os.name == "posix":
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in outputs)


def test_cli_command_entrypoint(tmp_path, fake_api, capsys):
    gateway, integration = build_gateway(fake_api)
    source = tmp_path / "command.zip"
    write_archive(source, gateway, integration)

    result = main([str(source), "--output-dir", str(tmp_path / "command-output")])

    assert result == 0
    output = capsys.readouterr().out
    assert "sing-box-gateway.json" in output
    assert "3x-ui-gateway.json" in output
    assert "xray-outbounds.json" in output


def test_cli_rejects_missing_gateway_configs(tmp_path, fake_api):
    gateway, integration = build_gateway(fake_api)
    source = tmp_path / "missing.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("sing-box-gateway.json", json.dumps(gateway))

    with pytest.raises(ValueError, match="3x-ui-gateway.json"):
        convert_archive(source, tmp_path / "output")


def test_cli_rejects_malformed_json_and_bad_zip(tmp_path, fake_api):
    gateway, integration = build_gateway(fake_api)
    malformed = tmp_path / "malformed.zip"
    with zipfile.ZipFile(malformed, "w") as archive:
        archive.writestr("sing-box-gateway.json", "{not-json")
        archive.writestr("3x-ui-gateway.json", json.dumps(integration))
    with pytest.raises(ValueError, match="not valid JSON"):
        convert_archive(malformed, tmp_path / "output")

    invalid = tmp_path / "invalid.zip"
    invalid.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="not a valid"):
        convert_archive(invalid, tmp_path / "output")


def test_cli_rejects_duplicate_server_tags(tmp_path, fake_api):
    gateway, integration = build_gateway(fake_api)
    first = next(outbound for outbound in gateway["outbounds"] if outbound["type"] == "vless")
    duplicate = dict(first)
    gateway["outbounds"].append(duplicate)
    source = tmp_path / "duplicate.zip"
    write_archive(source, gateway, integration)

    with pytest.raises(ValueError, match="tags must be unique"):
        convert_archive(source, tmp_path / "output")
