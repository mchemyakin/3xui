import argparse
import json
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from sota_3xui_gateway.xray import vless_to_xray

GATEWAY_MEMBER = "sing-box-gateway.json"
INTEGRATION_MEMBER = "3x-ui-gateway.json"
XRAY_MEMBER = "xray-outbounds.json"
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON contains a duplicate object key")
        result[key] = value
    return result


def _read_member(archive: zipfile.ZipFile, name: str) -> dict[str, Any]:
    matches = [item for item in archive.infolist() if item.filename == name]
    if len(matches) != 1:
        raise ValueError(f"Archive must contain exactly one {name}")
    item = matches[0]
    if item.is_dir() or item.flag_bits & 0x1 or item.file_size > MAX_MEMBER_BYTES:
        raise ValueError(f"Archive member {name} is empty, encrypted, or too large")
    try:
        value = json.loads(archive.read(item), object_pairs_hook=_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Archive member {name} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Archive member {name} must contain a JSON object")
    return value


def _validate_gateway(gateway: dict[str, Any], integration: dict[str, Any]) -> None:
    if not isinstance(gateway.get("inbounds"), list) or not isinstance(gateway.get("outbounds"), list):
        raise ValueError("sing-box gateway is missing inbounds or outbounds")
    if not isinstance(gateway.get("route"), dict):
        raise ValueError("sing-box gateway is missing route configuration")
    if integration.get("schema_version") != 1 or not isinstance(integration.get("listeners"), list):
        raise ValueError("3x-ui gateway has an unsupported schema or no listeners")
    xray = integration.get("xray")
    if not isinstance(xray, dict):
        raise ValueError("3x-ui gateway is missing Xray settings")
    if not isinstance(xray.get("outbounds"), list) or not isinstance(xray.get("routing"), dict):
        raise ValueError("3x-ui gateway is missing Xray outbounds or routing")
    if not isinstance(xray["routing"].get("rules"), list):
        raise ValueError("3x-ui gateway is missing Xray routing rules")


def convert_archive(input_zip: Path, output_dir: Path) -> tuple[Path, Path, Path]:
    try:
        with zipfile.ZipFile(input_zip) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_ARCHIVE_BYTES:
                raise ValueError("Archive is too large")
            gateway = _read_member(archive, GATEWAY_MEMBER)
            integration = _read_member(archive, INTEGRATION_MEMBER)
    except zipfile.BadZipFile as exc:
        raise ValueError("Input is not a valid Sota Export Web ZIP archive") from exc

    _validate_gateway(gateway, integration)
    outbounds = []
    tags = set()
    for outbound in gateway["outbounds"]:
        if not isinstance(outbound, dict):
            raise ValueError("Gateway outbounds must be JSON objects")
        tag = outbound.get("tag")
        if not isinstance(tag, str) or not tag:
            raise ValueError("Every gateway outbound must have a non-empty tag")
        if tag in tags:
            raise ValueError("Gateway outbound tags must be unique")
        tags.add(tag)
        if outbound.get("type") == "vless":
            try:
                outbounds.append(vless_to_xray(outbound, tag))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("A VLESS per-server config is malformed or unsupported") from exc
    if not outbounds:
        raise ValueError("Gateway contains no VLESS per-server configs")

    documents = {
        GATEWAY_MEMBER: gateway,
        INTEGRATION_MEMBER: integration,
        XRAY_MEMBER: {"outbounds": outbounds},
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary = []
    try:
        for name, document in documents.items():
            with tempfile.NamedTemporaryFile(dir=output_dir, prefix=f".{name}.", delete=False) as handle:
                path = Path(handle.name)
                temporary.append(path)
                os.chmod(path, 0o600)
                handle.write(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True).encode())
                handle.write(b"\n")
        destinations = []
        for path, name in zip(temporary, documents, strict=True):
            destination = output_dir / name
            os.replace(path, destination)
            os.chmod(destination, 0o600)
            destinations.append(destination)
        return tuple(destinations)
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sota-3xui-convert",
        description="Convert an existing Sota Export Web ZIP without network access.",
    )
    parser.add_argument("input_zip", type=Path, help="Existing Sota Export Web ZIP")
    parser.add_argument("-o", "--output-dir", type=Path, required=True, help="Output directory")
    args = parser.parse_args(argv)
    try:
        outputs = convert_archive(args.input_zip, args.output_dir)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"conversion failed: {exc}\n")
    for output in outputs:
        print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
