# Правила безопасной работы с Sota и VPN-инфраструктурой

Эти правила обязательны для основного агента и всех подагентов. Их цель — минимизировать риск блокировки аккаунта, утечки ключей и влияния на чужие сервисы. Это консервативные внутренние ограничения, а не известные официальные лимиты Sota. Они не гарантируют отсутствие блокировки.

## 1. Минимум реальных обращений

- Не выполнять реальные запросы к Sota для обычной разработки, unit-тестов, изменения UI, форматов JSON или документации.
- Для тестов использовать только фиктивные UUID, пароли, ключи и MockTransport.
- По возможности использовать последний успешный экспорт как кэш. Не скачивать заново весь список ради изменения одного поля или файла.
- Не запускать периодические, автоматические или фоновые полные сканирования, кроме явно одобренного владельцем latency scheduler с ограничениями из раздела 3.
- Полный экспорт всех узлов выполнять только по явному действию пользователя, а не для проверки очередного изменения программы. `generation.import_pool` сохраняет весь cached export как unassigned pool без static groups, require_115, inbounds и probes; назначение pool nodes выполняется только явным group.create/update.
- Не опрашивать все серверы для smoke-теста. Использовать один заранее выбранный узел и минимальное число соединений.

## 2. Частота и параллельность

- По умолчанию запросы к API выполнять последовательно, без параллельного скачивания узлов.
- Между запросами на получение отдельных конфигураций делать паузу не менее 2 секунд. Это внутренний защитный предел, а не гарантия безопасности.
- Не повторять полный экспорт, если предыдущий только что завершился успешно. Сначала использовать кэш.
- Не выполнять повторные попытки при `401`, `402` или `403`. Не переключаться на другие домены или ключи, чтобы обойти отказ.
- При `429` остановиться. Повторение возможно только после явного согласования и полного соблюдения `Retry-After`; никакой серии параллельных retry.
- Не устраивать матрицы подключений по многим узлам, версиям ядра, fingerprint или транспортам на реальной подписке.
- Несколько последовательных ошибок handshake или явное сообщение о блокировке являются причиной остановить все обращения, а не продолжать диагностику нагрузкой.

## 3. Health-check и Auto

- Фоновые health-check отключены по умолчанию.
- Не создавать URLTest/Observatory для всех узлов и не запускать проверки одновременно в AUTO и группах стран без явного согласования.
- Если пользователь явно запросил фоновый Auto, проверять минимальный набор из не более чем 3 заранее выбранных узлов, с интервалом не менее 30 минут и без лавины стартовых проверок.
- При ошибках, блокировке или истечении подписки остановить sidecar/health-check и не перезапускать его автоматически в цикле.
- Auto должен предпочитать кэшированные сведения о работоспособности, а не постоянные активные измерения.
- Явно одобренный владельцем latency scheduler может выполнять один полный TCP-connect pass в случайные 1–3 часа с concurrency 16 по сохраненным gateway addresses. Он не запускается сразу при старте, не имеет overlapping jobs, пропускает активный VPN, останавливается при явной блокировке provider и не использует application payload, TLS, HTTP, ICMP, daemon RPC, свежую подписку или изменения маршрутов. Это исключение не разрешает другие периодические проверки.
- Владелец может задать независимые direct/proxy random intervals: direct от 5 минут, proxy от 60 секунд, оба до 7 дней. Неактивный interval не переносит current run; route switch использует диапазон нового route. Сохранение settings не запускает pass. Proxy означает только изолированный VLESS sidecar: `proxy.scheme=vless|null`, `route_mode=direct|proxy`; внешний `socks5://` запрещен. Legacy SOCKS5 manifest мигрируется в direct с остановкой sidecar и удалением secret, direct interval сохраняется. Loopback SOCKS остаётся только транспортом VLESS sidecar с общим 600ms deadline и максимум 4 workers (direct остаётся 16), чтобы не перегружать proxy. Infrastructure errors размечаются только sanitized stages `proxy_connect`, `proxy_auth`, `proxy_protocol`, `proxy_timeout`, без host/credentials. При preflight proxy error разрешен ровно один immediate direct pass; при midpass circuit error direct выполняется только со следующего schedule, без duplicate pass. Автоматического return к proxy нет; re-enable только явный пользовательский. High latency не является fallback reason, VPN/block запрещают fallback pass. Credentials сохраняются отдельно root-only, metrics разных route profiles не смешиваются. Разрешение proxy pass каждые 60 секунд не является гарантией отсутствия bans.
- Явно разрешен cached auto failover после scheduled/manual latency pass: использовать только уже записанный cache, без новых probes, URLTest, Observatory или daemon/API checks. Переключение выполнять с cooldown, защитой от flapping/return, backup, статической проверкой candidate и атомарным восстановлением прежнего config при ошибке. Auto не запускает отдельных health-check и не меняет маршруты ради измерения.
- Cached quarantine применяется по тем же node-level streaks после cache commit: два bad отключают node, два good возвращают, промежуточные значения не меняют состояние. Нельзя отключать последний available node или оставлять selected без fail-safe degraded route. Recovery не отменяет no-auto-return. Quarantine не требует дополнительных probes и не разрешает ручное включение в обход состояния.
- Custom VLESS upstreams используют тот же cached latency/auto/quarantine без дополнительных probes. Их runtime переключается через static-checked Xray sidecar/template с backup и recovery, не через несовместимый custom sing-box VLESS и не через URLTest/Observatory.
- VLESS latency выполняется через изолированный Xray sidecar `sotalatency` с authenticated loopback SOCKS 127.0.0.1:13080, schema2 secret 0600 и максимум 4 workers. Статический test/atomic install/read-back обязатели до start/restart; unchanged config не перезапускается, public listeners/TUN/freedom/URLTest/Observatory запрещены. Unit не запускается при установке; direct/fallback stop, clear удаляет secret/config.

