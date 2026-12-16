# Спецификация: streaming ASR как платформенный ресурс (v1)

Статус: **черновик для ревью**. Это постановка задачи для `llm-platform`, а не для
`voice-demo`. Потребители (voice-demo и другие проекты) получают сервис по сети и не знают,
как он устроен внутри.

| | |
|---|---|
| Дата | 2026-12-13 |
| Репозиторий | `llm-platform` |
| Место в платформе | namespace `inference`, образ `llm-inference`, Argo CD app `inference` |
| Первый потребитель | `voice-demo` (см. `voice-demo/docs/STREAMING-SPEC.md`) |
| Связанные документы | `deploy/inference/*`, `deploy/edge/routes.yaml`, `deploy/apps/templates/inference.yaml`, `README.md`, `VOICE-STREAMING-RESEARCH.md` |

---

## 1. Зачем это в платформе

`llm-platform` — общий слой ресурсов для проектов: Postgres, ClickHouse, whisper, LiteLLM,
embeddings, LID. Streaming ASR — такой же общий ресурс: модель, которая принимает аудио по
WebSocket и отдаёт промежуточный и финальный текст. Его будут использовать разные проекты,
поэтому он должен жить в платформе, а не внутри voice-demo.

Следствия:

- контракт сервиса — **платформенный**, версионированный, не завязанный на voice-demo;
- у сервиса свои лимиты, auth, метрики, логи, политика данных;
- voice-demo — первый потребитель, но не владелец;
- добавление сервиса — отдельная задача/PR в `llm-platform`, независимая от voice-demo.

## 2. Цель

Добавить в `llm-platform` общий streaming ASR:

- WebSocket `/v1/stream`: PCM внутрь, `partial`/`final` наружу;
- Silero VAD + endpointing;
- модель Nemotron-3.5-ASR-Streaming-0.6B (primary: 40 локалей + встроенный LID), GigaAM-v4 — опциональный RU-движок;
- изоляция от batch-моделей (whisper/Parakeet), лимиты и наблюдаемость;
- деплой в k3s по конвенциям платформы (Deployment + Service + IngressRoute + README).

## 3. Не-цели

- UI, диалог, история, LLM-очередь — это задачи потребителей.
- Barge-in-политика — у потребителя/медиа-слоя; сервис отдаёт `speech.start`/`speech.end`.
- TTS, WebRTC — следующие этапы.
- Изменение существующих ролей (`transcription`, `parakeet`, `lid`, `embeddings`).
- Auth/квоты для уже существующих batch-моделей — отдельная задача.

## 4. Роль в платформе

| Параметр | Значение |
|---|---|
| Роль | `INFERENCE_ROLE=streaming` в образе `llm-inference` (решение; отдельный образ — только при конфликте зависимостей) |
| Deployment | `streaming-asr`, namespace `inference` |
| Service | `streaming-asr`, ClusterIP, порт 80 → 8000 |
| IngressRoute | `asr-stream.llm.internal` (Traefik, WebSocket нативно) |
| PVC | `inference-cache` (HF-кэш модели) |
| GPU | 1 срез `nvidia.com/gpu`; time-slicing 8 |
| README | строка в таблице «Кластер» + упоминание в разделе моделей |

Платформенная конвенция: новый сервис = манифест в `deploy/inference` + IngressRoute в
`deploy/edge/routes.yaml` + запись в `README.md`. Без этого сервис не считается добавленным.

## 5. Контракт (платформенный)

### 5.1 Транспорт

- WebSocket: `wss://asr-stream.llm.internal/v1/stream?language=auto&sampleRate=16000`.
  `language=auto` — LID модели (Nemotron); `ru`/`en`/… — подсказка потребителя.
- Внутри кластера: `ws://streaming-asr.inference.svc.cluster.local:8000/v1/stream`.
- Версия в пути: `/v1/stream`. Ломающие изменения — `/v2`, без изменения `/v1`.
- Совместимость: новые поля только аддитивно; потребители обязаны игнорировать неизвестные
  события/поля.

### 5.2 Вход (потребитель → сервис)

