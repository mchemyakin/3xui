# Sota 3x-ui Gateway installer and offline tools

This repository contains a pinned native 3x-ui installer, the root helper and sidecar units, Sota Control under `sota_export_web/`, and offline gateway/conversion tools. Installation performs no Sota export, probe, group/inbound/client creation, or VPN sidecar start.

## Install on a clean Ubuntu 24.04 amd64 host

The repository is private except while installation/tests are performed. Tag `v1.0.25` and its source archive assets must exist before users run this command.

```bash
wget -O install_3xui.sh https://raw.githubusercontent.com/mchemyakin/3xui/v1.0.25/install.sh && bash install_3xui.sh
```

Run as root. Any cloud/network firewall must already permit the selected TCP ports; the installer does not change firewall rules. The installer:

1. Downloads and SHA-256-verifies the `v1.0.25` source archive, including `sota_export_web`, before installing it.
2. Downloads official 3x-ui `v3.11.0`, verifies its pinned SHA-256 digest, installs the native `/usr/local/x-ui` layout, and completes its HTTPS/API health checks first.
3. Generates persistent random admin credentials and random panel/subscription paths only on a fresh install. The certificate contains the server IPv4 SAN.
4. Uses admin TCP `18443`, subscription TCP `18444`, and reserves TCP `38443` for a future AUTO inbound without creating that inbound.
5. Installs the helper under `/opt/sota-3xui-gateway`, its state directories, `sotagateway`/`control` security, and the protected Unix socket units. The socket is `root:control` mode `0660`; only the `sotaexport` service account is accepted.
6. Installs SHA-256-pinned sing-box `1.12.12` and a custom Xray binary copied from the verified official 3x-ui archive. Their hardened units are installed, but neither sidecar is enabled or started by the installer.
7. Installs Sota Control last from the checked `sota_export_web/deploy/install_public.sh`. Its backend listens only on `127.0.0.1:8000`; Caddy provides HTTPS Basic auth on TCP `8444` and injects the persistent proxy token. Installation verifies direct-backend token rejection, unauthenticated Caddy rejection, and authenticated proxy success.
8. Stores all passwords, access paths, and tokens only in root-only files. They are never printed to stdout. Existing x-ui credentials/database/clients/state, Sota Control HWID/password/proxy token, and sidecar state are preserved on a normal rerun.

The 3x-ui result is `/etc/x-ui/install-result.env` mode `600`; Sota Control uses `/etc/sota-export-web/install-result.env` mode `600`. Self-signed certificates require an explicit browser/client trust decision. No Sota export, probe, group, inbound, client, live upstream, or direct user route is created. Swap, routing, and firewall configuration are not changed.

Set `XUI_SERVER_IP` when the public IPv4 is not directly assigned to the default route. Ports can be changed before installation:

```bash
XUI_SERVER_IP=203.0.113.10 \
XUI_ADMIN_PORT=18443 XUI_SUBSCRIPTION_PORT=18444 XUI_AUTO_PORT=38443 \
bash install_3xui.sh
```

`203.0.113.10` above is documentation-only; replace it with the host's actual public IPv4. Do not use `XUI_ALLOW_NON_PUBLIC_IP` outside an isolated test.

Sota Control is installed by default. Set `SOTA_ADMIN_INSTALL=0` to skip only its application, backend, and Caddy installation; official 3x-ui, the helper, pinned binaries, and control socket are still installed. The opt-out does not disable or remove an already installed Sota Control instance.

## Existing installations and admin reset

A normal rerun preserves the existing database, credentials, users, subscriptions, HWID state, inbounds, and routing. It performs health checks and does not reset or upgrade the panel. Helper code is updated from the verified source archive without touching x-ui state; existing sing-box/custom Xray services are not restarted. Sota Control keeps its device ID, password hash/result, proxy token, and TLS material.

To explicitly reset **only** the admin username/password:

```bash
bash install_3xui.sh --reset-admin
```

The new random credentials are written to the root-only result file after login verification and are not printed. No user or HWID reset is performed. There is no full-state reset flag. Sota Control has a separate explicit `SOTA_RESET_PASSWORD=1` reset; it is not triggered by `--reset-admin`.

## Offline five-group gateway

`build_gateway()` accepts exactly five `NormalizedSnapshot` objects, one for each entry in `groups.py`. The fixed mapping covers 20 European countries and five loopback SOCKS listeners:

| Group | TCP port | Countries |
| --- | ---: | --- |
| `group-1` | `12101` | LV, AT, RO, ES, SK |
| `group-2` | `12102` | FI, DK, FR, CH, CZ |
| `group-3` | `12103` | NL, PL, GB, IT |
| `group-4` | `12104` | DE, BG, NO, BE |
| `group-5` | `12105` | SE, HR |

Each group selector contains only its own country selectors, and each country selector contains only its own VLESS REALITY TCP/raw nodes. Selector tags, listener ports, and defaults are deterministic when snapshots or their input entries are reordered. Duplicate source tags are deterministically namespaced. Russia, Lithuania, Turkey, non-European entries, bridges, and `Лучший сервер` are excluded by the source mapping. Hysteria2 is not included.

There is no AUTO/`urltest`, Observatory, probe URL, health-check interval, or background health check. Private/localhost destinations and the RU domain suffixes `.ru`, `.рф`, and `.su` remain direct. Trusted source RU rule sets can be retained through the optional `routing_sources` argument; their downloads use `direct`. These rules do not provide a Russian upstream, and no separate RKN server is implemented.

Python API example using only a local document:

```python
from pathlib import Path

from sota_3xui_gateway.gateway import build_gateway
from sota_3xui_gateway.sources import LocalVlessProvider
from sota_3xui_gateway.state import GenerationStore

snapshots = LocalVlessProvider(Path("local.json")).load_all()
gateway, integration = build_gateway(snapshots)
store = GenerationStore(Path("state"))
store.stage("offline-r1", snapshots)  # staging does not activate
store.activate("offline-r1")          # activation is always explicit
```

The expected cached profile is 115 VLESS nodes distributed as 15/16/25/26/33 across groups 1–5. Use `--require-115` or `validate_generation(..., expected_vless_profile=True)` when that exact cache profile is required; smaller fake generations remain useful for offline tests.

## Offline staging, generation, activation, and rollback

With no arguments, the CLI prints help and performs no I/O or network operation. Imports and rendering are offline by default:

