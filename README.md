# Sota 3x-ui Gateway installer and converter

This repository contains a pinned native 3x-ui installer and an offline converter for existing Sota Export Web ZIP archives. It does **not** include Sota Export Web, contact Sota, install sing-box, or configure a live VPN upstream.

## Install on a clean Ubuntu 24.04 amd64 host

The repository is private except while installation/tests are performed. Tag `v1.0.3` and its source archive assets must exist before users run this command.

```bash
wget -O install_3xui.sh https://raw.githubusercontent.com/mchemyakin/3xui/v1.0.3/install.sh && bash install_3xui.sh
```

Run as root. Any cloud/network firewall must already permit the selected TCP ports; the installer does not change firewall rules. The installer:

1. Downloads and SHA-256-verifies the `v1.0.3` source archive before installing it.
2. Downloads official 3x-ui `v3.11.0` and verifies its pinned SHA-256 digest.
3. Installs the native `/usr/local/x-ui` layout without running a third-party installer.
4. Generates a strong random admin username/password, random panel base path, and random raw/JSON subscription paths.
5. Creates a self-signed HTTPS certificate containing the server IPv4 SAN.
6. Uses admin TCP `18443`, subscription TCP `18444`, and reserves TCP `38443` for a future AUTO inbound. All three are checked for conflicts before installation.
7. Installs the converter under `/opt/sota-3xui-gateway` with its own Python venv.
8. Performs admin login, authenticated API, HTTPS, and unauthorized-request checks before printing access details.

The generated password is printed once after health checks. Access details are also stored in `/etc/x-ui/install-result.env` with mode `600`. The self-signed certificate requires an explicit browser/client trust decision. No AUTO inbound, client, live upstream, or direct user route is created.

Set `XUI_SERVER_IP` when the public IPv4 is not directly assigned to the default route. Ports can be changed before installation:

```bash
XUI_SERVER_IP=203.0.113.10 \
XUI_ADMIN_PORT=18443 XUI_SUBSCRIPTION_PORT=18444 XUI_AUTO_PORT=38443 \
bash install_3xui.sh
```

`203.0.113.10` above is documentation-only; replace it with the host's actual public IPv4. Do not use `XUI_ALLOW_NON_PUBLIC_IP` outside an isolated test.

## Existing installations and admin reset

A normal rerun preserves the existing database, credentials, users, subscriptions, HWID state, inbounds, and routing. It performs health checks and does not reset or upgrade the panel.

To explicitly reset **only** the admin username/password:

```bash
bash install_3xui.sh --reset-admin
```

The new random credentials are printed after login verification and the result file is replaced. No user or HWID reset is performed. There is no full-state reset flag.

## Offline converter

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

This removes panel users, subscriptions, and generated credentials. Back up first if they are needed. The installer does not modify the system Xray binary, firewall, routing, Docker, Sota Export Web, or unrelated services.

## Tests and CI

```bash
python -m pip install -e ".[test]"
pytest
bash -n install.sh
```

Tests use only fake credentials and documentation IP addresses. GitHub Actions runs pytest, shell syntax checks, and a fresh Ubuntu 24.04 systemd-container installation smoke with no real VPN traffic. The smoke exercises the official 3x-ui download, checksum, native service, converter installation, HTTPS health checks, and empty-inbound invariant using a locally packaged source archive.

Not covered by CI: a public browser's trust flow, real upstream VPN connectivity, and upgrades/resets on arbitrary existing production panels. Those require separate explicit testing; they are not claimed as live-tested here.

## Release packaging

Pushing a `v*` tag runs `.github/workflows/release.yml`. It uses `git archive` to create `3xui-<version>-source.tar.gz`, writes `<archive>.sha256`, and uploads both to the matching GitHub release. The root installer expects exactly those assets.
