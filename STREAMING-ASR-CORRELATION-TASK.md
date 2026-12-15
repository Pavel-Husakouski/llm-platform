# Задача: сквозной correlation-id и turnId (llm-platform + voice-demo)

Статус: **описание задачи, к реализации в новой сессии** (2026-12-15).
Источник: запрос voice-demo-98 (сквозная корреляция utterance- и stream-флоу).
Связанные документы: `STREAMING-ASR-CONTRACT.md`, `STREAMING-ASR-SPEC.md`, `SPEC.md`, `README.md`.

## 0. Текущее состояние ветки (важно перед стартом)

- `origin/main` = `07c4e49` (задеплоен образ `llm-inference:fc2b23f`).
- Локально впереди на 4 коммита, **не запушены**:
  - `68bf051` — fix(streaming): сброс VAD-фразы на `flush` (лечит «после фразы всё стопнулось» при push-to-talk);
  - `8525673` — deploy-пин `68bf051`;
  - `3884180` — feat(streaming): событийные логи с таймстемпами + `STREAMING_LOG_TEXT=1`;
  - `e3fc273` — deploy-пин `3884180`.
- Образ `llm-inference:3884180` **собран** на хосте k3s (docker), но **не импортирован** в containerd
  (нужен `sudo`, см. `scripts/inference-image.sh`). Манифест `deploy/inference/streaming-asr.yaml`
  уже указывает на `3884180`, поэтому пушить/синкать его до импорта нельзя (Argo уйдёт в ImagePullBackOff).
- В новой задаче: либо сначала импортировать `3884180` и запушить хвост, либо собрать следующий тег
  поверх этих коммитов (в него войдут и VAD-фикс, и логирование).

## 1. Цель

По одному `cid` (`X-Correlation-Id`, UUID сессии voice-demo) восстанавливать полный таймлайн:
UI/voice-demo → Whisper/streaming-asr → LiteLLM → Langfuse, искать гепы и задержки
(`speech.start → partial → speech.end → final`, паузы между partial, очередь/backpressure,
дропы/реконнекты, код-свитч ru↔en). Дополнительно платформа выдаёт `turnId` на каждую фразу
стриминга и прокидывает его приложению и в логах.

Контракты `/v1/stream` и `/v1/audio/transcriptions` не ломать: заголовки и поля — только
опциональные/аддитивные. Секреты (токены, ключи) не логировать.

## 2. Что уже шлёт voice-demo (не менять без нужды)

- `cid` — UUID сессии, генерируется в UI.
- `turnId` — `<cid>#uN` (utterance/push-to-talk) или `<cid>#N` (stream, локальный счётчик `turnSeq`).
- Whisper: `POST {TRANSCRIPTION_URL}/audio/transcriptions` (multipart), заголовки
  `X-Correlation-Id: <cid>`, `X-Request-Id: <turnId>`.
- Streaming ASR: WS `/v1/stream?language=...`, заголовки `Authorization: Bearer <token>`,
  `X-Correlation-Id: <cid>`; реконнекты с тем же `cid`.
- LiteLLM: chat.completions с `X-Correlation-Id`, `X-Request-Id` и телом
  `metadata: { trace_id: turnId, session_id: cid, trace_name: 'voice-demo.turn', tags: ['voice-demo'] }`.
- В pino voice-demo есть `cid`, `sessionId`, `turnId`; для stream — связка с `utteranceId`/`gen`.

## 3. Решение по `turnId` (принято)

Платформа сама назначает `turnId` на каждую фразу стриминга: границы фразы определяет VAD,
следовательно turn принадлежит платформе.

- `turnId` = 32 hex-символа (16 случайных байт / `uuid4().hex`), уникален на фразу и на реконнекты.
  Валиден как OTEL/Langfuse `trace_id` без маппинга.
- Добавляется **аддитивно** во все события фразы: `speech.start`, `partial`, `speech.end`, `final`
  (рядом с прежним `utteranceId`; `utteranceId`/`gen` остаются для совместимости).