```bash
# Import an existing local export; no Sota refresh is performed.
sota-3xui-convert import-sotaexport /path/to/sotaexport \
  --state-root /path/to/state --generation-id cache-r1 --require-115

# Or import local-vless-v1. --dry-run validates without creating state.
sota-3xui-convert import-local /path/to/local.json \
  --state-root /path/to/state --generation-id local-r1 --dry-run

# A complete normalized-generation-v1 document can also be staged directly.
sota-3xui-convert stage /path/to/generation.json \
  --state-root /path/to/state --generation-id normalized-r1

# Render any complete staged generation, or the active one by default.
sota-3xui-convert generate --state-root /path/to/state \
  --generation-id local-r1 --output-dir /path/to/output

# Pointer changes are separate, explicit operations.
sota-3xui-convert activate --state-root /path/to/state local-r1
sota-3xui-convert status --state-root /path/to/state
sota-3xui-convert rollback --state-root /path/to/state
sota-3xui-convert rollback --state-root /path/to/state cache-r1
```

If `--generation-id` is omitted during import/stage, a deterministic content-based ID is used. Staging requires all five groups and is atomic. A failed import does not change the active generation. Generation writes `sing-box-gateway.json` and `3x-ui-gateway.json` without activating anything. Private files are mode `600` and the output/state directories are mode `700`; the sing-box configuration contains upstream credentials, while the integration document and `status` output do not. Status reports only generation IDs, provider names, blocked providers, and aggregate group/country/VLESS counts.

`activate` and `rollback` change only the generation pointer. They do not copy files, restart services, or modify a production panel. A provider marked blocked in core state cannot be activated or selected as a rollback target. `refresh-sota` deliberately returns an error; the bundled Sota Control exporter runs only after an explicit web-form request, never during installation or offline CLI operations. `SotaProvider` remains the explicit adapter interface for an externally supplied exporter. There are no automatic full exports, retries, or network fallbacks.

`tools/generate_sidecar.py` is an offline entrypoint that renders the active staged generation into `/etc/sota-sing-box`. It leaves the integration document root-only, then sets the directory to `root:sotagateway` mode `750` and the sing-box configuration to `root:sotagateway` mode `640` so the unprivileged service can read it. The supplied systemd unit validates that configuration with `sing-box check` before starting and uses `Restart=no`; it installs no timer or automatic refresh.

## Explicit 3x-ui reconciliation

`xui.py` provides a separate, production-capable reconciliation API. Nothing in this section runs during import, generation, provider switching, activation, installation, or tests. The only network transport is the 3x-ui loopback HTTPS API; TLS verification is disabled only for that loopback self-signed endpoint. API calls are sequential and are never retried automatically.

The declarative plan contains exactly five public VLESS REALITY TCP inbounds, one per group, on TCP `18501`–`18505`. Their display remarks are `group-1` through `group-5`; legacy `sota-3xui-group-N` remarks remain recognized without changing the managed mapping. Core client emails deliberately remain `sota-3xui-group-N-client`. Original core clients use flow `xtls-rprx-vision`; after the explicit legacy-core migration, empty or additional-only inbounds are normal and are not repopulated. The fixed REALITY target for new managed inbounds is `www.google.com:443` with server name `www.google.com`; this is a configuration choice, not a claim that active target probing was performed. Existing unmanaged inbounds and port conflicts are left untouched. Unknown managed fields are tolerated and retained, but any managed value drift, duplicate, unexpected managed remark, or extra client stops the operation.

Client UUIDs and subscription IDs are local 3x-ui identities, not Sota UUIDs or HWIDs. On the first explicit apply only, the installed `/usr/local/x-ui/bin/xray x25519` generates each missing REALITY keypair and cryptographic randomness generates UUID, subscription ID, and short ID. They are persisted in `/var/lib/sota-3xui-gateway/xui/clients.json` with directory mode `700` and file mode `600`. Reopening state, rebuilding a generation, switching providers, and no-op applies do not regenerate them. Deleting this state would orphan managed inbounds and is deliberately not a recovery operation. `client.remove_legacy_core` is the explicit safe alternative: after SQLite/config/state backup it deletes only exact `sota-3xui-group-N-client` entries through the official API, preserves inbounds and additional clients, marks each persistent state `client_removed=true`, and removes legacy subscription URLs. REALITY keypairs, UUIDs, and subscription IDs remain only in root-only tombstones so subsequent plans do not recreate clients. Verification follows each deletion, partial progress can be resumed explicitly, and ambiguous API failures are never blindly retried. `client.move_additional_to_group` migrates an existing additional identity to any dynamic managed group while preserving UUID/subId and client fields. It validates every duplicate, attaches the existing global ClientRecord to the target through `panel/api/clients/{email}/attach`, verifies it, and detaches all source numeric IDs through `panel/api/clients/{email}/detach`. `clients/del` and `inbounds/update` are never called for this migration, so UUID/subId and traffic are preserved. The persistent group changes only after exactly-one-target verification, and regenerates additional subscriptions using trusted raw/json prefixes and target public metadata (subscription domain/port, VLESS public port, REALITY public key, short ID, and SNI). Backups include SQLite/config/additional state, other clients and routes are untouched, and partial progress can be resumed without blind retry. `AdditionalClientState` also supports persistent `group_ids` for official multi-group attachments while retaining `group_id` as primary. `client.list` aggregates all attachments of one UUID/subId into a single DTO with primary `group_id` and actual `group_ids`. `client.sync_additional_attachments` only verifies the exact requested attachments through read-only official APIs and persists that list after backup; it performs no attach/detach/add/delete/update mutations and does not change subIds or subscription documents. Legacy single-group additional states remain compatible.

First generate an integration document offline, then inspect the sanitized API diff:

```bash
sota-3xui-convert generate --state-root /var/lib/sota-3xui-gateway \
  --output-dir /etc/sota-sing-box

# Reads credentials without echoing them and performs login plus inbound-list only.
# It creates no state, keys, files, inbounds, backups, or Xray changes.
sota-3xui-convert xui-plan \
  --state-root /var/lib/sota-3xui-gateway \
  --integration /etc/sota-sing-box/3x-ui-gateway.json \
  --env-file /etc/x-ui/install-result.env

# A separate explicit command performs changes. It was not run by the development tests.
sota-3xui-convert xui-apply \
  --state-root /var/lib/sota-3xui-gateway \
  --integration /etc/sota-sing-box/3x-ui-gateway.json \
  --env-file /etc/x-ui/install-result.env \
  --xray-config /usr/local/x-ui/bin/config.json \
  --database /etc/x-ui/x-ui.db \
  --backup-root /var/lib/sota-3xui-gateway/backups
```