## 4. Устройства и идентификаторы

- На каждой установке использовать один постоянный HWID, сохраненный в штатном файле состояния.
- Не генерировать новый HWID для каждого сканирования, ключа, теста, версии клиента или перезапуска.
- Не отправлять реальному сервису нулевые, случайные или тестовые HWID.
- Не менять HWID для отдельных ключей с целью обойти лимит устройств или антифрод.
- Не менять версию клиента/ядра для маскировки или обхода ограничений. Несовместимость версий сначала документировать, а не проверять десятки реальных подключений.
- Перед удалением или переносом файла HWID явно предупредить пользователя о возможном создании нового устройства.

## 5. Блокировка и условия сервиса

- При сообщении о блокировке немедленно прекратить сканирования, VPN-подключения и фоновые проверки.
- Не создавать новый аккаунт или ключ для обхода блокировки. Не предлагать способы скрыть нарушение лимитов.
- Сначала установить и записать точный HTTP-код, сообщение и время блокировки, не выполняя ради этого новые нагрузочные проверки.
- При необходимости пользователь обращается в поддержку Sota. Не утверждать причину блокировки без подтверждения.
- Перед раздачей доступа другим людям учитывать условия Sota, лимит устройств, число соединений, трафик и ответственность владельца подписки.

## 6. Секреты и файлы

- Не записывать ключи подписки, токены, UUID серверов или пароли в Git, логи, issue, GitHub Actions, browser localStorage/sessionStorage или тестовые fixtures.
- Не публиковать приватные экспорты и не загружать их на сторонние сервисы.
- Приватные конфигурации хранить с правами `0600`, каталоги — `0700`; временные архивы и дампы удалять после проверки.
- Не выводить содержимое приватных ключей, паролей, HWID или токенов в чат и журналы.
- Не читать, копировать или передавать SSH-ключи и другие секретные файлы через shell. SSH-ключи используются только непосредственно SSH-клиентом для авторизованного подключения.

## 7. Изменения серверов и панелей

