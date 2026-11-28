# Sota Control — handoff

## Текущее состояние

- Сервер: production host (sanitized), Ubuntu 24.04, swap 3G.
- Helper broker и web115 с broker UI развёрнуты.
- Все пять official Docker devices active/bound: `sota-device-group-1` … `sota-device-group-5`.
- Созданы пять managed VLESS REALITY inbounds `18501–18505` с target `www.google.com:443` и persistent keypairs.
- Core clients не создавались. Обычные XUI clients остаются пустыми, кроме отдельного disabled broker pilot client в group4.
- Sota exports/login/probes не выполнялись.

## Broker pilot

- External server: sanitized external broker identity.
- Pilot client: только group4, `limit_ip=1`, тестовый traffic limit и expiry, UUID/subId стабильны.
- В groups1/2/3/5 attachments не создавались.
- Token scope: только group4 и `raw`, `xray.json`, `sing-box.json`; public `vless.txt` является alias для `raw`.
- Raw token не выводился, не записывался в логи или документацию; helper хранит только digest.

## Formats

Все public Bearer HTTPS downloads успешны:

- `raw`: HTTP 200, одна VLESS-конфигурация group4, public port `18504`.
- `vless.txt`: HTTP 200, содержимое совпадает с `raw`.
- `xray.json`: HTTP 200, ровно один group4 outbound, static Xray check пройден.
- `sing-box.json`: HTTP 200, ровно один group4 outbound, static sing-box check пройден.

Проверены production endpoint и REALITY/SNI/public key/short ID/flow/UUID без публикации значений. Файлы не содержат upstream Sota UUID, HWID, private keys, selector, URLTest или Observatory. Секреты и тела не публикуются.

## Единственный E2E

- Маршрут: downloaded broker config → public VPS `18504` → group4 official Docker HWID → HTTPS IP-echo.
- `curl_attempts=1`, `curl_exit=0`, `HTTP=200`, `matches_vps=false`.
- Повторного VLESS test не было. Temporary configs/processes удалены.

## Revocation

- Token revoked; exact revoked raw token получает `403` на public export.
- Client disabled в XUI; broker metadata приведена к фактическому `enabled=false`.
- Все tokens revoked, attachments других groups не изменялись.
- External server сохранён без publication identity; активных pilot clients нет.

## Проверки

- Local helper после quota/digest fixes: **262 passed, 2 skipped**.
- Server helper после fixes: **264 passed**.
- Local web: **115 passed, 3 skipped, 1 warning**.
- Server web: **118 passed, 1 warning**.
- `x-ui`, web, helper/socket, sing-box и `sota-xray-latency` active.
- `sota-xray-custom` inactive по назначению.
- Failed units: `0`.
- Journal не содержит Bearer/VLESS URLs; raw tokens в chat/tool output не выводились.

## Release

- Version: `v1.0.6`.
- Commit subject: `Add broker config delivery`.
- Source asset: `3xui-1.0.6-source.tar.gz` с отдельным `.sha256`; digest публикуется только в release metadata, не в исходном HANDOFF.

## Backup

- Root-only backup создан до broker mutations в `/root/sota-fleet-backups/<backup-id>`; точный id не публикуется.
- Включает XUI/helper/web/latency state и consistent SQLite DB.
- Дополнительные sanitized results сохранены в том же backup-каталоге: formats, E2E и revocation.
- Приватные архивы и их содержимое не публиковать.

**Правило: никаких секретов в Git или документации. Не добавлять credentials, UUID, HWID, raw tokens, proxy values, private keys, subscription links или содержимое backups.**