Before the first mutation, apply uses SQLite `Connection.backup()` on the live database (not a file copy that could be inconsistent with WAL) and backs up the full Xray template into a mode-`700` timestamped directory. It then creates only missing managed inbounds, rereads their **actual** inbound tags, and merges five managed SOCKS outbounds for `127.0.0.1:12101`–`12105` plus routing rules. Existing outbounds, routing rules, unknown fields, and their relative order are preserved; only managed tags are replaced. Direct upstream `xray-outbounds.json` entries are not accepted as a bypass around group SOCKS.

A changed full Xray configuration is written to a temporary mode-`600` file and must pass installed `xray run -test -config <file>` before the real config is replaced. A failed test leaves the previous Xray config and subscription file untouched; panel additions already made are not automatically deleted. Apply does not restart `x-ui` or alter firewall rules, so deployment must explicitly validate and coordinate any required service reload. Raw and JSON subscription URLs are written only to root-only `/var/lib/sota-3xui-gateway/xui/subscriptions.json`; URLs, UUIDs, subscription IDs, private keys, credentials, and secret API payloads are excluded from CLI results and sanitized errors. `--subscription-file` can override that path.

The deployment Python API is:

```python
from sota_3xui_gateway.xui import (
    XuiApi, XuiConnection, XuiStateStore, reconcile_xui,
)

connection = XuiConnection.from_env()  # or from_env(None) for XUI_* environment only
store = XuiStateStore("/var/lib/sota-3xui-gateway/xui")  # accepts Path too
result = reconcile_xui(
    XuiApi(connection), integration,
    state_store=store, connection=connection,
    dry_run=True,                 # no persistent mutation
)
# Repeat with dry_run=False only as an explicit deployment action.
```

For a partial rollback, `rollback_created_inbounds(api, integration, store, created_group_ids)` first verifies the complete managed state and then deletes only the selected managed API IDs. `remove_managed_xray_groups(config, integration, created_group_ids)` removes only the corresponding managed outbound/rule namespaces while retaining foreign objects. Use only `created_groups` from the same apply, and validate any rendered rollback config with Xray before installing it. If other configuration may have changed since apply, prefer these namespace operations over wholesale restoration; the matching database/config backup is available for an explicitly coordinated full recovery. Neither rollback helper deletes unmanaged inbounds, clients, outbounds, or rules.

## Local Xray upstream override

`local_override.py` supports replacing one managed group SOCKS upstream with a separate local Xray VLESS REALITY TCP sidecar without changing XUI inbounds, clients, UUIDs, subscription IDs, routing rules, or other group outbounds. It uses the official `panel/api/xray` template API and validates the complete candidate with installed `xray run -test` before updating the template.

Store a secret-free manifest such as the following in root-only state; the referenced VLESS file remains a separate mode-`600` private input:

```json
{
  "schema_version": 1,
  "group_id": "group-3",
  "listen": "127.0.0.1",
  "port": 12120,
  "vless_file": "/var/lib/sota-3xui-gateway/import/local.vless"
}
```

The deployment API is:

```python
from sota_3xui_gateway.local_override import (
    LocalXrayOverride, apply_local_xray_override, render_local_xray_config,
)
from sota_3xui_gateway.xui import XrayRunner

override = LocalXrayOverride.load("/root-only/local-override.json")
sidecar_config = render_local_xray_config(override)  # write with root-only permissions
result = apply_local_xray_override(api, override, XrayRunner())
```

The override port must be loopback, unprivileged, and distinct from every managed group and public inbound port. The existing managed outbound must match its expected original listener, which prevents applying an override on top of unexpected drift. No local override is required by the helper or created by default. `local_override.py` remains an optional library for a separately managed deployment; it has no required group, port, manifest, service, or health check.

Reapply the override after any later `xui-apply` that regenerates managed SOCKS outbounds. The local VLESS file is never embedded in the manifest, CLI result, repository, or XUI client state.

## Root admin-panel helper

`helper_server.py` exposes the admin backend only on the Unix stream socket `/run/sota-3xui-helper/control.sock`; it opens no TCP listener. The socket is owned by `root:control` with mode `0660`, and `SO_PEERCRED` additionally requires the fixed `sotaexport` UID. Add only that service account to the supplementary `control` group. The web application must not receive direct read access to `/var/lib/sota-3xui-gateway`, `/etc/x-ui`, or subscription files.

Deploy the supplied units after installing the Python package and creating the existing `sotaexport` account:

```bash
groupadd --system --force control
usermod -a -G control sotaexport
install -m 644 deploy/sota-3xui-helper.socket /etc/systemd/system/
install -m 644 deploy/sota-3xui-helper.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sota-3xui-helper.socket sota-3xui-helper.service
```

The protocol is one request per connection: a four-byte big-endian length followed by a JSON object `{ "version": 1, "id": "web-request-id", "method": "system.status", "params": {} }`. Responses use the same framing and contain `{ "id": ..., "ok": true, "result": ... }` or a sanitized `{ "id": ..., "ok": false, "error": { "code": ..., "message": ... } }`. Payloads are not logged. Mutations accept an optional bounded `operation_id` in `params`; a repeated ID replays its stored sanitized result, while reuse with different parameters fails.