| Сообщение | Формат |
|---|---|
| Аудио | binary: PCM signed 16-bit little-endian, 16 кГц, mono, 20–40 мс |
| Финализация | `{"type":"flush"}` |
| Сброс | `{"type":"reset","gen":<n>}` |

WS handshake: `Authorization: Bearer <token>` и опциональный `X-Correlation-Id: <cid>`
(пишется в JSON-логи и не является секретом; при отсутствии — `null`).

### 5.3 Выход (сервис → потребитель)

```ts
type StreamEvent =
  | { type: 'ready'; gen: number; engine: string; model: string; sampleRate: 16000 }
  | { type: 'speech.start'; gen: number; utteranceId: number; turnId: string; t: number }
  | { type: 'partial'; gen: number; utteranceId: number; turnId: string; text: string }
  | { type: 'final'; gen: number; utteranceId: number; turnId: string; text: string;
      startMs: number; endMs: number; durationMs?: number; finalizeLatencyMs?: number;
      deferred?: boolean; language?: string; forced?: boolean }
  | { type: 'speech.end'; gen: number; utteranceId: number; turnId: string; t: number }
  | { type: 'error'; gen: number; code: string; message: string };
```

Правила:

- `gen` — поколение; увеличивается по `reset`; потребитель отбрасывает события со старым `gen`.
- `utteranceId` монотонно растёт в рамках соединения.
- `turnId` — 32-hex (`uuid4().hex`), уникальный на фразу и реконнект, одинаковый у всех
  событий фразы; аддитивное поле для корреляции с LLM/Langfuse и логами.
- `partial` — не чаще 10 Гц и только при изменении текста; `text === ''` допустим (очистка).
- `final` — ровно один раз на фразу; `text` может быть пустым (фраза отброшена).
  `final` может прийти после `speech.start` следующей фразы (`deferred: true`).
- `speech.start`/`speech.end` — для будущего barge-in; потребитель может игнорировать.
- `error` не закрывает соединение; потребитель сам решает, переподключаться ли.
- Ping/pong: сервис отвечает на WS ping автоматически; потребитель шлёт ping раз в ~20 с.

### 5.4 Коды ошибок

| Код | Когда |
|---|---|
| `ASR_BAD_FORMAT` | неверный `sampleRate`, нечётная длина PCM |
| `ASR_UNAUTHORIZED` | нет/неверный токен (если auth включён) |
| `ASR_OVERLOADED` | превышен лимит конкурентных сессий |
| `ASR_MODEL_ERROR` | ошибка инференса |
| `ASR_INTERNAL` | прочее |

## 6. Модель

| Параметр | v1 |
|---|---|
| Primary | **Nemotron-3.5-ASR-Streaming-0.6B**: 40 локалей, встроенный LID, cache-aware streaming 80–1120 мс, ~2–2.5 ГБ VRAM, OpenMDW-1.1 |
| Опционально | **GigaAM-v4 RNN-T**: RU-first, 160/320/640 мс, MIT, ~1–1.5 ГБ; второй движок, если появятся RU-потребители |
| Runtime | **transformers 5.27.1** (уже в образе): `AutoModelForRNNT` + `AutoProcessor`, `dtype=fp16`, `set_num_lookahead_tokens(6)` (560 мс). NeMo 3.0.0 — только offline; NeMo 26.06 — опция на будущее, отдельный образ не требуется. |
| Декодирование | накапливать token ids; текст фразы декодировать по срезу токенов, полный префикс — лениво (кэшируется), чтобы не было O(n²) на длинных сессиях. |
| Выбор | env `STREAMING_ENGINE=transformers|gigaam`; один движок на процесс-воркер |
| Язык | `language=auto` (LID Nemotron) или подсказка `ru`/`en`/…; LID-тег `<xx-XX>` появляется только после ~1.5–2 с речи, на коротких фразах его не использовать |
| Загрузка | один раз на процесс-воркер при старте; per-session — только состояние декодера/VAD |
| Кэш | `HF_HOME=/cache/hf` на PVC `inference-cache`; ревизия модели фиксируется |
| Ошибка загрузки | процесс падает → startupProbe не проходит; без «тихого» fallback |