- Логируется во всех строках логов `streaming-asr` вместе с `cid` и `utteranceId`.
- Для HTTP-транскрибации платформа новый id не генерирует: клиент уже шлёт `X-Request-Id`
  (в логах — `turnId`/`requestId` как есть).
- Почему не прокинуть текущий `turnId` voice-demo в WS: handshake один на сессию, per-message
  заголовков в WS нет, а `turnId` voice-demo создаётся только в `onFinal` (позже событий платформы);
  `turnSeq` voice-demo не совпадает с `utteranceId` (инкрементится только на непустых final).

## 4. Работы по пунктам

### 4.1. Whisper — `deploy/inference/server/transcription.py`

- Читать заголовки `X-Correlation-Id`, `X-Request-Id` (FastAPI `Header(alias=...)`), опционально —
  `null`, если не переданы.
- Единый структурированный JSON-лог (одна строка = один JSON) для каждого запроса:
  `ts` (wall ISO с ms), `service="transcription"`, `level`, `event="transcription_request"`,
  `cid`, `requestId`/`turnId`, `model`, `bytes`, `audioMs`, `decodeMs`, `transcribeMs`,
  `totalMs`, `languageRequested`, `languageEffective`, `textLen`, `status`.
- Отдельное событие `transcription_error` на ошибки: decode failed, empty audio, исключение модели
  (`status`, `error`, `decodeMs`/`transcribeMs` где есть), затем обычный HTTPException.
- Текст транскрипта не логировать (только `textLen`); `print` заменить на logger с JSON-форматом.
- Тесты: парсинг заголовков, формат/поля лог-строки, ошибки (без загрузки Whisper/ffmpeg).

### 4.2. Streaming ASR — `deploy/inference/server/streaming.py`, `asr.py`

- В `stream()` брать `X-Correlation-Id` из WS handshake (`websocket.headers`), `null` если нет;
  протащить в логи и в воркер (в `start`/`reset` сообщениях или хранить в воркере на сессию).
- Генерация `turnId` (32-hex) в `SessionStateMachine` на `SpeechStart`; хранить в `_Utterance`;
  добавить в события `speech.start/partial/speech.end/final` (аддитивно). В `final` также
  оставить `utteranceId`, `language`, `forced`.
- Единый JSON-лог (одна строка = JSON, пригодный для `jq`) в `streaming-asr`:
  - `session.open`: `ts`, `service="streaming-asr"`, `event`, `cid`, `consumerId`, `worker`,
    `language`, `remote`, `monoMs`;
  - `session.ready`, `client.reset`, `client.flush`, `worker.reset/flush`, `session.close`
    (длительность сессии, причина/код, счётчики кадров/байт);
  - события фразы (`speech.start`, `partial`, `speech.end`, `final`, `error`): `ts` wall,
    `monoMs`, `tMs` (аудио-время события), `cid`, `turnId`, `consumerId`, `worker`, `gen`,
    `utteranceId`, `textLen`, `text` (только при `STREAMING_LOG_TEXT=1`), `language`;
    для `final`: `startMs`, `endMs`, `durationMs`, `finalizeLatencyMs` (от `speech.end`),
    `forced`, признак `deferred` (если final отложен до догона движка);
    для `partial`: `sinceSpeechStartMs`, `sinceLastPartialMs`;
    для всех событий: `backlogMs` / `processedMs` / `engineQueueChunks` (очередь движка),
    при backpressure/дропах — отдельный `backpressure`/`audio.drop`.
  - `audio.gap` (или предупреждение): пауза между binary-фреймами больше порога во время записи;
    `audio.summary` на `flush`/close: frames, bytes, maxGapMs, lastFrameAgoMs.
- Текущий формат `event worker=N {...}` с таймстемпом заменить/привести к JSON-строке; сохранить
  `STREAMING_LOG_LEVEL`, `STREAMING_LOG_TEXT` (по умолчанию текст выключен; в манифесте — временно 1).
