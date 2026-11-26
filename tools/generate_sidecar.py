import asyncio
import io
import json
import os
import zipfile
from pathlib import Path

from app.archive import build_archive
from app.device import load_or_create_device_id
from app.exporter import export_subscription


async def main():
    access_key = os.environ["SOTA_ACCESS_KEY"]
    device_id = load_or_create_device_id(Path("/var/lib/sota-export-web"))
    result = await export_subscription(access_key, device_id)
    archive = build_archive(result)
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        outputs = {
            "sing-box-gateway.json": (Path("/etc/sota-sing-box/gateway.json"), 0o640, "sotagateway"),
            "3x-ui-gateway.json": (Path("/root/sotareverse/analysis/3x-ui-gateway.json"), 0o600, None),
        }
        for name, (path, mode, group) in outputs.items():
            content = bundle.read(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            os.chmod(path, mode)
            if group:
                import pwd
                os.chown(path, 0, pwd.getpwnam(group).pw_gid)
    print(json.dumps({"gateways": len(result.records), "errors": len(result.errors)}))


asyncio.run(main())