Интерфейс движка:

```python
class StreamingAsrEngine(Protocol):
    def start(self) -> None: ...
    def feed(self, pcm: "np.ndarray") -> None: ...   # float32, 16 kHz
    def partial(self) -> str: ...
    def final(self) -> str: ...
    def reset(self) -> None: ...
```

## 7. VAD и endpointing

| Параметр | v1 | Комментарий |
|---|---|---|
| VAD | Silero VAD v5/v6 | CPU, ONNX/torch |
| Окно | 512 сэмплов (32 мс) | рекомендация Silero для 16 кГц |
| `threshold` | 0.5 | старт 0.5 |
| `min_speech_duration_ms` | 150 | быстрый старт ASR |
| `min_silence_duration_ms` | 500 | endpoint; тюнинг 450–600 |
| `speech_pad_ms` | 100 | не срезать конец слова |
| Pre-roll | 500 мс | не потерять первый слог; меньше 0.5 с ухудшает first partial |
| Режим | continuous | состояние ASR не сбрасывается на коротких паузах; `reset` — по запросу потребителя или после тишины > 2 с |
| Мин. длина фразы | 250 мс | короче — final пустой |
| Макс. длина фразы | 30 с | принудительный final |

Состояния:

```
IDLE ──speech.start──▶ SPEECH ──endpoint/flush──▶ FINALIZING ──▶ IDLE
  ▲                                                        │
  └──────────────────── reset ─────────────────────────────┘
```

- `final` по умолчанию = последняя partial-гипотеза; повторный декод фразы — опция (измерить).
- ASR-состояние **не сбрасывается** на каждой паузе: continuous-стрим с VAD-сегментацией даёт
  лучший WER и более ранний first partial. Сброс — по `reset` потребителя или после тишины > 2 с.
- **Pause gating** (`STREAMING_PAUSE_GATING=1`, по умолчанию в манифесте): VAD слушает весь
  поток, но в движок тишина не подаётся. На `speech.end` досыпается хвост нулей для lookahead,
  на следующем `speech.start` возвращается pre-roll (`VAD_PRE_ROLL_MS`, 500 мс) из истории —
  так очередь движка не растёт на длинных сессиях и не теряются короткие фразы.
- **Idle reset** (`STREAMING_IDLE_RESET_MS=2000`): после `speech.end` + 2 с тишины (когда
  `final` уже отдан, нет pending/deferred) движок перезапускает `generate` с тем же `language`;
  это сбрасывает языковой контекст `language=auto`, чтобы короткие фразы после смены ru↔en не
  декодировались в фонетике предыдущего языка. `utteranceId` при этом не сбрасывается.
- Границы фраз задаёт VAD (`speech.start`/`speech.end`); `final` отправляется на endpoint, а
  энкодерный кэш модели живёт до следующего idle reset/`reset`.

## 8. Мультипотребительскость и лимиты

Сервис общий, поэтому нельзя дать одному клиенту занять GPU.

| Механизм | Решение v1 |
|---|---|
| Глобальный лимит сессий | **2** (env `STREAMING_MAX_SESSIONS`) |
| Лимит на потребителя | **1 сессия** на токен/ключ (`STREAMING_MAX_SESSIONS_PER_CONSUMER`) |
| Архитектура | один Deployment, пул из **2 процессов-воркеров**, один активный стрим на воркер; лимиты считает родительский процесс |
| Поведение при перегрузке | reject с `ASR_OVERLOADED`, без бесконечной очереди |
| Auth | общий токен платформы + квоты на потребителя; Secret `inference/platform-asr`; `Authorization: Bearer <token>` или `?token=` |
| Fairness | FIFO-очередь отсутствует; reject быстрее, чем копить задержку |
| Метрики | активные сессии по потребителю, отказы, латентность |

Решение: **общий токен + квоты**. Токен хранится в Secret платформы (например,
`platform-asr`), потребитель получает его через `make`/Secret и передаёт в заголовке. Токен
даёт `consumerId` для квот и метрик. IPAllowList — только как временный dev-режим;
internal-only не подходит, потому что api потребителя может быть вне кластера.

## 9. Данные и приватность

