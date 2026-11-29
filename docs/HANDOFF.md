# Sota Control — handoff

## Текущее состояние

- Сервер: production host (sanitized).
- Root-only backup latency settings создан в `/root/sota-latency-backups/<backup-id>`; точный id не публикуется.
- Helper pool+VLESS-only и web patch активны. Sota export state/generation не изменялись; подтверждено SHA-256 `active.json`.
- Предыдущий Sota export остаётся blocked: одна job завершилась `HTTP 408` на этапе profile, ZIP/pool import не выполнялись.

## Pool workflow и UI

- Pool import выполнен offline из уже существующего sanitized generation; access key и pool secrets не публикуются.
- Large list UI включает server-side pagination, country/status/latency filters, search и сохранение selection; идентификаторы upstream credentials в DTO не попадают.
- Device lifecycle/idle действия fail-closed и не запускают периодические network probes.
- Sota export HTTP 408 на этапе profile обрабатывается как blocked без retry, ZIP/pool import и Sota login не выполнялись.
- Broker admin mutation exemption ограничен authenticated admin route; public broker exports продолжают требовать scoped Bearer token и revocation checks.

## VLESS latency transport

- Явно предоставленный VLESS использован только для latency transport; URL, UUID, ключи и local auth не выводились.
- `latency.settings_set` выполнен через secure SSH stdin.
- `route_mode=proxy`, `scheme=vless`, `fallback_active=false`.
- `sota-xray-latency`: active; sidecar `configured=true`, `state=running`.
- Xray static check: passed.
- Loopback `127.0.0.1:13080` с обязательной аутентификацией подтверждён без внешнего CONNECT.
- Public `13080` listener отсутствует; freedom, URLTest и Observatory отсутствуют.
- Config и proxy secret: `0600`.

## Единственный real pass

- Operation: `x2-latency-real-v1`.
- `status=success`.
- `tested=116`, `succeeded=116`, `failed=0`.
- `fallback_from_proxy=false`, `fallback_active=false`, `proxy_error_stage=null`.
- Retry и дополнительный direct pass не выполнялись.
- Scheduler: `in_progress=false`, следующий run назначен в будущем на момент проверки; точное время не публикуется.
- Cache: `generation_count=1`, `node_count=116`, `last_success_count=116`, `active_target_count=115`.
- Failed units: `0`.
- VLESS material и access key в журналах не обнаружены.

## Проверки

- Helper: **294 passed**.
- Web: **155 passed, 3 skipped** локально и **158 passed** в Linux CI; одно существующее StarletteDeprecationWarning.
- External VLESS latency: `tested=116`, `succeeded=116`, `failed=0`; Sota export HTTP 408 без retry.

## Release

- Version: `v1.0.7`.
- Commit subject: `Add Sota server pool workflow`.
- Source asset: `3xui-1.0.7-source.tar.gz` с отдельным `.sha256`; digest публикуется только в release metadata.

**Правило: никаких секретов в Git или документации. Не добавлять credentials, UUID, HWID, raw tokens, proxy values, private keys, subscription links или содержимое backups.**