- Исправить/учесть уже существующие локальные коммиты (`68bf051` VAD reset на flush, `3884180` логи).
- Тесты: генерация/уникальность `turnId`, наличие `turnId`/`cid` в событиях и логах, срезы
  при deferred/код-свитче, формат JSON-строк, маскирование текста при `STREAMING_LOG_TEXT=0`.

### 4.3. LiteLLM / Langfuse

- Проверить фактическое поведение `langfuse_otel` с `metadata.trace_id`:
  - код в поде `litellm-0` (`litellm/integrations/langfuse/langfuse_otel.py:232-244`) умеет
    только `value.replace("-", "")` — значение `<uuid>#uN` не 32-hex и OTEL/Langfuse его
    не примет/подменит;
  - прогнать тестовый запрос через LiteLLM (`trace_id` = 32-hex `turnId`), проверить трейс в
    ClickHouse `events_core` (v4 `events_only`; `/api/public/traces` и таблица `traces` пусты).
- Зафиксировать маппинг (в `SPEC.md`/доке и ответе voice-demo):
  - stream: `metadata.trace_id = <turnId платформы, 32 hex>`, `session_id = cid`,
    `trace_name = 'voice-demo.turn'`, `tags=['voice-demo']`, `X-Correlation-Id: cid`,
    `X-Request-Id: turnId`;
  - push-to-talk: `turnId = <cid>#uN` не hex → voice-demo передаёт 32-hex (хеш `turnId` или
    hex `cid`) в `trace_id`, а исходный `turnId` — в metadata/tags; либо `transcription.py`
    возвращает `X-Turn-Id` (решить, лучше 32-hex, аддитивно).
- При необходимости добавить correlation-id в логи LiteLLM-пода (без секретов) и описать,
  где смотреть (kubectl logs/litellm UI/Langfuse).
- Ничего не деплоить без явного запроса; зафиксировать в отчёте, что требует рестарта/раскатки.

### 4.4. Edge / Traefik — `deploy/edge`

- Проверить, что `X-Correlation-Id` и `X-Request-Id` доходят до `transcription.llm.internal`
  (HTTP) и `asr-stream.llm.internal` (WS upgrade): Traefik по умолчанию проксирует кастомные
  заголовки, middleware на этих роутерах нет. Провести контрольный запрос и убедиться по логам
  платформы. Если что-то режется — правка `deploy/edge/routes.yaml` (Middleware headers).
- При проверке не печатать токены (`Authorization`/`?token=`).

### 4.5. Документация и тесты

- `STREAMING-ASR-CONTRACT.md`: опциональный `X-Correlation-Id` на WS handshake, аддитивное поле
  `turnId` во всех событиях фразы (`speech.start/partial/speech.end/final`), правило
  `final` может прийти после `speech.start` следующей фразы, формат JSON-логов и примеры
  поиска по `cid`/`turnId`.
- `STREAMING-ASR-SPEC.md`, `README.md`, `SPEC.md`: формат логов, поля `cid/turnId/utteranceId`,
  команды:
  ```bash
  kubectl --context llm-platform -n inference logs deploy/streaming-asr --timestamps \
    | jq -c 'select(.cid=="<cid>")'
  kubectl --context llm-platform -n inference logs deploy/transcription --timestamps \
    | jq -c 'select(.cid=="<cid>")'
  ```
  (учти, что uvicorn access-логи — не JSON; общесистемные логи смешаны, использовать `jq -R 'fromjson? // empty'`).
- Тесты в `deploy/inference/server/tests/test_streaming.py` (+ новые для transcription-хелперов),
  прогон `python3 deploy/inference/server/tests/test_streaming.py -v`.
- Проверки на кластере — только после явного запроса деплоя; сборка образа:
  `TAG=<sha> scripts/inference-image.sh`, импорт требует `sudo` на хосте (как раньше).

