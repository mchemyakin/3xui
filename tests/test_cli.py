import json
import os
import zipfile

import pytest

from sota_3xui_gateway.cli import (
    NORMALIZED_GENERATION_FORMAT,
    convert_archive,
    main,
)
from sota_3xui_gateway.gateway import build_gateway
from sota_3xui_gateway.sources import SotaProvider
from sota_3xui_gateway.state import GenerationStore
from tests.conftest import TEST_VLESS_UUID, local_document, make_snapshots, write_sotaexport


def write_archive(path, gateway, integration):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("sing-box-gateway.json", json.dumps(gateway))
        archive.writestr("3x-ui-gateway.json", json.dumps(integration))


def test_cli_converts_existing_archive_and_preserves_server_tags(tmp_path, fake_generation):
    gateway, integration = build_gateway(fake_generation)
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


def test_cli_command_entrypoint(tmp_path, fake_generation, capsys):
    gateway, integration = build_gateway(fake_generation)
    source = tmp_path / "command.zip"
    write_archive(source, gateway, integration)

    result = main([str(source), "--output-dir", str(tmp_path / "command-output")])

    assert result == 0
    output = capsys.readouterr().out
    assert "sing-box-gateway.json" in output
    assert "3x-ui-gateway.json" in output
    assert "xray-outbounds.json" in output


def test_cli_rejects_missing_gateway_configs(tmp_path, fake_generation):
    gateway, integration = build_gateway(fake_generation)
    source = tmp_path / "missing.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("sing-box-gateway.json", json.dumps(gateway))

    with pytest.raises(ValueError, match="3x-ui-gateway.json"):
        convert_archive(source, tmp_path / "output")


def test_cli_rejects_malformed_json_and_bad_zip(tmp_path, fake_generation):
    gateway, integration = build_gateway(fake_generation)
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


def test_cli_rejects_duplicate_server_tags(tmp_path, fake_generation):
    gateway, integration = build_gateway(fake_generation)
    first = next(outbound for outbound in gateway["outbounds"] if outbound["type"] == "vless")
    duplicate = dict(first)
    gateway["outbounds"].append(duplicate)
    source = tmp_path / "duplicate.zip"
    write_archive(source, gateway, integration)

    with pytest.raises(ValueError, match="tags must be unique"):
        convert_archive(source, tmp_path / "output")


def test_cli_default_and_offline_dry_run_make_no_network_or_state_changes(
    tmp_path, fake_generation, monkeypatch, capsys
):
    calls = []

    def forbidden_load(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("Sota network adapter must not be called")

    monkeypatch.setattr(SotaProvider, "load", forbidden_load)
    assert main([]) == 0
    assert "Offline Sota" in capsys.readouterr().out

    source = tmp_path / "local.json"
    source.write_text(json.dumps(local_document(fake_generation)), encoding="utf-8")
    state_root = tmp_path / "dry-state"
    result = main([
        "import-local", str(source), "--state-root", str(state_root), "--dry-run"
    ])

    assert result == 0
    assert calls == []
    assert not state_root.exists()
    status = json.loads(capsys.readouterr().out)
    assert status["staged"] is False
    assert status["groups"] == 5
    assert status["countries"] == 20
    assert status["vless"] == 20
    assert TEST_VLESS_UUID not in json.dumps(status)


def test_cli_full_offline_provider_switch_generate_activate_and_rollback(
    tmp_path, fake_generation, capsys
):
    state_root = tmp_path / "state"
    local_path = tmp_path / "local.json"
    local_path.write_text(json.dumps(local_document(fake_generation)), encoding="utf-8")

    assert main([
        "import-local", str(local_path), "--state-root", str(state_root),
        "--generation-id", "local-1",
    ]) == 0
    capsys.readouterr()
    store = GenerationStore(state_root)
    assert store.active_id() is None

    generated_dir = tmp_path / "generated"
    assert main([
        "generate", "--state-root", str(state_root), "--generation-id", "local-1",
        "--output-dir", str(generated_dir),
    ]) == 0
    assert (generated_dir / "sing-box-gateway.json").is_file()
    integration_text = (generated_dir / "3x-ui-gateway.json").read_text(encoding="utf-8")
    assert TEST_VLESS_UUID not in integration_text
    assert "test-public-key" not in integration_text
    assert "192.0.2." not in integration_text
    assert store.active_id() is None
    capsys.readouterr()

    assert main(["activate", "--state-root", str(state_root), "local-1"]) == 0
    capsys.readouterr()
    assert store.active_id() == "local-1"

    switched = make_snapshots(revision="offline-r2")
    export_dir = tmp_path / "sotaexport"
    write_sotaexport(export_dir, switched)
    assert main([
        "import-sotaexport", str(export_dir), "--state-root", str(state_root),
        "--generation-id", "cache-2",
    ]) == 0
    capsys.readouterr()
    assert store.active_id() == "local-1"
    cached = store.load_snapshots("cache-2")
    assert {snapshot["provider"] for snapshot in cached.values()} == {"sotaexport-cache"}
    assert len(cached) == 5

    assert main(["activate", "--state-root", str(state_root), "cache-2"]) == 0
    capsys.readouterr()
    assert store.active_id() == "cache-2"
    assert main(["rollback", "--state-root", str(state_root)]) == 0
    pointer = json.loads(capsys.readouterr().out)
    assert pointer["active"] == "local-1"
    assert pointer["previous"] == "cache-2"

    assert main(["status", "--state-root", str(state_root)]) == 0
    status_text = capsys.readouterr().out
    status = json.loads(status_text)
    assert status["active_generation"] == "local-1"
    assert status["active"]["groups"] == 5
    assert status["active"]["countries"] == 20
    assert TEST_VLESS_UUID not in status_text
    assert "test-public-key" not in status_text
    assert "192.0.2." not in status_text
    assert "offline-r1" not in status_text


def test_cli_stage_normalized_generation_and_generate_dry_run(
    tmp_path, fake_generation, capsys
):
    document = {
        "format": NORMALIZED_GENERATION_FORMAT,
        "snapshots": [snapshot.to_dict() for snapshot in fake_generation],
    }
    source = tmp_path / "generation.json"
    source.write_text(json.dumps(document), encoding="utf-8")
    state_root = tmp_path / "state"

    assert main([
        "stage", str(source), "--state-root", str(state_root),
        "--generation-id", "normalized-1",
    ]) == 0
    capsys.readouterr()
    output_dir = tmp_path / "not-written"
    assert main([
        "generate", "--state-root", str(state_root), "--generation-id", "normalized-1",
        "--output-dir", str(output_dir), "--dry-run",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["generated"] is False
    assert not output_dir.exists()


def test_failed_import_preserves_active_generation(tmp_path, fake_generation, capsys):
    state_root = tmp_path / "state"
    store = GenerationStore(state_root)
    store.stage("local-1", fake_generation)
    store.activate("local-1")
    malformed = tmp_path / "malformed.json"
    malformed.write_text('{"format":"local-vless-v1","groups":[]}', encoding="utf-8")

    assert main([
        "import-local", str(malformed), "--state-root", str(state_root),
        "--generation-id", "broken-2",
    ]) == 1
    assert store.active_id() == "local-1"
    assert not (state_root / "generations" / "broken-2").exists()
    assert "error:" in capsys.readouterr().err


def test_refresh_sota_is_an_explicit_offline_error(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(
        SotaProvider,
        "load",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    assert main(["refresh-sota"]) == 1
    assert calls == []
    error = capsys.readouterr().err
    assert "external exporter adapter" in error
    assert "offline" in error
