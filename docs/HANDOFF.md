# Sota Control — handoff

## Текущее состояние

- Сервер: production host (sanitized).
- Ubuntu 24.04, swap 3G, 3x-ui 3.11.0.
- Helper260 и web101 с VLESS UI развёрнуты. XUI configs/services не изменялись.
- Groups, inbounds и clients не создавались: XUI `0 inbounds`, `0 clients`.
- Offline generation `offline-fe2dd8ff35565b61`: 115 VLESS, 20 стран, 115 latency targets. Sota login/exports не выполнялись.
- Sing-box прошёл static check и оставлен inactive, поскольку для latency-only deployment он не требуется.

## VLESS latency

- Разрешённый Poland VLESS использован только как transport для latency proxy; URL, UUID, ключи и local auth не выводятся.
- `route_mode=proxy`, `scheme=vless`, `fallback_active=false`.
- `sota-xray-latency` active; sidecar `configured=true`, `state=running`.
- Xray static check пройден. Единственный outbound — VLESS, без freedom, URLTest или Observatory.
- Loopback SOCKS `127.0.0.1:13080` с обязательной аутентификацией; public listener отсутствует.
- Config и proxy secret имеют режим `0600`. Проверка UI подтвердила отсутствие URL, local auth и secrets.
- XUI config и routes не изменялись.

## Единственный реальный pass

- Operation: `vless-latency-real-v1`.
- `status=success`, `tested=115`, `succeeded=115`, `failed=0`.
- `fallback_from_proxy=false`, `proxy_error_stage=null`.
- Повторов и дополнительного direct pass не было.
- Cache: `generation_count=1`, `node_count=115`, `last_success_count=115`, `active_target_count=115`.
- Scheduler: `in_progress=false`, `last_run_status=success`, следующий запуск назначен в будущем на момент проверки; точное время не публикуется.

## Проверки

- Local helper: **260 passed, 2 skipped**.
- Helper на сервере: **262 passed**.
- Local web: **101 passed, 3 skipped, 1 warning**.
- Web на сервере: **104 passed, 1 warning**.
- Предупреждение: существующее `StarletteDeprecationWarning`.
- Dashboard/helper/socket available, failed units `0`.
- `x-ui`, web, helper/socket и `sota-xray-latency` active.
- `sota-sing-box` и `sota-xray-custom` inactive по назначению.
- Test venv удалён, production dependencies не менялись.

## Backup

- Root-only backup создан до deploy в `/root/sota-latency-backups/<backup-id>`.
- Содержит XUI/helper/web/Caddy state и consistent SQLite DB; точный backup id не публикуется.
- Приватные архивы и их содержимое не публиковать.

## Release

- Version: `v1.0.5`.
- Commit subject: `Add VLESS latency transport`.
- Source asset: `3xui-1.0.5-source.tar.gz` с отдельным `.sha256`; digest публикуется в release notes/handoff после создания release через безопасный канал.

## Следующий шаг

- Оставить scheduler в текущем proxy mode и наблюдать следующий штатный запуск.
- При смене сервера переносить generation/latency targets, helper settings и sidecar config root-only; не переносить секреты в Git или документацию.

**Правило: никаких секретов в Git или документации. Не добавлять credentials, UUID, HWID, proxy values, private keys, subscription links или содержимое backups.**