## 5. Фидбек приложению (voice-demo): что доработать

1. **Потреблять `turnId` платформы в stream**: `service.streaming-asr.ts` уже получает
   `utteranceId` в `onFinal(text, meta)`; расширить `meta` полем `turnId` и пробросить в
   `gateway.stream.ts` (`onFinal(text, { utteranceId, turnId })`). В `finishTurn` использовать
   `turnId` платформы вместо локального `${cid}#${++turnSeq}` (локальный — только fallback для
   старых событий без поля). Для `transcript`/`transcript.partial`/LLM-событий и UI передавать
   этот же `turnId`.
2. **pino-логи**: писать в лог `cid`, `sessionId`, `turnId`, `utteranceId`, `gen`, `worker`
   (если доступен), чтобы маппинг `turnId ↔ (cid, utteranceId)` был виден в логах приложения.
3. **LiteLLM/Langfuse**: в stream передавать `metadata.trace_id = turnId платформы` (32 hex),
   `metadata.session_id = cid`, `metadata.trace_name = 'voice-demo.turn'`, `tags=['voice-demo']`;
   заголовки `X-Correlation-Id: cid`, `X-Request-Id: turnId` оставить. Для push-to-talk
   `turnId=<cid>#uN` не является 32-hex — либо вычислять 32-hex (`sha256(turnId)[:32]` / hex cid),
   либо использовать `turnId`, который вернёт платформа (см. 4.3); исходный `turnId` — в metadata.
4. **WS handshake**: оставить `X-Correlation-Id: cid` на подключении и на реконнектах; per-turn
   `X-Request-Id` в WS не нужен (turnId выдаёт платформа). При реконнекте сохранять `cid`.
5. **Whisper**: `X-Correlation-Id`/`X-Request-Id` уже шлются — менять не нужно, только убедиться,
   что после деплоя `transcription.py` они видны в JSON-логах.
6. **Логи/UI**: при отладке сопоставлять события по `turnId`/`utteranceId`, не только по времени;
   пустой `final` (короткая фраза) turn не создаёт (`turnSeq` не увеличивать, как сейчас).

## 6. Критерии приёмки

- По одному `cid` (и/или `turnId`) в логах `streaming-asr` и `transcription` виден полный таймлайн
  фразы: open → speech.start → partial* → speech.end → final → close/reset/flush, с латентностями,
  `backlogMs`, `language`, `turnId`, `utteranceId`, `gen`, `worker`.
- В WS-событиях `speech.start/partial/speech.end/final` появилось аддитивное поле `turnId`
  (32-hex, уникальное на фразу); легаси-потребители работают без изменений.
- Запрос через edge с `X-Correlation-Id`/`X-Request-Id` доносит заголовки до подов (подтверждено
  логами), токены в логах не фигурируют.
- В Langfuse трейс турна находится по 32-hex `trace_id`, `session_id=cid`, `tags`/`trace_name`;
  маппинг из `turnId` voice-demo задокументирован (или поправлен на стороне voice-demo).
- Тесты зелёные; документация обновлена; ничего не задеплоено без явного слова.
- Явно перечислено, что требует деплоя (образ `llm-inference:<tag>`, перезапуск LiteLLM при
  правке конфига, изменения voice-demo) и что осталось.

## 7. Открытые вопросы (решить в начале новой сессии)

- Судьба локальных коммитов `68bf051..e3fc273`: импортировать `3884180` и запушить или собрать
  новый тег поверх них (с correlation-изменениями) и импортировать один раз.
- Нужен ли `turnId` также в ответе `transcription` (`X-Turn-Id`) для push-to-talk, или voice-demo
  сам маппит `<cid>#uN` → 32-hex для Langfuse.
- Включать ли `STREAMING_LOG_TEXT=1` только на время отладки (сейчас в манифесте `1`) — вернуть `0`
  после проверки/вынести в отдельный debug-манифест.
