# Задержки серверов как в Sota Connect

Исследован Linux-клиент `sotavpn 1.8.11+1892` (Flutter, Dart 3.47.7). SHA-256 `libapp.so`: `287db7f171265c093325edea7673de8746784e7f538ed1677244711d477744aa`.

Это описание относится к кнопке **Refresh latency for all servers**. Оно не описывает ping через VPN и не требует обращения к API подписки.

## Главное

Клиент измеряет не ICMP ping и не HTTP/TLS-задержку. Он измеряет время установления TCP-соединения с адресом gateway:

- используется неблокирующий `AF_INET/SOCK_STREAM` connect;
- никакие прикладные данные после connect не отправляются;
- сокет сразу закрывается;
- VPN при измерении отключён;
- `kittend`, sing-box URLTest и `/run/sota-connect/kittend.sock` в этом процессе не участвуют;
- HWID, access key, токены и заголовки авторизации для самих TCP-замеров не нужны.

Адреса следует брать из уже сохранённого `connection-list.json`: `country.gateways[].address`. Не скачивать список серверов заново при каждом обновлении задержек.

## Подтверждённый алгоритм одного gateway

Параметры для версии 1.8.11+1892:

| Параметр | Значение |
| --- | --- |
| Первый порт | 443 |
| Второй порт | 80 |
| Таймаут каждого connect | 600 мс |
| Порог быстрого результата | строго меньше 50 мс |
| Число попыток для медленного/нестабильного результата | до 3 |
| Итог серии | медиана успешных попыток |
| Параллельность полного обновления | 16 worker-задач |

Одна попытка:

1. Запустить монотонный таймер и выполнить TCP connect к `address:443` с таймаутом 600 мс.
2. Если connect успешен и занял меньше 50 мс, закрыть сокет и завершить попытку с этим результатом. Порт 80 не проверяется.
3. Если connect к 443 занял 50 мс или больше либо завершился ошибкой/таймаутом, проверить `address:80` с тем же таймаутом 600 мс.
4. Результат попытки — доступный результат TCP connect. Если доступны оба порта, предположительно берётся меньший; успешный порт 80 в наблюдениях не встретился, поэтому правило выбора между двумя успешными портами не подтверждено.

Серия для одного gateway:

1. Выполнять попытки последовательно, без дополнительной паузы между ними.
2. Быстрый результат (<50 мс) завершает серию сразу.
3. Иначе выполнить до трёх попыток и взять медиану успешных результатов.
4. Если все попытки неудачны, вернуть `None`/ошибку измерения, а не 0 и не 600. Последнее удачное значение в кэше не затирать.

Примеры независимых подтверждений медианы для одного и того же gateway:

- 76.25, 57.46, 55.97 мс → клиент показал 57 мс; среднее было бы 63.23 мс;
- 101.62, 77.75, 52.13 мс → клиент показал 78 мс; среднее было бы 77.17 мс.

Округление в примерах — до ближайшей целой миллисекунды. Не использовать среднее арифметическое.

Наблюдаемые интервалы около 600–700 мс между попытками объясняются таймаутом дополнительного connect к порту 80 и RTT к 443. Это не отдельный `sleep(600ms)`; искусственную паузу добавлять не нужно.

## Эталонная схема для Python

Это схема интеграции, а не готовый фоновый health-check. Ветка `min` для двух успешных портов отмечена выше как неподтверждённая.

```python
import asyncio
import statistics
import time

CONNECT_TIMEOUT = 0.600
FAST_LIMIT_MS = 50.0
ATTEMPTS = 3
CONCURRENCY = 16


async def tcp_connect_ms(host: str, port: int) -> float | None:
    started = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=CONNECT_TIMEOUT,
        )
    except (TimeoutError, OSError):
        return None

    elapsed_ms = (time.perf_counter() - started) * 1000
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return elapsed_ms


async def ping_attempt(host: str) -> float | None:
    latency_443 = await tcp_connect_ms(host, 443)
    if latency_443 is not None and latency_443 < FAST_LIMIT_MS:
        return latency_443

    latency_80 = await tcp_connect_ms(host, 80)
    candidates = [
        value for value in (latency_443, latency_80) if value is not None
    ]
    return min(candidates) if candidates else None


async def ping_gateway(host: str) -> int | None:
    samples: list[float] = []
    for _ in range(ATTEMPTS):
        latency = await ping_attempt(host)
        if latency is None:
            continue
        if latency < FAST_LIMIT_MS:
            return round(latency)
        samples.append(latency)
    return round(statistics.median(samples)) if samples else None


async def refresh_cached_gateways(gateways: list[dict]) -> dict[str, int | None]:
    semaphore = asyncio.Semaphore(CONCURRENCY)

    async def run(gateway: dict) -> tuple[str, int | None]:
        async with semaphore:
            return gateway["name"], await ping_gateway(gateway["address"])

    pairs = await asyncio.gather(*(run(gateway) for gateway in gateways))
    return dict(pairs)
```

`refresh_cached_gateways` принимает плоский список уже сохранённых gateway с полями `name` и `address`. Результат `None` означает отсутствие нового измерения; при записи в кэш нужно сохранить предыдущее удачное значение и отдельно отметить время/ошибку последней попытки.

Для боевого кода стоит отделить функцию TCP connect от вычисления результата. Это позволит проверить алгоритм fictitious-сокетами без сети: порог 49.9/50.0 мс, таймаут 600 мс, ранний выход, медиану трёх значений, сохранение кэша и лимит 16 одновременных задач.

## Полное обновление и ограничения

- Запускать полный проход только по явному действию пользователя. Не создавать периодический фоновый опрос.
- На каждом gateway задачи последовательны; параллелизм 16 применяется между gateway.
- В официальном клиенте при полном обновлении иногда наблюдалась вторая серия для части узлов. Условие, по которому `PingScheduler` её запускает, не установлено. Не воспроизводить её догадками и не превращать в постоянный цикл.
- Полное обновление 141 gateway занимало примерно 16–20 секунд. В трассировках было 843–949 connect за кнопку с учётом дополнительных серий планировщика.
- Во время полных проходов наблюдалось до 19 одновременно открытых TCP-сокетов, но стартовая и преобладающая рабочая параллельность равна 16; кратковременный больший счёт включает перекрытие закрытия/открытия и другие сокеты процесса.
- При VPN connected клиент сообщает, что ping недоступен. Не запускать этот алгоритм через активный VPN-туннель и не менять маршруты ради замера.
- Не добавлять HTTP-запрос, TLS handshake, ICMP, UDP, sing-box URLTest или RPC к daemon: это уже другой показатель, несовместимый с официальным UI.
- Значения на экране могут оставаться из `PingCacheService`, если новый результат не принят. Точные правила инвалидации кэша и повторных серий планировщика требуют отдельного исследования.

## Воспроизведение исследования

REA 6.10.1 установлен на сервере в `/opt/rea/npm/bin/rea`; Node.js находится в `/opt/rea/node`. Санитизированные результаты и исходные трассировки без токенов сохранены в `/root/sota-latency-rea` с доступом только для root.

Полезные статические маркеры в `libapp.so`: `PingScheduler`, `PingCacheService`, `PingResult`, `pingAllGatewaysStream`, `pingGateway`, `updatePings`, `updateSinglePing`, `_tcpPingSimple`, `_tcpPingWithRetry`.

Динамические выводы подтверждены тремя полными обновлениями и двумя одиночными выборами gateway в официальном GUI. VPN-подключение не включалось; daemon оставался остановленным.
