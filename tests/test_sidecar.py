import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_sidecar_service_validates_once_and_never_restarts():
    unit = (ROOT / "deploy" / "sota-sing-box.service").read_text(encoding="utf-8")

    assert "ExecStartPre=/opt/sota-sing-box/sing-box check -c /etc/sota-sing-box/sing-box-gateway.json" in unit
    assert "ExecStart=/opt/sota-sing-box/sing-box run -c /etc/sota-sing-box/sing-box-gateway.json" in unit
    assert "Restart=no" in unit
    assert "Restart=on-failure" not in unit
    assert "RestartSec" not in unit
    assert not list((ROOT / "deploy").glob("*.timer"))


def test_sidecar_entrypoint_delegates_to_offline_staged_generation(monkeypatch):
    import sota_3xui_gateway.cli as cli

    calls = []
    permissions = []
    monkeypatch.setattr(cli, "main", lambda argv: calls.append(argv) or 0)
    namespace = runpy.run_path(str(ROOT / "tools" / "generate_sidecar.py"))
    monkeypatch.setitem(
        namespace["main"].__globals__, "_set_sidecar_permissions", permissions.append
    )

    assert namespace["main"]() == 0
    assert calls == [[
        "generate",
        "--state-root",
        str(Path("/var/lib/sota-3xui-gateway")),
        "--output-dir",
        str(Path("/etc/sota-sing-box")),
    ]]
    assert permissions == [Path("/etc/sota-sing-box")]
    source = (ROOT / "tools" / "generate_sidecar.py").read_text(encoding="utf-8")
    assert "SOTA_ACCESS_KEY" not in source
    assert "export_subscription" not in source
    assert "app." not in source


def test_sidecar_permissions_allow_only_group_read_access(monkeypatch):
    namespace = runpy.run_path(str(ROOT / "tools" / "generate_sidecar.py"))
    ownership = []
    modes = []
    monkeypatch.setattr(
        namespace["shutil"], "chown",
        lambda path, user, group: ownership.append((Path(path), user, group)),
    )
    monkeypatch.setattr(
        namespace["os"], "chmod", lambda path, mode: modes.append((Path(path), mode))
    )
    output = Path("/etc/sota-sing-box")

    namespace["_set_sidecar_permissions"](output)

    assert ownership == [
        (output, "root", "sotagateway"),
        (output / "sing-box-gateway.json", "root", "sotagateway"),
    ]
    assert modes == [(output, 0o750), (output / "sing-box-gateway.json", 0o640)]