Available methods are `broker.server.list`, `broker.server.create`, `broker.client.list`, `broker.client.create`, `broker.client.attach`, `broker.client.detach`, `broker.client.update`, `broker.client.revoke`, `broker.token.list`, `broker.token.create`, `broker.token.rotate`, `broker.token.revoke`, `broker.render`, `system.status`, `upstream.catalog`, `generation.import`, `generation.import_pool`, `generation.delete`, `pool.clear`, `generation.apply`, `generation.rollback`, `selection.set`, `client.list`, `client.create`, `client.set_enabled`, `client.delete`, `client.remove_legacy_core`, `client.move_additional_to_group`, `client.sync_additional_attachments`, `subscription.list`, `subscription.reveal`, `backup.list`, `backup.create`, `backup.export`, `backup.import`, `backup.delete`, `service.restart`, `latency.status`, `latency.refresh`, `latency.settings_get`, `latency.settings_set`, `inbound.rename_display`, `inbound.set_sni`, `inbound.sync_dynamic_routes`, `device.list`, `device.provision`, `device.start`, `device.stop`, `device.login`, `device.connect`, `device.disconnect`, `device.check`, `device.set_idle`, `device.bind_proxy`, `group.list`, `group.catalog`, `group.create`, `group.update`, `group.delete`, and `group.auto_enable_all`, `custom.list`, `custom.import`, `custom.update`, and `custom.delete`. The new web panel is upstream-only: legacy client/subscription methods remain for compatibility, while users manage clients directly in 3x-ui. `node.test` deliberately returns `unsupported`; there are no AUTO routes, systemd timers, or automatic full-pass retries. Generation apply/rollback and selection changes render and validate sing-box offline, back up state, atomically install only the sidecar configuration, restart only `sota-sing-box`, and verify service state before finalizing persistent state. They do not call generic XUI reconciliation and preserve existing routes and every client identity. Only legacy `sota-sing-box` and optional `sota-xray-poland` names can be explicitly restarted; the Poland service is not required and may be absent, while `x-ui` is status-only. Subscription secrets are returned only by an explicit `subscription.reveal` call. `inbound.rename_display` backs up and migrates legacy display remarks to `group-N` through full official inbound updates without changing clients, emails, tags, ports, UUIDs, or subscription IDs.

The explicitly enabled latency scheduler persists `/var/lib/sota-3xui-gateway/latency-cache.json` with mode `600`. It schedules one full cached-gateway pass at a uniform random interval, never runs immediately at service startup or settings save, and allows no overlapping jobs. `latency.settings_get`/`latency.settings_set` expose scheduler enablement plus independent `direct_interval_*` and `proxy_interval_*` ranges. Direct accepts 300–604800 seconds, proxy accepts 60–604800 seconds, and both default to 3600/10800. Legacy manifests keep their active range while the inactive route receives defaults. Reversed bounds are swapped and equal bounds are allowed. Active-range edits and route switches choose a new persistent future next run without probing; inactive-range edits preserve the current next run. Proxy intervals of exactly 60 seconds are explicitly supported without any guarantee against service bans. Disabling the scheduler does not disable manual refresh. A pass uses port 443, then port 80 for results of at least 50 ms or errors, a 600 ms overall timeout per connect, up to three sequential attempts, and the median of successful samples. Direct uses 16 gateway workers and the VLESS proxy route uses 4 workers to avoid proxy overload; attempts and 600 ms timeouts are unchanged. Sanitized infrastructure stages `proxy_connect`, `proxy_auth`, `proxy_protocol`, and `proxy_timeout` are exposed as `proxy_error_stage` in refresh results and `last_proxy_error_stage` in status without host or credentials. No application payload to targets, TLS, HTTP proxy, UDP, ICMP, daemon RPC, fresh subscription download, or route change is used. VPN-connected and explicitly blocked-provider states skip probing. Failed attempts retain the last successful value. The cache and per-generation root-only `latency-targets.json` files are never exposed through the socket; catalog entries contain only `ms`, `last_tested`, sanitized `status`, and top-level `route_mode`. `latency.refresh` requires `confirm:true` and performs one pass without a full-pass retry. `LatencyTargetStore.write_provider()` is the offline adapter for populating targets for an existing active generation from a known local cache.

The latency proxy route accepts only `vless://`; external `socks5://` settings are rejected. Legacy SOCKS5 manifests are migrated once to `route_mode=direct`: the sidecar is stopped and the secret is deleted while direct intervals are preserved. The local loopback SOCKS protocol remains only an implementation detail of the isolated VLESS sidecar. It supports no-auth and username/password authentication plus IPv4, IPv6, and remote-DNS domain CONNECT targets. Proxy TCP connection, greeting, authentication, and CONNECT are included in the same 600 ms per-target-connect deadline. When configured, every proxy pass uses SOCKS5. A preflight proxy failure persists `route_mode=direct` and `fallback_active=true`, retains credentials, and permits exactly one immediate direct full pass with `fallback_from_proxy=true`; no proxy retry occurs. A later circuit failure cancels queued work, persists the same fallback state, and returns sanitized `proxy_error` without an immediate duplicate direct pass. Subsequent runs use the direct interval, and there is no automatic return to proxy. `latency.settings_set` accepts `route_mode:"proxy"` for explicit re-enable only while credentials remain configured, or `route_mode:"direct"` to clear the fallback flag. High node latency, VPN-active state, and blocked providers never trigger a fallback pass. The URL is stored only in root-only `helper/latency-proxy.json` mode `600`; `helper/latency-settings.json`, operation results, DTO, and logs contain no host or credentials. Cache stores only route mode and a SHA-256 profile fingerprint. Changing direct/proxy profiles clears route-specific measurements and bad/good streaks, so auto and quarantine never consume another route's good values. Settings/status expose only sanitized `fallback_active` and optional `last_proxy_error` (`proxy_preflight_failed` or `proxy_circuit_failed`); refresh results include `fallback_from_proxy`.

Dynamic upstream layout is stored per generation in root-only `helper/group-layouts.json`. The original five groups migrate with their current selections, ports, core inbounds, and client identities unchanged. Administrators can create additional stable `group-N` layouts, assign any nodes to any group, reuse a country across groups, and leave nodes unassigned. A node cannot belong to two groups. Group IDs, loopback listeners, and public ports are immutable; new ports are allocated from `12106`/`18506` while skipping existing reserved ports. `require_115` remains only an optional source-import profile check and does not constrain the number of custom groups. When no generation is active yet, `generation.import` stages the five static groups with empty membership so every imported node starts unassigned, and `generation.apply` accepts `expected_active_id:null` for exactly that first activation; stale conflicts are still raised when the active ID does not match.

