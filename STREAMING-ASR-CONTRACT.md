# Streaming ASR — контракт для потребителей (v1)

Статус: **P6, зафиксирован**. Сервис: `streaming-asr` в namespace `inference`.
Источник истины по устройству — `STREAMING-ASR-SPEC.md`; этот документ — для проектов-потребителей.

| | |
|---|---|
| Endpoint (LAN) | `wss://asr-stream.llm.internal/v1/stream` |
| Endpoint (в кластере) | `ws://streaming-asr.inference.svc.cluster.local:8000/v1/stream` |
| Движок | Nemotron-3.5-ASR-Streaming-0.6B, transformers, FP16, lookahead 560 мс |
| Протокол | WebSocket, JSON-события + binary PCM |
| Лимиты | 2 сессии глобально, **1 на потребителя** |
| SLO | first partial p50 ≤900 мс / p95 ≤1.2 с; final p50 ≤900 мс / p95 ≤1.0 с |

## 1. Токен

- Токен и URL потребитель получает из Kubernetes Secret **`<namespace>/platform-asr`**:
  ключи `ASR_TOKEN` и `ASR_URL`.
- Для voice-demo Secret создаётся командой платформы:
  `scripts/tenant-asr.sh voice-demo voice-demo`.
- Токен **не** коммитить, не логировать, не печатать. В браузере нельзя задать
  `Authorization` у `WebSocket` — используйте `?token=` только через свой backend/proxy или
  короткоживущий токен; в server-to-server — всегда заголовок.
- Токен определяет `consumerId` (для voice-demo — `voice-demo`), по нему считаются квоты.

Приоритет передачи:

```http
Authorization: Bearer $ASR_TOKEN
```

Допустимый fallback: `?token=$ASR_TOKEN` (может попасть в логи прокси — избегайте).

## 2. Подключение

Query-параметры:

| Параметр | Значение |
|---|---|
| `language` | `ru`, `auto` или локаль (`ru-RU`, `en-US`, …); по умолчанию `auto` |
| `sampleRate` | только `16000`; иное → `ASR_BAD_FORMAT` и закрытие |

Заголовки WS handshake:

| Заголовок | Значение |
|---|---|
| `Authorization` | `Bearer $ASR_TOKEN` (см. §1) |
| `X-Correlation-Id` | опционально: UUID/строка сессии потребителя (`cid`) для логов и поиска; не секрет |

`X-Correlation-Id` сохраняется на всём соединении (и при реконнекте с тем же `cid`) и попадает
в JSON-логи сервиса вместе с `turnId`/`utteranceId`. Если заголовка нет — в логах `null`.

Рекомендация для voice-demo: `language=ru` — не ждать LID-тег. `auto` имеет смысл для
смешанного трафика; тег `<xx-XX>` появляется только после ~1.5–2 с речи. После долгой паузы
(>2 с) движок сбрасывает языковой контекст, поэтому короткие фразы после смены языка не
«залипают» на предыдущем.

## 3. Вход

### 3.1 Аудио

Binary-фреймы: **PCM signed 16-bit little-endian, 16 кГц, mono**.
Размер фрейма — 20–40 мс (640–1280 сэмплов = 1280–2560 байт), чётное число байт.
Один фрейм не больше 1 с (32000 байт); иначе `ASR_BAD_FORMAT` (соединение не закрывается).

### 3.2 Управление

```json
{"type":"flush"}
{"type":"reset","gen":2}
{"type":"reset","gen":3,"language":"en"}
```

- `flush` — форсировать `final` текущей фразы (например, при отпускании кнопки).
- `reset` — сбросить состояние ASR и увеличить `gen`; в ответ приходит `ready` с новым `gen`.
  Необязательное поле `language` (`ru`, `en`, `auto`, …) меняет язык на новом движке;
  без него остаётся язык исходного подключения. Потребитель отбрасывает события со старым `gen`.

## 4. Выход