- Аудио **не** сохраняется и не логируется.
- Транскрипты по умолчанию **не** логируются (только длины/тайминги). Если нужен debug —
  отдельный флаг, короткий retention и явное предупреждение.
- Состояние изолировано по соединению; между проектами ничего не шарится.
- Логи не должны содержать текст по умолчанию.

## 10. Наблюдаемость

- `GET /health` → `{status, engine, model, workers, workersReady, activeSessions, vramBytes}`.
- `GET /metrics` (Prometheus, опционально в v1): активные сессии, латентность partial/final,
  ошибки, VRAM, отказы по лимиту.
- Логи — одна JSON-строка на событие (`service="streaming-asr"`, `ts`, `level`, `event`):
  `session.open/ready/close` (`cid`, `consumerId`, `worker`, `language`, `remote`, `durationMs`,
  `reason`, `closeCode`), `client.reset/flush`, `worker.start/reset/flush/stop`,
  события фразы (`speech.start/partial/speech.end/final/error`: `cid`, `turnId`, `consumerId`,
  `worker`, `gen`, `utteranceId`, `tMs`, `textLen`, `text` при `STREAMING_LOG_TEXT=1`, иначе
  `<N chars>`, `language`, `backlogMs`, `processedMs`, `engineQueueChunks`; у `partial` —
  `sinceSpeechStartMs/sinceLastPartialMs`; у `final` — `startMs/endMs/durationMs/
  finalizeLatencyMs/forced/deferred`), `audio.gap/drop/summary`, `backpressure`,
  `engine.resume/pause/idle_reset`. Токены и `Authorization` не логируются.
- Поиск по `cid`/`turnId` (uvicorn access-логи не JSON, поэтому `fromjson? // empty`):

  ```sh
  kubectl --context llm-platform -n inference logs deploy/streaming-asr --timestamps \
    | jq -R 'fromjson? // empty' | jq -c 'select(.cid=="<cid>")'
  kubectl --context llm-platform -n inference logs deploy/streaming-asr --timestamps \
    | jq -R 'fromjson? // empty' | jq -c 'select(.turnId=="<32hex>")'
  ```

- `transcription` пишет `transcription_request`/`transcription_error` (`cid`, `requestId`/
  `turnId`, `traceId`, модель, байты, `audioMs/decodeMs/transcribeMs/totalMs`, язык, `textLen`,
  `status`, ошибка; текста транскрипта нет).
- Платформенный Prometheus уже есть; подключение — отдельный шаг.

## 11. Образ и выкат

### 11.1 Один образ или отдельный

| Вариант | Плюсы | Минусы |
|---|---|---|
| Тот же `llm-inference` + роль `streaming` | конвенция, общий кэш, transformers 5.27.1 уже в образе и поддерживает Nemotron с 5.13.0 | нужно добавить `silero-vad` в requirements; образ немного растёт |
| Отдельный `llm-streaming` | изоляция зависимостей, меньше образ | новый образ/пайплайн, дублирование базовых слоёв |

Решение: **тот же `llm-inference` + роль `streaming`**. Nemotron стримит через transformers,
который уже есть в образе; FP16 даёт ~1.3 ГБ VRAM на воркер. NeMo 3.0.0 годится только для
offline, NeMo 26.06 — опция на будущее; отдельный образ сейчас не нужен.

### 11.2 Манифест

`deploy/inference/streaming-asr.yaml`: Service + Deployment.

- `replicas: 1`, `strategy: Recreate` (GPU + single replica).
- image: versioned `llm-inference:<tag>`; `latest` — алиас, `prev` — откат.
- Внутри пода — **пул из 2 процессов-воркеров**: каждый загружает свою копию модели (FP16,
  ~1.3 ГБ VRAM) и обслуживает один активный стрим; родительский процесс держит WS,
  auth/лимиты и распределяет сессии.