- Не менять существующие панели, firewall, маршруты, Docker-проекты и VPN-службы без прямой необходимости и понятного плана отката.
- Новые службы запускать под отдельным непривилегированным пользователем, с loopback-only внутренними портами и hardened systemd unit.
- Dynamic Xray routing синхронизировать по фактическим `inbound.tag` через official template update с backup/static test/read-back. Правило managed outbound должно предшествовать unmanaged catch-all; не менять other rules/clients и не использовать direct fallback вместо отсутствующего managed rule. При отсутствии generation `group.create` может создать synthetic `pool-empty` без Sota snapshots; Custom groups обязаны работать до первого export. Pool node `display_name` = unique tag, страна хранится отдельно в `country_display_name`.
- SNI группы менять только через `inbound.set_sni` с hostname validation, official inbound update, backup/read-back и сохранением clients/keypairs/other groups. Broker render читает актуальный SNI; после изменения требуется обновить внешние ключи. IP/URL/credentials в SNI запрещены.
- Официальный device Local proxy привязывать только к provisioned и успешно connected metadata без HWID: fixed loopback 127.0.0.1 и fleet map group-1=2081/group-2=2082/group-3=2083/group-4=2080/group-5=2084 с `sockopt.domainStrategy=UseIPv4`, backup/static test/read-back и root-only manifest. Bound group сохраняет external route, manual override и auto disabled; helper selection/auto/import не должны перезаписывать её route.
- Не оставлять публичную панель или подписку без HTTPS и сильной авторизации.
- Не перезапускать production-службы ради теста, если можно проверить конфигурацию без запуска.
- Удаление legacy core clients выполнять только явным `client.remove_legacy_core`: backup, exact client-only official API delete, verify и persistent tombstones. Не удалять inbounds, keypairs или additional clients, не пересоздавать removed clients и не делать blind retry при неоднозначной ошибке.
- Перенос additional client между groups выполнять только с identity preflight, backup, сохранением UUID/subId, target-first attach/verify через `panel/api/clients/{email}/attach`, затем detach source IDs через `panel/api/clients/{email}/detach`; `clients/del` и `inbounds/update` для переноса не использовать.
- Multi-group attachments синхронизировать read-only через `client.sync_additional_attachments`: backup, exact UUID/subId/group verification и persistent `group_ids` с primary `group_id`. Не делать attach/detach/add/delete/update для уже выполненного официального attachment и не менять subId/subscription document.
- XUI session в helper: cached `XuiApi` перелогинивается при `401`/`403`/`404` (панель отвечает пустым `404` на протухшую cookie, реально отсутствующий объект — `success:false` с HTTP 200) и обновляет сессию до истечения TTL панели. После неудачи флаг авторизации сбрасывается, чтобы следующий вызов снова вошёл в панель; повтор read-only ровно один, mutation не повторяется. Исходную причину не терять молча: перед `HelperError("xui_error")` обязателен `type(exc).__name__` в journald.
- Device lifecycle: provision только state+compose create без start/login/connect; start не выполняет login/connect; явный login автоматически запускает created/stopped контейнер с записью start grace, но не выполняет VPN Connect; connect однократный exact-server с проверкой actual loopback, check один HTTPS без retry. Access keys только root-only secret input/file 0600 и redacted operation fingerprint, не в DTO/log/journal plaintext. Bound group сохраняет external route, auto disabled. Удаление любой managed group, включая static group-1..group-5, только явным group.delete с confirm: official API delete managed inbound, template remove outbound/rule с static test/read-back, backup, restore при ошибке из полного сохранённого inbound snapshot с исходными clients/keypair и read-back, возврат nodes в unassigned, снятие device binding и удаление device контейнера+state+HWID. Другие groups/clients/keypairs не изменяются.
- Generation.delete staged удаляет snapshots/layout/selections; active сначала штатно удаляет все managed groups/inbounds/device state, затем pointer/snapshots, без auto activation другой generation. Pool.clear отдельный typed confirm, отклоняется при любом assigned pool node в любой generation, удаляет pool credentials только после static-tested deploy без них. Export job delete очищает ZIP из web memory. UI node removal означает unassign, не удаление upstream credential.
- Layout `#/groups`: две колонки (`groups-layout`) — настройки выбранной группы слева, Unassigned pool справа. Свободные nodes открыты, уже назначенные показываются только в свёрнутом `pool-assigned` со счётчиками; отдельного фильтра «Hide assigned» нет. Экспорт, пороги Auto/quarantine и карточка Sota device свёрнуты по умолчанию, экспорт раскрывается только при активной job. Поля плотные (`compact`), в строке node страна и `bad/good` streak не дублируются.
- Auto-stop watchdog: per-group config 0600, default auto_stop=true/900s, 0=off, nonzero>=60s. Watch каждые60s только established proxy TCP connections, не pings. Нет immediate stop при settings/start; остановка только после start grace и idle timeout.
- Broker выдачи внешних конфигов выполнять только через official add/attach/detach/update с backup/read-back и fail-closed drift checks. Один server = один client identity; quotas только native global ClientRecord без суммирования groups. Tokens хранить только SHA-256 digest root-only, raw token/digest не выводить в DTO/log. Render без Sota UUID/HWID/private keys/selectors/health checks. Не менять keypairs/routes/other clients; persistent group/subscription state обновлять после проверки ровно одного target occurrence, без blind retry. Revoke после удаления groups проверяет UUID/subId всех оставшихся occurrences, отключает каждый actual inbound; если occurrences уже нет, отключает metadata и отзывает tokens без выдуманного API target.
- Backup export/import только ZIP с allowlist имени, без traversal/duplicates/encryption/bombs и с root-only atomic files. Import добавляет новую копию в список, но не заменяет live DB/config автоматически. Broker client.delete требует confirm, удаляет actual occurrences через official delete, затем broker/additional/token state, с backup/read-back и resume для частично удалённых inbounds.
- При явном «стоп» прекратить работу агентов и не продолжать фоновые операции.

## 8. Проверка изменений

- Сначала запускать локальные unit/integration-тесты с фиктивными данными и статические проверки конфигурации.
- Для изменений формата экспорта использовать уже сохраненный санитизированный пример структуры, а не новый реальный экспорт.
- Реальный smoke-тест допускается только по явному запросу пользователя, на одном известном узле и с минимальным числом запросов.
- Никогда не называть работу завершенной, если реальный сценарий не проверен или завершился ошибкой. Явно разделять подтвержденные факты, предположения и неизвестные ограничения.