```ts
type StreamEvent =
  | { type: 'ready'; gen: number; engine: string; model: string; sampleRate: 16000 }
  | { type: 'speech.start'; gen: number; utteranceId: number; turnId: string; t: number; tMs?: number }
  | { type: 'partial'; gen: number; utteranceId: number; turnId: string; text: string;
      tMs?: number; sinceSpeechStartMs?: number; sinceLastPartialMs?: number }
  | { type: 'final'; gen: number; utteranceId: number; turnId: string; text: string;
      startMs: number; endMs: number; durationMs?: number; tMs?: number;
      finalizeLatencyMs?: number; deferred?: boolean; language?: string; forced?: boolean }
  | { type: 'speech.end'; gen: number; utteranceId: number; turnId: string; t: number; tMs?: number }
  | { type: 'error'; gen: number; code: string; message: string };
```

Правила:

- `ready` — первое событие; `gen` начинается с 1.
- `utteranceId` монотонно растёт в рамках соединения; после `reset` не сбрасывается.
- `turnId` (аддитивное поле) — 32 hex (`uuid4().hex`), уникальный на фразу и на реконнект;
  один и тот же у `speech.start/partial/speech.end/final` одной фразы. Можно использовать как
  `trace_id` в LLM/Langfuse и для поиска в логах. `utteranceId`/`gen` остаются для совместимости.
- `partial` — не чаще 10 Гц и только при изменении текста; `text === ''` допустим.
- `final` — ровно один раз на фразу. `text` может быть пустым (фраза короче 250 мс).
  `startMs`/`endMs` — миллисекунды от начала сессии; `durationMs`/`tMs`/`finalizeLatencyMs`/
  `deferred` — аддитивная телеметрия, можно игнорировать.
- `speech.start`/`speech.end` — для barge-in; `t` — секунды от начала сессии.
- `speech.start` новой фразы приходит сразу (для barge-in); `final` предыдущей может прийти
  немного позже него (в том числе `deferred: true` — ждали, пока движок догонит аудио фразы) —
  ориентируйтесь на `utteranceId`/`turnId`, а не на порядок событий.
- `language` (аддитивное) — LID-тег текущей фразы, если модель успела его выдать
  (обычно после 1.5–2 с речи).
- `forced: true` — сработал максимум длины фразы (30 с).
- Неизвестные события/поля игнорировать.
- Ping/pong: сервис отвечает автоматически; потребитель шлёт ping раз в ~20 с.

## 5. Ошибки

| Код | Когда | Что делать |
|---|---|---|
| `ASR_BAD_FORMAT` | неверный `sampleRate`, нечётный/слишком большой фрейм | исправить формат; при неверном `sampleRate` соединение закрывается (1003) |
| `ASR_UNAUTHORIZED` | нет/неверный токен | не ретраить без смены токена; закрытие 1008 |
| `ASR_OVERLOADED` | лимит 2 глобально / 1 на потребителя | backoff и повтор позже; закрытие 1013 |
| `ASR_MODEL_ERROR` | ошибка инференса | показать fallback/повторить; соединение может закрыться |
| `ASR_INTERNAL` | прочее (воркер умер и т.п.) | переподключиться с backoff |

`error` не всегда закрывает соединение: ошибки формата фрейма приходят событием и сессия
продолжается. Закрытие с кодом 1008/1003/1013 — финальное для попытки.

## 6. Переподключение и таймауты

Состояние между соединениями **не сохраняется**. При реконнекте начинается новая сессия
(`gen=1`, новый `utteranceId`); если потребитель хочет сохранить текущую фразу, он повторно
отправляет свой буфер (200–500 мс pre-roll) после `ready`.

Рекомендуемые таймауты:

| Событие | Таймаут |
|---|---|
| TCP/TLS + WS handshake | 5 с |
| ожидание `ready` | 10 с |
| первый `partial` после `speech.start` | 2 с (SLO p50 900 мс) |
| пауза без событий/аудио | 30 с → ping, затем reconnect |

Backoff: 0.5 → 1 → 2 → 4 → 8 с, максимум 10 с, jitter ±20 %; сбрасывать после успешного
`ready`. Ретраить сетевые ошибки, `ASR_INTERNAL`, `ASR_OVERLOADED`; не ретраить 1008/1003 без
исправления токена/формата. При `ASR_OVERLOADED` — backoff, не долбить в цикле.

## 7. Лимиты и fair use

- Глобально 2 сессии, на потребителя — 1. Вторая сессия того же токена и третья глобальная
  получают `ASR_OVERLOADED` (1013).
- Очереди нет: отказ быстрее, чем накопление задержки.
- Одна сессия = один непрерывный аудиопоток; не открывайте по сессии на каждую фразу.