- `runtimeClassName: nvidia`, `securityContext` 1001.
- `resources`: requests cpu 2 / memory 4Gi; limits `nvidia.com/gpu: "1"` / memory 10Gi.
- probes: startup 240×5 с (скачивание модели), readiness 30×5 с, liveness 4×15 с.
- env: `INFERENCE_ROLE=streaming`, `STREAMING_MODEL`, `STREAMING_DTYPE=fp16`,
  `STREAMING_LOOKAHEAD=6`, `STREAMING_WORKERS=2`, `VAD_*`,
  `STREAMING_PAUSE_GATING=1`, `STREAMING_IDLE_RESET_MS=2000`,
  `STREAMING_LOG_LEVEL=INFO`, `STREAMING_LOG_TEXT=1` (временно, для отладки),
  `STREAMING_MAX_SESSIONS=2`, `STREAMING_MAX_SESSIONS_PER_CONSUMER=1`, `HF_HOME`.
- volume: PVC `inference-cache` → `/cache`.

### 11.3 IngressRoute

`deploy/edge/routes.yaml`:

```yaml
apiVersion: traefik.io/v1alpha1
kind: IngressRoute
metadata:
  name: streaming-asr
  namespace: edge
spec:
  entryPoints: [websecure]
  routes:
    - kind: Rule
      match: 'Host(`asr-stream.llm.internal`)'
      services:
        - name: streaming-asr
          namespace: inference
          port: 80
```

Traefik поддерживает WebSocket нативно; таймаутов на чтение нет.

### 11.4 Порядок выката

1. Код: `streaming.py`, `vad.py`, `asr.py`, роль в `main.py`, `Dockerfile`, `requirements.txt`,
   тесты.
2. На хосте k3s: `TAG=<tag> scripts/inference-image.sh` — собирает `llm-inference:<tag>`,
   сохраняет предыдущий `latest` как `prev`, импортирует оба в containerd. Запускать вручную
   (sudo/ssh); `latest` остаётся алиасом.
3. `make secret` создаёт Secret `inference/platform-asr` (`token`, `STREAMING_CONSUMERS`);
   потребителю токен копируется `scripts/tenant-asr.sh <name> [namespace]`.
4. Манифест + IngressRoute + README → commit/push; Argo CD `inference`/`edge` синкают.
5. Проверка: `/health`, `wscat`, benchmark, VRAM, batch-регрессия.

### 11.5 Откат

- Манифест: revert коммита, Argo self-heal; вернуть `replicas` Parakeet при необходимости.
- Образ: Deployment ссылается на versioned `llm-inference:<tag>`; предыдущий образ сохранён
  как `llm-inference:prev` (и `latest` — алиас). Откат — вернуть тег `<tag>`/`prev` в манифесте.

## 12. Ресурсы GPU

Фактическое состояние на 2026-12-13:

- нода `mf`, RTX 2000 Ada, **16380 MiB**; time-slicing **8**;
- занято **9485 MiB**, свободно **6515 MiB**;
- в `inference` уже 5 деплойментов; 4 среза GPU заняты;
- streaming добавит 1 срез (5/8) и **~2.6 ГБ VRAM** (2 воркера × ~1.3 ГБ FP16); свободных
  6.5 ГБ хватает с запасом.

Политика:

- Перед выкатом замерить VRAM при 2 сессиях.
- Parakeet перевести в `replicas: 0` (манифест сохранить) на время выката streaming — это
  освобождает срез и VRAM; при необходимости вернуть.
- `make models-down` гасит весь namespace `inference`, включая streaming; отразить в README.
- Time-slicing делит compute, не память: при конкуренции с whisper замерить деградацию batch.

## 13. Тестирование и приёмка

### 13.1 Тесты

- VAD: синтетический PCM (тишина → тон → тишина; пауза; шум; pre-roll).
- Session state machine с фейковым engine: partial cadence, final один раз, flush, reset, gen.
- WS integration: клиент шлёт WAV/фреймы, проверяет `ready/partial/final`; `language=auto`.
- Ошибки формата, перегрузка, auth.
- Benchmark: first partial, final, WER, VRAM, 2 сессии.
- Batch-регрессия: latency whisper под нагрузкой streaming.

### 13.2 Критерии приёмки

