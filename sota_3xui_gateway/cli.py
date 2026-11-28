from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Iterable

from .gateway import build_gateway
from .groups import GROUPS
from .sources import (
    LOCAL_VLESS_FORMAT,
    LocalVlessProvider,
    SotaExportProvider,
    SourceError,
    snapshot_from_dict,
    validate_generation,
)
from .state import DEFAULT_STATE_ROOT, BlockedProviderError, GenerationStore, StateError
from .xray import vless_to_xray
from .xui import (
    DEFAULT_BACKUP_ROOT,
    DEFAULT_XRAY_CONFIG,
    DEFAULT_XUI_DATABASE,
    DEFAULT_XUI_ENV,
    XuiApi,
    XuiConnection,
    XuiError,
    XuiStateStore,
    reconcile_xui,
)

GATEWAY_MEMBER = "sing-box-gateway.json"
INTEGRATION_MEMBER = "3x-ui-gateway.json"
XRAY_MEMBER = "xray-outbounds.json"
NORMALIZED_GENERATION_FORMAT = "normalized-generation-v1"
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024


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


def _write_documents(
    output_dir: Path, documents: dict[str, dict[str, Any]]
) -> tuple[Path, ...]:
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(output_dir, 0o700)
    temporary = []
    try:
        for name, document in documents.items():
            with tempfile.NamedTemporaryFile(
                dir=output_dir, prefix=f".{name}.", delete=False
            ) as handle:
                path = Path(handle.name)
                temporary.append(path)
                os.chmod(path, 0o600)
                handle.write(
                    json.dumps(
                        document, ensure_ascii=False, indent=2, sort_keys=True
                    ).encode("utf-8")
                )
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
    return _write_documents(Path(output_dir), documents)


def load_sotaexport(
    export_dir: Path, *, require_115: bool = False
) -> tuple:
    provider = SotaExportProvider(Path(export_dir))
    snapshots = tuple(provider.load(group.group_id) for group in GROUPS)
    return validate_generation(snapshots, expected_vless_profile=require_115)


def load_local_vless(
    path: Path, *, require_115: bool = False
) -> tuple:
    snapshots = LocalVlessProvider(Path(path)).load_all()
    return validate_generation(snapshots, expected_vless_profile=require_115)


def _read_source_json(path: Path) -> Any:
    try:
        if path.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError("Source JSON file is too large")
        return json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_json_object
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Cannot read a valid generation JSON file") from exc


def load_normalized_generation(
    path: Path, *, require_115: bool = False
) -> tuple:
    document = _read_source_json(Path(path))
    if not isinstance(document, dict) or document.get("format") != NORMALIZED_GENERATION_FORMAT:
        raise ValueError("Stage input requires normalized-generation-v1 format")
    documents = document.get("snapshots")
    if not isinstance(documents, list):
        raise ValueError("normalized-generation-v1 requires a snapshots list")
    try:
        snapshots = tuple(snapshot_from_dict(item) for item in documents)
    except (AttributeError, TypeError) as exc:
        raise ValueError("Normalized generation contains an invalid snapshot") from exc
    return validate_generation(snapshots, expected_vless_profile=require_115)


def generation_summary(snapshots: Iterable) -> dict[str, Any]:
    ordered = tuple(snapshots)
    return {
        "groups": len(ordered),
        "countries": sum(len(snapshot.countries) for snapshot in ordered),
        "vless": sum(snapshot.vless_count for snapshot in ordered),
        "providers": sorted({snapshot.provider for snapshot in ordered}),
    }


def stage_generation(
    store: GenerationStore,
    generation_id: str,
    snapshots: Iterable,
) -> dict[str, Any]:
    ordered = validate_generation(snapshots)
    return store.stage(generation_id, ordered)


def load_staged_generation(
    store: GenerationStore, generation_id: str | None = None
) -> tuple:
    documents = store.load_snapshots(generation_id)
    snapshots = tuple(
        snapshot_from_dict(documents[group.group_id]) for group in GROUPS
    )
    return validate_generation(snapshots)