## 8. Приватность

- Аудио не сохраняется и не логируется.
- Транскрипты по умолчанию не логируются; в логах только длины/тайминги.
- Для отладки предусмотрен флаг `STREAMING_LOG_TEXT=1`: события (`partial`/`final`/`speech.*`,
  `reset`/`flush`) пишутся в лог с таймстемпом и текстом. Включать осознанно и выключать после
  отладки (в `streaming-asr.yaml` сейчас включён временно).
- Потребитель не должен логировать токен и текст без явного согласия пользователя.

### 8.1 JSON-логи и поиск

Каждое событие сервиса — отдельная JSON-строка (`ts` wall ISO с мс, `service="streaming-asr"`,
`level`, `event`, `cid`, `turnId`, `consumerId`, `worker`, `gen`, `utteranceId`, тайминги,
`textLen`; `text` — только при `STREAMING_LOG_TEXT=1`, иначе `<N chars>`). События:
`session.open/ready/close`, `client.reset/flush`, `worker.*`, события фразы
(`speech.start/partial/speech.end/final/error`), `audio.gap/drop/summary`, `backpressure`,
`engine.resume/pause/idle_reset`. В поде рядом есть обычные uvicorn access-логи (не JSON),
поэтому фильтровать через `jq -R 'fromjson? // empty'`:

```sh
# все события сессии по cid
kubectl --context llm-platform -n inference logs deploy/streaming-asr --timestamps \
  | jq -R 'fromjson? // empty' | jq -c 'select(.cid=="<cid>")'

# конкретная фраза по turnId
kubectl --context llm-platform -n inference logs deploy/streaming-asr --timestamps \
  | jq -R 'fromjson? // empty' | jq -c 'select(.turnId=="<32hex>")'

# HTTP transcription: cid/turnId/traceId (X-Turn-Id)
kubectl --context llm-platform -n inference logs deploy/transcription --timestamps \
  | jq -R 'fromjson? // empty' | jq -c 'select(.cid=="<cid>")'
```

Токены/`Authorization` в логи не попадают. `traceId` в логах `transcription` — 32-hex
`X-Turn-Id`, совпадающий с `traceparent`/`metadata.trace_id` в Langfuse.

## 9. Качество и SLO

- SLO: first partial p50 ≤900 мс / p95 ≤1.2 с; final p50 ≤900 мс / p95 ≤1.0 с (P5: 876/1102,
  853/927 мс на 14 клипах FLEURS).
- WER RU на FLEURS — ~13.6 % (whisper-large-v3-turbo — ~3.25 %); для платформенного сервиса
  принято. Если качество финального текста критично, используйте streaming partials для UI,
  а финальную транскрибацию — batch whisper (`transcription.llm.internal`).
- Две параллельные сессии укладываются в SLO; batch-модели не деградируют >2×.

## 10. Пример (Python, server-to-server)

```python
import asyncio, json
from os import getenv
import websockets

URL = getenv("ASR_URL", "wss://asr-stream.llm.internal/v1/stream")
TOKEN = getenv("ASR_TOKEN")

async def main(pcm_frames):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with websockets.connect(f"{URL}?language=ru", extra_headers=headers) as ws:
        print(json.loads(await ws.recv()))          # ready
        for frame in pcm_frames:                     # 20–40 мс PCM16LE
            await ws.send(frame)
            await asyncio.sleep(0.02)
        await ws.send(json.dumps({"type": "flush"}))
        async for message in ws:
            event = json.loads(message)
            if event["type"] == "partial":
                ...                                  # обновить UI
            elif event["type"] == "final":
                break                                # финальный текст
```

## 11. Версионирование

- Версия в пути: `/v1/stream`. Ломающие изменения — `/v2`, `/v1` не меняется.
- Новые поля/события — только аддитивно; потребитель обязан их игнорировать.
- `language`/`forced` в `final`, `turnId` во всех событиях фразы и телеметрия
  (`tMs/durationMs/finalizeLatencyMs/deferred`) — аддитивные поля, можно не использовать.

## 12. Не-цели сервиса

Сервис не хранит историю, не запускает LLM, не знает про UI/браузер и не реализует
barge-in-политику; `speech.start`/`speech.end` — только сигналы для неё.
