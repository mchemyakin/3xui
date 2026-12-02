# Sota Control — handoff

## Текущее состояние

- Сервер: production host (sanitized).
- Root-only backup latency settings создан в `/root/sota-latency-backups/<backup-id>`; точный id не публикуется.
- Helper pool+VLESS-only и web patch активны. Sota export state/generation не изменялись; подтверждено SHA-256 `active.json`.
- Groups UI переведён на вертикальные accessible tabs: одна группа на строку, только выбранная группа развёрнута. Tokens/HTTPS exports удалены из web UI; VLESS keys для broker clients сохранены.
- Real create/provision проверены на временной группе без Sota login/connect; группа затем штатно удалена. Legacy `group-1..5` и незавершённые `group-8..10` удалены по явному запросу владельца; активных групп нет, 116 nodes возвращены в unassigned pool.
- Исправлен helper `ReadWritePaths` для `/var/lib/sota-devices`. При серии удалений выявлен systemd start-limit у sing-box; конфиг прошёл static check, служба восстановлена, `StartLimitIntervalSec=0` добавлен при сохранении `Restart=no`.
- Остановленное state/device `group-6` сохранено, но к активной группе не привязано; отдельно не удалялось.
- После длительного uptime helper сохранял протухшую 3x-ui session: group.create, client.list и broker.client.list возвращали `xui_error`, тогда как fresh XuiApi login работал. Добавлены reset cookie/CSRF, один reauth+retry только для HTTP 401/403 и явных session/login JSON errors; network/5xx/ordinary validation не повторяются. Ручной restart helper временно подтвердил диагноз: оба list methods восстановились.
- Production `v1.0.10`: broker server/client list и core client list успешны; временная группа создана с empty inbound и provisioned stopped Docker device, затем штатно удалена. Активных групп нет, 116 nodes unassigned; Sota login/connect/probes не выполнялись.
- `sgermany` = `group-14`, 20 DE nodes. Docker login падал до network: `gui_type_file` передавал host path в `xdotool` внутри container; исправлено на `/home/sota/.device-action/access-key`, fake Docker test проверяет translation и отсутствие host path.
- Broker revoke теперь работает после удаления primary/all groups: identity check всех remaining occurrences, disable через actual inbound IDs, metadata+tokens при zero occurrences. Disabled clients не показывают активные Keys/Revoke. Production revoke orphaned `client-2` выполнен успешно.
- После path fix group-14 GUI достиг authenticated/Disconnected, но local login-state не сохранился. Добавлен pre-login GUI reconciliation: при видимом Best server state фиксируется без повторной отправки access key или provider request. Production `v1.0.13`: `authenticated=true`, `running=true`, `connected=false`, `proxy=absent`; `client-2` disabled, `client-3` enabled на group-14.
- Для client-3/group-14 TCP cache был success, но HTTPS через исходный selected node завершился SSL error; после повторной handshake ошибки real probes остановлены. Выполнен только offline-cached selection на лучший DE node с backup/static deploy; интернет после переключения агентом не проверялся.
- По явному разрешению владельца последовательно проверены 3 DE Sota nodes через group-14 SOCKS + один HTTPS each. Все завершились SSL handshake error; дальше Sota probes остановлены. Это не доказывает блокировку аккаунта. Последний selected — третий cached DE candidate.
- Custom assignment падал потому что `CUSTOM_XRAY_SERVICE` был в RESTARTABLE, но отсутствовал в STATUS_SERVICES: verify вызывал invalid_request, rollback удалял config и перезапускал sidecar без него. Добавлены status allowlist + web sanitizer + regression test. Production `v1.0.14`: custom-1 назначен в group-16, sidecar active, loopback HTTPS 204.
- Public broker E2E: временный client-5, raw VLESS render, isolated loopback Xray static test, public group-16 inbound, custom upstream, HTTPS 204. Секретный контент не логировался; временный Xray остановлен и config удалён. Cleanup revoke выявил несовместимый update: canonical `POST panel/api/clients/update/{email}?inboundIds={id}`, body = client directly (не envelope). Исправлено по официальному 3x-ui v3.11.0 controller с payload/path tests. Production `v1.0.16`: revoke client-5 успешен, remaining occurrences disabled, metadata disabled; client-3/client-4 не изменялись.
- Добавлены generation.delete (staged и active с последовательным managed group cleanup), pool.clear с cross-generation assignment guard, export job delete, ZIP download и bulk unassign nodes. Active/pool delete требуют typed confirmation. Текущие production generations/groups агентом не удалялись.
- Broker web больше не требует panels/server records: ключ создаётся прямо из group. Legacy server state не отображается; server_id optional для совместимости. Rename group остаётся доступен явной кнопкой.
- Import 422 исправлен: удалён legacy require_115 из pool UI; подпись соответствует Unassigned pool, без staged generation/autogroups.
- Production cleanup выявил stale pool node IDs в quarantine: group.list/upstream.catalog/custom.list возвращали internal_error после pool delete. Добавлены pruning при чтении и persisted cleanup каждой generation при pool.clear; regression проверяет read methods и stored state. Production `v1.0.18`: group.list/upstream.catalog/custom.list/broker.client.list снова ok; active generation имеет 0 groups, пользовательские данные агентом дальше не удалялись.
- Первый pool import после удаления всех generations создаёт пустую active generation shell: nodes видны в Unassigned, group.create работает, автогруппы/inbounds не создаются.
- BackupManager получил selected ZIP export, validated import в новую import-* копию и delete. Import никогда не заменяет live DB/config автоматически; web поддерживает checkbox download, ZIP upload и delete с typed confirmation.
- Добавлен broker.client.delete: official delete каждого remaining occurrence, metadata/additional/token cleanup, backup/read-back, resume при отсутствующих inbounds. UI имеет отдельное «Удалить ключ» помимо revoke.
- Production backup roundtrip подтверждён: export существующей копии, import как import-*, удаление только импортированной; исходная копия сохранена. Custom group E2E в этом окружении не запускался до первого pool import (active generation отсутствует).
- Repo открыт для one-line wget install. Public clean-install workflow дошёл до Caddy image pull и остановился внешней Docker Hub `toomanyrequests` rate limit; XUI/helper/web установка до этого шага прошла, полный clean install не подтверждён. VPN/Sota traffic не выполнялся.
- `group.create` при отсутствии generations создаёт synthetic `pool-empty` без Sota snapshots; Custom-only create/assignment/sidecar regression проходит. Empty snapshot normalization/layout/render поддержаны без подмены upstream.
- Pool Unassigned теперь показывает unique node tag вместо одинакового названия страны; `country_display_name` сохраняется отдельно и для старых pools.
- Production `v1.0.20`: временная Custom group создана без Sota import, custom node назначен, broker client без server record создан и permanent deleted, group удалена. Read-back Unassigned labels подтверждают unique node tags; все services active.
- 3x-ui restart со stale cookie вызывал `securecookie: the value is not valid` и одновременный сбой broker.client.list/client.list. Добавлен `cookie` как auth-expired marker: reset cookies/CSRF + один reauth+retry; regression воспроизводит точный production response. Production `v1.0.21`: broker.client.list, client.list и group.list снова ok.
- 3x-ui нормализует новый inbound, удаляя пустой `settings.fallbacks`; read-back comparison теперь считает missing optional `null/[]/{}` эквивалентными и на верхнем уровне, и во вложенных документах. Regression воспроизводит ошибку group.create.
- Catalog address снова использует IP из latency cache с hostname fallback. Добавлен `/api/logout`: invalidates server session, clears cookie + Clear-Site-Data; topbar «Выйти» очищает access keys/CSRF. Caddy Basic Auth браузер может кэшировать отдельно от app session.
- Production `v1.0.22`: group.create + stopped device provision + delete успешны; Unassigned read-back содержит IP addresses; logout button установлен, services active.
- Добавлен per-group `inbound.set_sni`: hostname validation, serverNames/dest/target через official update с backup/read-back, clients/keypairs сохраняются. Group DTO/UI содержат SNI, broker render использует его; после изменения нужно обновить внешние ключи. Production `v1.0.23`: временная группа, SNI=example.com, rendered key содержит тот же SNI, client/group удалены.
- Повторяемый country assignment bug: stale custom listeners удалённых групп вызывали лишний Xray template preflight через cached Xui session; fresh backend Finland/Sweden назначал сразу. Теперь listeners фильтруются по active layout, Sota-only assignment их не вызывает. Read-only XUI preflight может один раз reauth при generic unsuccessful cached-session response; mutation validation не повторяется. Regression: последовательные FI/SE без template calls + generic read-only reauth. Production `v1.0.24`: NL=20, FI=8, SE=32, затем последовательно через long-lived helper LV=7 и DE=20; sing-box config valid, services active.
- HWID activation на новых groups падала потому что containers были Created, login требовал отдельный Start и скрывал `container_not_running` за generic error. Теперь явный device.login делает start grace + start + login, но никогда не выполняет VPN Connect. Regression проверяет точный action order и stopped idle behavior.
- «Не удалось загрузить данные» на #/servers: этот раз не `securecookie`, а пустой `HTTP 404` от 3x-ui на протухшую session cookie (TTL панели ровно 6 ч, helper живёт сутками). Reauth был только на `401`/`403`, поэтому cached `XuiApi` оставлял `_logged_in=True`, `_login()` выходил сразу и helper не восстанавливался до перезапуска; `broker.client.list`/`client.list` = `xui_error` при `group.list` = ok. Теперь `404` тоже мёртвая сессия (реально отсутствующий объект панель отдаёт как `success:false` с HTTP 200), сессия принудительно обновляется до истечения TTL панели, после неудачного повтора флаг авторизации сбрасывается, и `helper_broker`/`_client_records` пишут `type(exc).__name__` в journald вместо молчаливого `xui_error`. Дополнительно `broker.client_list` читает `panel/api/inbounds/list` один раз на весь список вместо одного запроса на клиента. Regression: `http404` reauth, повторный reauth после неудачного повтора, rotation сессии до TTL, один panel read на `broker.client.list`. Production `v1.0.26`: helper на сервере был на `v1.0.24` (релиз `v1.0.25` на него не разворачивали); после installer `.package-tag` = `v1.0.26`, `broker/clients` и `groups` = 200, clients=6, все units active, 8444 без Basic Auth отвечает 401. Порча session cookie в отдельном процессе на боевом коде даёт успешный reauth и полный список вместо `XUI API request failed with HTTP 404`.
- Предыдущий Sota export остаётся blocked: одна job завершилась `HTTP 408` на этапе profile, ZIP/pool import не выполнялись.