`group.create` creates a managed VLESS REALITY inbound with `settings.clients=[]` through the official API, a persistent REALITY keypair, and a managed loopback SOCKS Xray route. If no generation exists, it first creates a synthetic empty `pool-empty` generation without Sota snapshots, so Custom-only groups are available before the first export/import. It creates no core client, UUID, subscription ID, or core email for the new group. Existing inbounds, ports, clients, and any optional local overrides are preserved. Creation performs backup, official-API verification, full candidate Xray static validation, and atomic config installation. Every managed dynamic group receives a routing rule `{type:"field", inboundTag:[actual inbound.tag], outboundTag:"sota-group-N-xray"}` before unmanaged catch-all rules. Creation and custom/Sota/auto selection apply both outbounds and rules through the official Xray template API with read-back verification; actual tags such as `in-18506-tcp` are never hardcoded. `inbound.sync_dynamic_routes` is the production repair for missing managed rules and preserves other rules and clients. `group.update` changes only display name, membership, and per-group auto settings; it does not edit ports, IDs, inbounds, or clients. `group.delete` is allowed for every managed group, including the original static group-1 through group-5, with explicit `confirm:true`: it removes the group's managed inbound through the official API delete, removes the managed `sota-group-N-xray` outbound and routing rule through the static-tested official template update with read-back, returns its nodes to the unassigned pool, removes any device binding, and deletes the device's container and state directory (the HWID/machine-id is destroyed, so a later provision creates a new device). A failed mutation restores the original template and recreates a deleted inbound from its complete pre-delete snapshot, preserving its original clients and REALITY keypair without requiring a `reality` entry in the group layout; restoration is verified by read-back and does not update other groups' inbounds, clients, or keypairs. Generation import copies layout membership by stable `node_id`, leaving newly introduced nodes unassigned. `inbound.set_sni` validates a hostname (never an IP/URL), updates only that group's `serverNames`, `dest`, and `target` through the official inbound update API with backup/read-back, preserves clients and REALITY keypairs, and makes subsequent broker keys use the selected SNI. Existing external keys must be refreshed after a change.

Cached auto failover is configurable per group and defaults to enabled for every newly created dynamic group; existing layouts retain their setting until an explicit `group.update`. After a scheduled/manual latency cache commit, a current server is considered bad after two consecutive full passes with an error or latency of at least 400 ms. Candidates must have a successful cached result of at most 250 ms and be at least 150 ms better than the current numeric result; the lowest cached result wins. Switches have a six-hour cooldown, never automatically return to the immediately previous server, and use the same check/backup/atomic-install/restart/recovery path as manual selection. Manual selection disables auto until it is explicitly re-enabled. `group.auto_enable_all` enables auto for every current group with one backup and one atomic layout write, preserving all routing fields and requiring no render, sing-box check, or restart. Auto evaluation never starts probes, URLTest, Observatory, or other health checks.

Per-generation/node quarantine is stored beside the dynamic layout and copied to imported generations by stable `node_id`. Two consecutive bad full passes (attempt error or latency of at least 400 ms) quarantine a node; two consecutive successful passes at most 250 ms recover it. Results of 251–399 ms reset both node-level streaks without changing enabled state. Catalog servers expose `enabled`, `disabled`, `bad_streak`, `good_streak`, `disabled_since`, and sanitized `last_change_reason`; these streaks are separate from the group auto streak. Quarantined nodes remain visible as `disabled`, are excluded from selectors and auto/manual candidates, and cannot be silently re-enabled by membership updates. A selected node without an enabled good replacement remains active as `degraded`, and quarantine never removes the last available node. Auto replacement is selected before the old node is quarantined; recovery does not bypass the no-auto-return invariant. Multi-group transitions share one candidate/backup/check/restart and failed deployment restores both configuration and persistent state.

## VLESS latency sidecar

Latency proxy settings accept only `vless://` TCP/xHTTP/gRPC REALITY links and `route_mode=direct|proxy`, where proxy means the isolated VLESS sidecar. `proxy.scheme` is `vless` or `null`. VLESS uses an isolated Xray sidecar at `/etc/sota-xray-latency/config.json` with one authenticated loopback SOCKS listener on `127.0.0.1:13080`, UDP disabled, one VLESS outbound, and no freedom/TUN/URLTest/Observatory or public listener. The official probe algorithm remains unchanged: 600 ms per connect, ports 443/80, strict early result below 50 ms, median of up to three attempts, and four proxy workers. Schema2 secrets retain VLESS data and separately generated local SOCKS credentials with mode `0600`; those credentials are unrelated to the VLESS UUID and are reused on restart. Sidecar start/restart occurs only after static validation, atomic install/read-back, and service verification. Unchanged configs are not restarted. Direct/fallback stops the sidecar, and clear removes secret/config. Preflight sidecar failure permits one immediate direct pass; midpass circuit falls back only on a later schedule with no automatic proxy return. All-target-ambiguous failures do not commit cache or trigger auto/quarantine. `proxy.scheme` and sanitized sidecar state are visible in settings/status without host or credentials. `deploy/sota-xray-latency.service` runs as `sotalatency` with `Restart=no`; install.sh creates the user, binary, private directories, and unit but does not enable or start it.

## Device lifecycle

`device.provision` validates an existing managed group and runs the packaging `provision.sh` plus compose `create.sh` without starting the container, logging in, or connecting. Independent machine-id and device state are preserved; `group.create(create_device=true)` uses the same no-start path. Access keys are accepted only as secret input or a mode-`0600` key file, stored root-only and redacted from operation fingerprints/results/logs. `device.start` starts only the container; `device.login` never prints key material and starts a created/stopped container before explicit activation without enabling VPN Connect; `device.connect` performs one exact-server connection and verifies the actual loopback listener. `device.disconnect` and `device.stop` preserve state. `device.check` performs one sanitized HTTPS check and returns ok/http status/latency/stage. `device.list` exposes only running/authenticated/connected/proxy/server/last-check metadata plus `auto_stop`, `idle_seconds`, and sanitized `last_activity`. `device.set_idle` validates and backs up per-group settings without starting or stopping the device immediately. Auto-stop defaults to `auto_stop=true` and 900 seconds; zero disables it, with a minimum nonzero value of 60 seconds. `device.start` records start time for grace. The production watchdog runs every 60 seconds, counts only established Local proxy TCP connections (never pings), and stops a device only after both start grace and the configured idle period expire without established connections. Machine-id and connection state are preserved. Dynamic proxy ports follow `group-4=2080`, `group-1..3=2080+N`, and `group-N>=5=2079+N`, including `group-6=2085`, with uniqueness and range validation.

## Official device local proxy binding