- `/health` зелёный; WS-протокол проходит интеграционный тест.
- First partial p50 ≤ 900 мс, p95 ≤ 1.2 с (от начала речи; P5: 876/1102 мс).
- Final p50 ≤ 900 мс, p95 ≤ 1.0 с (после конца речи; P5: 853/927 мс).
- VRAM ≤ 3 ГБ инкрементально; 2 сессии без деградации > 2×.
- 2 сессии максимум: 3-я получает `ASR_OVERLOADED`; вторая сессия одного потребителя — тоже.
- `language=auto` даёт LID-тег после ~1.5–2 с; `language=ru` — подсказка; на коротких фразах
  LID не используется для маршрутизации.
- Batch-модели не сломаны: whisper/Parakeet/LID/embeddings отвечают.
- IngressRoute `asr-stream.llm.internal` доступен; README обновлён.
- Аудио/текст не логируются по умолчанию.

## 14. Контракт для потребителей

Потребительский контракт для проектов — [`STREAMING-ASR-CONTRACT.md`](STREAMING-ASR-CONTRACT.md);
ниже — нормативная часть спеки.

Потребитель (например, voice-demo api) обязан:

- подключаться к `wss://asr-stream.llm.internal/v1/stream` (или внутреннему адресу) с токеном;
- передавать PCM s16le 16 кГц mono фреймами 20–40 мс;
- указывать `language=auto` (LID) или подсказку `ru`/`en`/…;
- обрабатывать `ready/partial/final/error`, игнорировать неизвестные события;
- слать `flush` при остановке речи и `reset` при сбросе;
- переподключаться с backoff, не теряя UX;
- не рассчитывать на сохранение состояния между соединениями.

Сервис **не** обязан:

- хранить историю диалога;
- запускать LLM;
- знать про браузер, UI или voice-demo;
- обеспечивать barge-in-политику.

## 15. Решения и оставшиеся вопросы

| # | Вопрос | Решение |
|---|---|---|
| Q1 | Модель | **Nemotron-3.5-ASR-Streaming-0.6B**; runtime — **transformers 5.27.1**, `dtype=fp16`, lookahead 6 (560 мс); GigaAM-v4 — опциональный второй движок на будущее |
| Q2 | Образ | **тот же `llm-inference` + роль `streaming`**; отдельный образ не собираем, NeMo 26.06 — только опция на будущее |
| Q3 | Auth | **общий токен + квоты на потребителя** |
| Q4 | Лимиты | **2 глобально / 1 на потребителя**, далее `ASR_OVERLOADED` |
| Q5 | Данные | аудио не пишем; текст не логируем; только длины/тайминги |
| Q6 | Метрики | `/health` + базовый `/metrics` сразу |
| Q7 | Теги образа | версионировать `<sha>`, `latest` — алиас |
| Q8 | Namespace | `inference` |
| Q9 | Название | сервис `streaming-asr`, host `asr-stream.llm.internal` |
| Q10 | GPU-политика | 2 воркера FP16 (~2.6 ГБ); Parakeet — `replicas: 0`, манифест сохранить |
| Q11 | Архитектура | один Deployment, пул из 2 процессов-воркеров, один стрим на воркер |
| Q12 | SLO | first partial p50 ≤900 мс / p95 ≤1.2 с; final p50 ≤900 мс / p95 ≤1.0 с (P5: 876/1102, 853/927); движок только Nemotron, RU WER 13.6 % принят для платформенного сервиса |

Осталось уточнить при реализации: механизм выдачи токена потребителям, формат `consumerId` в
квотах/метриках, набор гистограмм `/metrics`.

## 16. Задачи

| ID | Задача | Зависит |
|---|---|---|
| P1 | Spike Nemotron (NeMo cache-aware) + Silero, замеры | — |
| P2 | `streaming.py` + VAD + engine + WS-протокол | P1 |
| P3 | Манифест + IngressRoute + README | P2 |
| P4 | Auth/лимиты/метрики | P2 |
| P5 | Образ + выкат + benchmark + batch-регрессия | P3, P4 |
| P6 | Контракт потребителей (`STREAMING-ASR-CONTRACT.md`) | P2 |

После P3/P5 voice-demo может интегрироваться (см. `voice-demo/docs/STREAMING-SPEC.md`).