## Pool workflow и UI

- Pool import выполнен offline из уже существующего sanitized generation; access key и pool secrets не публикуются.
- Large list UI включает country/status/latency filters, search, collapsible country blocks и сохранение selection без pagination; идентификаторы upstream credentials в DTO не попадают.
- Device lifecycle/idle действия fail-closed и не запускают периодические network probes.
- Sota export HTTP 408 на этапе profile обрабатывается как blocked без retry, ZIP/pool import и Sota login не выполнялись.
- Broker admin mutation exemption ограничен authenticated admin route; public broker exports продолжают требовать scoped Bearer token и revocation checks.
- Редизайн `#/groups` по запросу пользователя («каша», большие поля): `groups-layout` в две колонки (слева tabs группы + card/Auto/device, справа Unassigned pool), `group-card compact` с Port/Nodes/Auto бейджами в заголовке вместо `definition-list` строк, фильтры пула плотной сеткой (`minmax(132px,1fr)`, search на 2 колонки), карточка Sota device свёрнута в `details` со статус-бейджами в summary, блок «Новый Sota export» свёрнут и раскрывается только при активной job (`open: Boolean(activeExportJob())`), пороги Auto/quarantine — во вложенных `details`. В пуле свободные nodes показаны открытыми, а уже назначенные уходят в свёрнутый `pool-assigned` («Уже выбрано в группах», счётчики узлов и стран); чекбокс `unassigned-hide-assigned` удалён, `Выбрать все видимые` и счётчик считают только свободные. В строке node убраны дубли: префикс страны в `last tested` и второй бейдж `bad N · good M` (`quarantineBadges(..., omitStreak=true)`). Regression: `test_groups_page_puts_group_settings_and_pool_in_two_columns`, `test_groups_page_collapses_export_job_and_auto_rules_by_default`, `test_group_card_moves_port_and_node_count_into_heading_badges`, `test_group_device_panel_is_collapsed_with_status_in_summary`, обновлённые pool-тесты.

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

- Helper: **323 passed, 2 skipped** локально.
- Web: **167 passed, 3 skipped** локально; одно существующее StarletteDeprecationWarning.
- GitHub CI имеет 8 pre-existing failures в `test_device_action.py` (`chown ... Operation not permitted` на runner); те же failures были у предыдущего commit/release и не относятся к группам/UI.
- External VLESS latency: `tested=116`, `succeeded=116`, `failed=0`; Sota export HTTP 408 без retry.

## Release

- Version: `v1.0.27`.
- Commit subject: `Renew the panel session before the helper wedges` + handoff follow-up.
- Source asset: `3xui-1.0.27-source.tar.gz` с отдельным `.sha256`; digest публикуется только в release metadata.

**Правило: никаких секретов в Git или документации. Не добавлять credentials, UUID, HWID, raw tokens, proxy values, private keys, subscription links или содержимое backups.**