`device.bind_proxy` binds provisioned official Docker devices to managed groups using host-network Local proxies on `127.0.0.1`: group-1=2081, group-2=2082, group-3=2083, group-4=2080, group-5=2084. Other ports are rejected. It requires separate `devices/<device_id>/metadata.json` with successful provisioned and connected state plus the expected loopback proxy endpoint, never reads or exposes HWID, and changes only that group's managed SOCKS outbound through the static-tested official Xray template API and sets `sockopt.domainStrategy="UseIPv4"` for the official Local proxy while preserving other sockopt fields. Actual inbound routing rules, other groups, clients, keypairs, and ports are preserved. The root-only `helper/device-proxies.json` schema2 manifest contains a list of independent bindings with device/group/country and public proxy endpoint only; legacy singular group-4 manifests remain readable without duplication. Bound groups use `auto_select=false` and `manual_override=true`; manual helper selection returns `conflict`, while auto enable/update/generation/custom paths preserve the external route. Status/catalog expose `device_binding` as a list of bindings with device ID, group, country, and loopback proxy endpoint. Unbind is not implemented.

## Custom VLESS upstreams

`custom.import` accepts one VLESS REALITY link for TCP, xHTTP, or gRPC. TCP supports optional flow; xHTTP requires path/host/fingerprint and gRPC requires serviceName/fingerprint. UUID, host, port, SNI, public key, short ID, network, and REALITY security are validated. Links are stored only in root-only `helper/custom-upstreams.json` mode `600`. Nodes receive persistent `custom-N` IDs. Sanitized DTO contains `custom=true`, display name, country, transport, stable tag, latency, quarantine state, and the actual VLESS endpoint `address` (IPv4, IPv6, or domain), but never full URL, port, UUID, public key, short ID, proxy, or credentials. Sota catalog addresses likewise come from the normalized outbound `server`, never from the separate latency listed/gateway address. Duplicate links are no-ops; `custom.update` edits only display metadata and `custom.delete` requires the node to be unassigned and non-selected in every staged generation.

Custom and Sota nodes can share a dynamic group, subject to the same unique-membership, latency, quarantine, and auto rules. They do not affect Sota generation counts or `require_115`, and custom membership survives generation import by stable node ID. Custom and pool hosts join the same direct/VLESS latency scheduler. Import creates no 3x-ui inbound: use `group.create` for an empty managed inbound, then assign nodes with `group.update`.

Selected custom nodes use the hardened `sota-xray-custom` sidecar instead of sing-box VLESS conversion. Each group receives a stable loopback listener from `12201`; a sidecar config contains only selected custom outbounds and loopback SOCKS listeners. TCP, xHTTP, and gRPC REALITY settings are rendered into Xray. The managed group outbound in the official Xray template switches between the custom listener and its original sing-box port, preserving other groups, clients, UUIDs, and subscription IDs. The coordinator statically tests sing-box, full template, and sidecar candidates, backs up all three configs, installs the sidecar, hot-applies the official template, restarts only whitelisted services, and restores all configs/state on failure. No URLTest, Observatory, or additional health checks are created. The custom sidecar config is root:sotagateway mode `640`, and its service uses `Restart=no`. Listeners belonging to groups outside the active layout are ignored, so Sota-only assignment does not depend on stale custom listeners or unnecessary Xray-template calls. Read-only 3x-ui preflight requests may reauthenticate once on an unsuccessful cached-session response; ordinary mutation validation errors are not retried.

## External config broker

`broker.client.list/create/attach/detach/update/revoke/delete` manage external client identities across dynamic groups. The web UI creates keys directly from a chosen group without requiring a panel/server record; legacy `broker.server.list/create` remain only for compatibility with existing state. Each client has one stable identity; additional groups share its UUID/subId through official add/attach/detach, never `inbounds.update` or `clients/del`. Create and mutations use SQLite/config/state backups, read-back verification, and explicit partial resume without blind retries. Client quotas use native `totalGB`, `expiryTime`, and `limitIp`, while multi-group traffic is reported once from the global ClientRecord rather than summed per inbound.

`broker.token.list/create/rotate/revoke` stores only SHA-256 token digests in root-only `broker-tokens.json`; raw tokens never enter helper responses or the operation journal. Tokens carry stable `token_id`, `export_id`, client, group/format scope, creation/expiry, and revocation metadata. Client revocation verifies the UUID/subscription identity of every remaining occurrence, disables it through the official update API even when the primary group was deleted, and revokes all tokens. If all managed inbounds are already gone, revocation still disables broker metadata and tokens without inventing an API target.

`broker.render` produces deterministic `raw`, `xray.json`, and `sing-box.json` documents in primary-first then sorted-group order. Render is read-only and fails closed on attachment/identity drift. It contains only the client UUID and public endpoint/SNI/REALITY public key/short ID/fingerprint/flow, with no Sota upstream UUIDs, HWID, private keys, selectors, or health checks. Public hosts and REALITY public parameters come from confirmed target-group metadata. Broker server/token state is root-only mode `0600` in `broker-servers.json` and `broker-tokens.json` under the helper state directory.

## Unassigned generation pools

`generation.import_pool` validates cached connection-list and sing-box outbound documents without invoking `GenerationStore` or the static five-group profile. The complete Sota export is stored as one unassigned pool with node/country/provider counts, `groups_created=0`, and `inbounds_created=0`; `require_115` is not accepted. Active generation routing, clients, inbounds, and probes are unchanged. `group.list` and `upstream.catalog` expose sanitized pool metadata and all pool nodes in `unassigned`. `group.create` can create an empty managed group and `group.update` can assign selected pool `node_ids`, including custom dynamic groups. Legacy five-group catalogs remain supported. Pool VLESS outbounds join dynamic selectors and latency targets only after explicit assignment.

`generation.delete` deletes staged snapshots/layout/selections. Explicit active deletion first removes each managed group through the normal backup/official-API path, then removes the active pointer and snapshots without activating another generation. `pool.clear` is a separate typed confirmation, refuses any assigned pool node in any generation, deploys a candidate without those credentials, and deletes the pool files. The web UI also supports unassigning selected nodes and deleting completed export jobs/ZIP archives.

## Backup export and import

`backup.export` streams a ZIP containing only the selected backup's database/config files and a manifest. `backup.import` validates archive names, duplicate entries, encryption, per-file/total size and writes a new `import-*` backup with mode `0600` files. Import adds the archive to the backup list but never replaces the live database or configuration automatically. `backup.delete` requires explicit confirmation and removes only the selected backup directory. The web UI supports selecting one backup for download, importing ZIP files up to 96 MiB, and deleting backups.

