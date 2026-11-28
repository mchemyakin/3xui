import os
import shutil
from pathlib import Path

from sota_3xui_gateway.cli import main as gateway_cli


def _set_sidecar_permissions(output_dir: Path) -> None:
    gateway = output_dir / "sing-box-gateway.json"
    shutil.chown(output_dir, user="root", group="sotagateway")
    os.chmod(output_dir, 0o750)
    shutil.chown(gateway, user="root", group="sotagateway")
    os.chmod(gateway, 0o640)


def main() -> int:
    output_dir = Path("/etc/sota-sing-box")
    result = gateway_cli([
        "generate",
        "--state-root",
        str(Path("/var/lib/sota-3xui-gateway")),
        "--output-dir",
        str(output_dir),
    ])
    if result != 0:
        return result
    _set_sidecar_permissions(output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