def render_generation(
    store: GenerationStore, generation_id: str | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    return build_gateway(load_staged_generation(store, generation_id))


def generate_files(
    store: GenerationStore,
    output_dir: Path,
    generation_id: str | None = None,
    *,
    dry_run: bool = False,
) -> tuple[Path, Path]:
    gateway, integration = render_generation(store, generation_id)
    if dry_run:
        return Path(output_dir) / GATEWAY_MEMBER, Path(output_dir) / INTEGRATION_MEMBER
    return _write_documents(
        Path(output_dir), {GATEWAY_MEMBER: gateway, INTEGRATION_MEMBER: integration}
    )


def sanitized_status(store: GenerationStore) -> dict[str, Any]:
    active_id = store.active_id()
    status: dict[str, Any] = {
        "schema_version": 1,
        "active_generation": active_id,
        "blocked_providers": sorted(store.blocked_providers()),
        "active": None,
    }
    if active_id is not None:
        status["active"] = generation_summary(load_staged_generation(store, active_id))
    return status


def refresh_sota() -> None:
    raise SourceError(
        "Sota refresh is unavailable: no external exporter adapter is installed; "
        "import an existing sotaexport offline instead"
    )


def deterministic_generation_id(snapshots: Iterable) -> str:
    digest = hashlib.sha256()
    for snapshot in validate_generation(snapshots):
        digest.update(
            json.dumps(
                snapshot.to_dict(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8")
        )
    return f"offline-{digest.hexdigest()[:16]}"


def _add_state_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)


def _add_import_options(parser: argparse.ArgumentParser) -> None:
    _add_state_root(parser)
    parser.add_argument("--generation-id")
    parser.add_argument("--require-115", action="store_true")
    parser.add_argument("--dry-run", action="store_true")


def _add_xui_options(parser: argparse.ArgumentParser, *, apply: bool) -> None:
    _add_state_root(parser)
    parser.add_argument("--integration", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=DEFAULT_XUI_ENV)
    if apply:
        parser.add_argument("--xray-config", type=Path, default=DEFAULT_XRAY_CONFIG)
        parser.add_argument("--database", type=Path, default=DEFAULT_XUI_DATABASE)
        parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
        parser.add_argument("--subscription-file", type=Path)


def _command_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sota-3xui-convert",
        description="Offline Sota generation staging and sing-box/3x-ui generation.",
    )
    subparsers = parser.add_subparsers(dest="command")

    sotaexport = subparsers.add_parser(
        "import-sotaexport", help="Import an existing local sotaexport directory"
    )
    sotaexport.add_argument("export_dir", type=Path)
    _add_import_options(sotaexport)

    local = subparsers.add_parser(
        "import-local", help=f"Import a local {LOCAL_VLESS_FORMAT} document"
    )
    local.add_argument("input_json", type=Path)
    _add_import_options(local)

    stage = subparsers.add_parser(
        "stage", help="Stage a complete normalized-generation-v1 document"
    )
    stage.add_argument("input_json", type=Path)
    _add_import_options(stage)

    generate = subparsers.add_parser(
        "generate", help="Render a staged generation without activating it"
    )
    _add_state_root(generate)
    generate.add_argument("--generation-id")
    generate.add_argument("--output-dir", type=Path, required=True)
    generate.add_argument("--dry-run", action="store_true")

    activate = subparsers.add_parser(
        "activate", help="Explicitly activate a complete staged generation"
    )
    _add_state_root(activate)
    activate.add_argument("generation_id")

    rollback = subparsers.add_parser(
        "rollback", help="Explicitly roll back to a previous or named generation"
    )
    _add_state_root(rollback)
    rollback.add_argument("generation_id", nargs="?")

    status = subparsers.add_parser(
        "status", help="Print sanitized active-generation metadata"
    )
    _add_state_root(status)

    xui_plan = subparsers.add_parser(
        "xui-plan", help="Read loopback XUI and print a sanitized non-mutating diff"
    )
    _add_xui_options(xui_plan, apply=False)

    xui_apply = subparsers.add_parser(
        "xui-apply", help="Explicitly back up and apply managed XUI/Xray changes"
    )
    _add_xui_options(xui_apply, apply=True)

    subparsers.add_parser(
        "refresh-sota", help="Explain the unavailable external Sota adapter"
    )
    return parser


def _legacy_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="sota-3xui-convert",
        description="Convert an existing Sota Export Web ZIP without network access.",
    )
    parser.add_argument("input_zip", type=Path, help="Existing Sota Export Web ZIP")
    parser.add_argument("-o", "--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        outputs = convert_archive(args.input_zip, args.output_dir)
    except (OSError, ValueError) as exc:
        print(f"conversion failed: {exc}", file=sys.stderr)
        return 1
    for output in outputs:
        print(output)
    return 0


def _run_import(args: argparse.Namespace, snapshots: tuple) -> int:
    generation_id = args.generation_id or deterministic_generation_id(snapshots)
    summary = generation_summary(snapshots)
    if not args.dry_run:
        store = GenerationStore(args.state_root)
        stage_generation(store, generation_id, snapshots)
    print(json.dumps({
        "generation_id": generation_id,
        "staged": not args.dry_run,
        **summary,
    }, ensure_ascii=False, sort_keys=True))
    return 0


def _run_xui(args: argparse.Namespace, *, dry_run: bool) -> int:
    integration = _read_source_json(args.integration)
    if not isinstance(integration, dict):
        raise ValueError("3x-ui integration must contain a JSON object")
    connection = XuiConnection.from_env(args.env_file)
    state_store = XuiStateStore(args.state_root / "xui")
    result = reconcile_xui(
        XuiApi(connection),
        integration,
        state_store=state_store,
        connection=connection,
        xray_config_path=getattr(args, "xray_config", DEFAULT_XRAY_CONFIG),
        database_path=getattr(args, "database", DEFAULT_XUI_DATABASE),
        backup_root=getattr(args, "backup_root", DEFAULT_BACKUP_ROOT),
        subscription_path=args.subscription_file if not dry_run else None,
        dry_run=dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = _command_parser()
    commands = {
        "import-sotaexport", "import-local", "stage", "generate", "activate",
        "rollback", "status", "refresh-sota", "xui-plan", "xui-apply",
    }
    if arguments and arguments[0] not in commands and arguments[0] not in {"-h", "--help"}:
        return _legacy_main(arguments)
    if not arguments:
        parser.print_help()
        return 0
    args = parser.parse_args(arguments)
    try:
        if args.command == "import-sotaexport":
            snapshots = load_sotaexport(args.export_dir, require_115=args.require_115)
            return _run_import(args, snapshots)
        if args.command == "import-local":
            snapshots = load_local_vless(args.input_json, require_115=args.require_115)
            return _run_import(args, snapshots)
        if args.command == "stage":
            snapshots = load_normalized_generation(
                args.input_json, require_115=args.require_115
            )
            return _run_import(args, snapshots)
        if args.command == "generate":
            store = GenerationStore(args.state_root)
            outputs = generate_files(
                store, args.output_dir, args.generation_id, dry_run=args.dry_run
            )
            print(json.dumps({
                "generation_id": args.generation_id or store.active_id(),
                "generated": not args.dry_run,
                "outputs": [str(path) for path in outputs],
            }, sort_keys=True))
            return 0
        if args.command == "activate":
            pointer = GenerationStore(args.state_root).activate(args.generation_id)
            print(json.dumps(pointer, sort_keys=True))
            return 0
        if args.command == "rollback":
            pointer = GenerationStore(args.state_root).rollback(args.generation_id)
            print(json.dumps(pointer, sort_keys=True))
            return 0
        if args.command == "status":
            print(json.dumps(
                sanitized_status(GenerationStore(args.state_root)),
                ensure_ascii=False,
                sort_keys=True,
            ))
            return 0
        if args.command == "xui-plan":
            return _run_xui(args, dry_run=True)
        if args.command == "xui-apply":
            return _run_xui(args, dry_run=False)
        if args.command == "refresh-sota":
            refresh_sota()
        parser.print_help()
        return 0
    except (OSError, ValueError, SourceError, StateError, BlockedProviderError, XuiError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