`generation.import_pool` creates an empty active generation shell when no generation exists, so the first imported pool remains visible and groups can be created immediately. It still creates no automatic groups or inbounds and leaves every node unassigned. Pool nodes expose the unique node tag as `display_name` and keep the country label separately as `country_display_name`.

`broker.client.delete` permanently removes every actual client occurrence through the official client-delete API, then removes broker metadata, additional subscription state, and related tokens. Missing/deleted group inbounds do not prevent final metadata cleanup.

## Offline ZIP converter

```bash
sota-3xui-convert /path/to/existing-export.zip --output-dir /path/to/output
```

The CLI accepts the canonical Sota Export Web ZIP contract containing:

- `sing-box-gateway.json`
- `3x-ui-gateway.json`

It produces those two validated documents plus `xray-outbounds.json` in the selected directory. Every generated file has mode `600`. The Xray document has the shape `{ "outbounds": [...] }` and contains native VLESS REALITY TCP outbounds.

Existing per-server outbound tags are preserved exactly. No new tag hash or routing algorithm is introduced. A separate Sota Export Web tag-hashing implementation is not present in this repository, so the converter deliberately rejects missing/ambiguous canonical configs instead of guessing tag identities. Malformed JSON, duplicate tags, duplicate archive members, missing VLESS configs, unsupported VLESS transports, and oversized/encrypted archives fail clearly.

Conversion is entirely offline and uses the pure `build_gateway`-produced archive contract plus `vless_to_xray`; gateway/routing logic is not duplicated in the CLI.

## Update and rollback

Updates are intentionally not rolling. Back up `/etc/x-ui` before any update and use a newer installer release with a newly pinned official 3x-ui version/digest. Rerunning this same installer does not replace the panel binaries. Review release notes before changing versions.

For a complete rollback of a fresh installation:

```bash
systemctl disable --now x-ui
rm -rf /usr/local/x-ui /etc/x-ui /var/log/x-ui /opt/sota-3xui-gateway
rm -f /etc/default/x-ui /etc/systemd/system/x-ui.service /usr/bin/x-ui /usr/local/bin/sota-3xui-convert
systemctl daemon-reload
systemctl reset-failed x-ui
```

These commands remove panel users, subscriptions, and generated credentials; back up first if they are needed. They do not remove helper, sidecar, or Sota Control units/state and are not a complete v1.0.25 uninstall. The installer does not modify the system Xray binary, firewall, routing, swap, or unrelated Docker projects.

## Five-device Docker fleet (group-1 through group-5)

The `devices/` packaging builds one uninitialized Ubuntu 24.04 image with the SHA-256-pinned official Sota Connect 1.8.11 DEB. Installation, build, provisioning, and Compose creation perform no Sota login, connection, API call, or probe. On a new Ubuntu 24.04 host, run from the repository root:

```bash
sudo bash devices/install-fleet.sh
```

The installer checks RAM, swap, current-boot OOM events, and disk space; installs Docker through the host's Ubuntu APT; copies the packaging to `/opt/sota-device-pilot`; verifies and builds the image; then provisions five independent states and creates five stopped Compose containers. It does not install a panel, Sota key, or public listener. Existing state, especially `group-4`, is reused without overwriting its machine identity. Never copy one device's state into another.

Each device has its own `/var/lib/sota-devices/group-N`, Compose project, container, HOME, keyring, and persistent daemon state. Direct lifecycle access is also available through `SOTA_DEVICE_ID`/`SOTA_DEVICE_PROXY_PORT`, but the fleet wrapper deliberately operates on exactly one device:

```bash
sudo bash /opt/sota-device-pilot/fleet.sh status group-4
sudo bash /opt/sota-device-pilot/fleet.sh start group-1
sudo bash /opt/sota-device-pilot/fleet.sh stop group-1
sudo bash /opt/sota-device-pilot/fleet.sh recreate group-1
```

Start and recreate require at least 128 MiB available RAM plus a conservative RAM/swap margin and refuse to proceed if a current-boot OOM signature is present. For one explicit low-memory pilot only, `SOTA_DEVICE_MIN_AVAILABLE_MB=80` may lower just the available-RAM floor to 80 MiB; values below 80 are rejected, while the combined `MemAvailable+SwapFree >= 2048 MiB` and OOM checks remain unchanged. Without this override the default remains 128 MiB, and the installer always uses 128 MiB. Recreate stops only the selected device, backs up its state, preserves identity, checks its proxy port, and starts only that device. The wrapper supplies no credentials and performs no GUI login/connect action; run it only during an explicitly authorized Sota operation because persisted official-client settings may resume activity.

The fleet uses **host networking** so each official client's loopback Local proxy is directly available on the host loopback. There are no Docker published ports, relay, or socat dependency. Manually configure every official client to use its assigned loopback-only address: `group-1`=`127.0.0.1:2081`, `group-2`=`127.0.0.1:2082`, `group-3`=`127.0.0.1:2083`, `group-4`=`127.0.0.1:2080`, and `group-5`=`127.0.0.1:2084`. Never use a public bind or reuse a port. Lifecycle scripts use the shared `device_proxy_port` mapping for port-collision and listener-scope checks without TCP probes. Existing `group-4` keeps both its identity and working port `2080`; no recreate or rebind is needed merely to adopt the fleet mapping.

Every device retains `cap_drop=ALL`, `no-new-privileges`, read-only rootfs, no privileged mode, `NET_ADMIN`, or TUN device, plus tmpfs `/run` and `/tmp`, 512 MiB memory, 0.5 CPU, 256 PIDs, log rotation, and `restart=no`. Roll out and validate one device at a time, and stop it after validation until the next explicitly approved run.

## Explicit GUI actions for one Docker device

`device_action.sh` adds fail-closed automation for an already provisioned device. It never starts actions periodically and uses a per-device action lock, the existing Xvfb display, xdotool, scrot, and Tesseract OCR. Start and stop only manage the container; login, connect, disconnect, and health checks require an already running container.

```bash
SOTA_DEVICE_ID=group-1 bash devices/device_action.sh start
SOTA_DEVICE_ID=group-1 bash devices/device_action.sh login < /root-only/access-key
SOTA_DEVICE_ID=group-1 bash devices/device_action.sh connect 'Finland'
SOTA_DEVICE_ID=group-1 bash devices/device_action.sh status
SOTA_DEVICE_ID=group-1 bash devices/device_action.sh check
SOTA_DEVICE_ID=group-1 bash devices/device_action.sh disconnect
SOTA_DEVICE_ID=group-1 bash devices/device_action.sh stop
```

Alternatively, `SOTA_DEVICE_ACCESS_KEY_FILE` can name an existing regular mode-`0600` key file. The key is never accepted as an argument or `SOTA_ACCESS_KEY` environment variable. It is committed to the device's separate `secrets/access-key` mode `0600`, typed through Docker exec stdin, and never included in action logs or metadata. A different saved key is rejected instead of replacing the device identity. OCR screenshots are mode-`0600` temporary files and are deleted after each read, including post-login captures. Subsequent login calls reuse authenticated state without another GUI login.

Connect requires an exact OCR line match for the server label, plus visual `Best server: off`, `Auto-connect: off`, and `Local proxy: on` markers. Defaults can be replaced with `SOTA_DEVICE_BEST_OFF_TEXT`, `SOTA_DEVICE_AUTOCONNECT_OFF_TEXT`, and `SOTA_DEVICE_LOCAL_PROXY_ON_TEXT` for the actual UI profile. Missing markers stop before Connect. Connect and Disconnect each perform at most one click; there is no retry loop. Actual listener discovery uses the official container PIDs and `ss -ltnpH`, requires exactly one loopback listener, and rejects a port different from the assigned fleet mapping before Connect. Runtime state files are mode `0600` and contain no access key or HWID.

`check` performs one HTTPS `https://www.gstatic.com/generate_204` request through the discovered proxy with a 5-second connect and 10-second total timeout. Output contains only `check_ok`, `http_status`, `latency_ms`, and a sanitized stage (`ok`, `proxy_connect`, `proxy_timeout`, `dns`, `tls`, `upstream_http`, or `network`). Curl stderr is private temporary state and is deleted. `check --ip-echo` adds one explicit `api.ipify.org` request; only that invocation prints the validated egress IP, while status stores only `ip_echo=present`.

Helper integration contract: `start`/`stop` need only `device_id`; `login` accepts the key only through stdin or the mode-`0600` file; `connect` additionally needs an exact server label and returns `connected`, `server`, and actual `proxy`; `disconnect` preserves identity; `check` returns the sanitized fields above; `status` returns running/login/connected/proxy/server/last-check without secrets. An existing `device.bind_proxy` call must use only successful actual listener metadata and the matching `device_id`, `group_id`, `country_id`, `proxy_port`, and explicit `confirm`. It must not use action metadata as a substitute for its own provisioning and route verification. These action flows are covered only by offline fake-GUI tests, not by a live official-client UI validation.

## Idle auto-stop for Docker devices

`device-idle.sh` is an optional watchdog, not an auto-start or reconnect mechanism. Every 60 seconds it inspects each running device once. It uses only `ss` listener/established state and official container PIDs: activity means an established downstream TCP connection whose local endpoint is the actual loopback proxy port. It never sends ping, HTTP, TLS, API, or other probes, and logs only device IDs and sanitized events, never peer/local IP addresses or HWID.

Per-device root-owned mode-`0600` config is `/var/lib/sota-devices/group-N/idle.conf`:

```ini
auto_stop=true
idle_seconds=900
```

Defaults when the file is missing are `auto_stop=true` and `idle_seconds=900`. Set `auto_stop=false` or `idle_seconds=0` to disable stopping. Nonzero intervals below 60 seconds, unknown fields, non-boolean `auto_stop`, non-numeric intervals, and non-`0600` config files are rejected without stopping the device. Established connections update `runtime/idle-last-activity` mode `0600`. Stop occurs only when both inactivity and Docker `StartedAt` grace reach the configured interval, so a newly started container always receives the full grace period. Stopped containers are ignored and an already completed stop is not repeated. Invalid time, missing proxy, or ambiguous ownership fails closed without stopping.

For a one-pass sanitized check without starting the service:

```bash
SOTA_DEVICE_IDLE_ONCE=1 SOTA_DEVICE_ID=group-4 \
  bash /opt/sota-device-pilot/device-idle.sh
```

The service is deliberately not installed or enabled by `install-fleet.sh`. After reviewing every `idle.conf`, deploy it explicitly:

```bash
sudo install -m 0644 deploy/sota-device-idle.service /etc/systemd/system/sota-device-idle.service
sudo systemctl daemon-reload
sudo systemctl enable --now sota-device-idle.service
```

The unit uses `/opt/sota-device-pilot/device-idle.sh`, one watchdog lock, `Restart=no`, `MemoryMax=64M`, `CPUQuota=5%`, `TasksMax=32`, no capabilities, and only Unix/netlink address families. It never changes machine-id, login state, credentials, or device state directories; it only invokes the existing `device_action.sh stop` for a running idle device. Helper/API integration should expose the same `auto_stop`, `idle_seconds`, `last_activity`, and sanitized `idle_stop` fields without peer addresses or identity values; enabling/disabling the watchdog is a separate explicit operation.

## Tests and CI

```bash
python -m pip install -e ".[test]"
pytest
bash -n install.sh devices/*.sh
```

Tests use only fake credentials and documentation IP addresses. GitHub Actions runs root and Sota Control pytest suites, shell/unit syntax checks, and a fresh Ubuntu 24.04 systemd-container installation smoke with no Sota exports or VPN traffic. The smoke exercises official 3x-ui, helper socket security, pinned sidecar binaries without service activation, Sota Control loopback/Caddy Basic-auth/proxy-token proofs, empty inbounds/clients, secret-free stdout, and persistent state across a normal rerun.

Not covered by CI: a public browser's trust flow, real upstream VPN connectivity, and upgrades/resets on arbitrary existing production panels. Those require separate explicit testing; they are not claimed as live-tested here.

## Release packaging

Pushing a `v*` tag runs `.github/workflows/release.yml`. It uses `git archive` to create `3xui-<version>-source.tar.gz`, explicitly verifies that the archive contains `sota_export_web/deploy/install_public.sh`, writes `<archive>.sha256`, and uploads both to the matching GitHub release. The root installer expects exactly those assets. The v1.0.25 version default is preparation only and does not itself create a tag or release.
