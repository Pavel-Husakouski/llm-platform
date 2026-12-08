# LID-гейт для транскрибации (план)

## Цель
`language=auto` в whisper-сервисе → надёжный автодетект через отдельный LID, вместо слабого
нативного детекта Whisper. Дефолт `ru` при отсутствии `language` сохраняется. Только для Whisper —
Parakeet явный язык не принимает, LID перед ним бесполезен.

## Модель LID
- Основная: `christopherthompson81/voxlingua107-lid-onnx` (HF, Apache-2.0). Один ONNX ~83MB,
  вход — raw 16 kHz float32 `[1, samples]`, выход — 107 языков (logits) + `lang_map.json`.
  Чистый onnxruntime (уже в образе через onnx-asr), без speechbrain.
- Запасная: `drakulavich/SpeechBrain-coreml` (тот же ECAPA-VoxLingua107, raw waveform → 107 softmax).
- Характеристики: 107 языков, ~6.7% err на dev-сете VoxLingua107; точность падает на клипах <3–5с.

## Новая логика языка в transcription.py
| `language` в запросе | Поведение |
|---|---|
| не передан (`None`) | → `ru` (дефолт, как сейчас) |
| `""` или `"auto"` | → LID → язык с max prob → `language=<detected>` в whisper |
| иначе | → явный язык (lowercase) |

- Если confidence LID ниже порога (env `LID_CONFIDENCE_THRESHOLD`, по умолчанию `0.5`) или язык
  не мапится в Whisper-код → фолбэк на `ru`.

## Изменения
1. `deploy/inference/server/transcription.py`:
   - в lifespan загрузить LID-модель (onnxruntime) + `lang_map` из HF-кэша `/cache/hf`;
   - `detect_language(audio) -> str`: onnx → argmax + softmax-conf → ISO-код → whisper-код;
   - ветка `auto`/`""` вызывает `detect_language` вместо нативного детекта.
2. `deploy/inference/transcription.yaml`:
   - env: `HF_HOME=/cache/hf`, `LID_MODEL_NAME=christopherthompson81/voxlingua107-lid-onnx`,
     `LID_CONFIDENCE_THRESHOLD=0.5`;
   - добавить volumeMount `inference-cache` в `/cache` (сейчас transcription монтирует только `models`).
3. `requirements.txt`: без изменений (onnxruntime + huggingface_hub уже есть через `onnx-asr[cpu,hub]`).
4. Пересборка образа `make inference-image` (sudo).

## Маппинг языков
`lang_map.json` → ISO-коды VoxLingua107. В основном совпадают с Whisper (ru/en/de/…). Небольшая
таблица переопределений для исключений (напр. `zh` → whisper `zh`). Нет маппинга → фолбэк `ru`.

## Проверка
- `language=auto` на ru- и en-сэмпле → верный язык и текст.
- короткий клип (<3с) → фолбэк при низком confidence.
- сравнение с нативным детектом Whisper (было слабее на коротких/смешанных).

## Риски
- <3–5с клипы — LID слабее (порог + фолбэк `ru`).
- Первый старт качает ~83MB LID в `inference-cache` (дальше из кэша), ~секунды.
- Маппинг кодов покрыть таблицей исключений.

## Альтернатива (если ECAPA не хватит точности)
`FireRedTeam/FireRedLID` — SOTA (97.2% на FLEURS-82), 100+ языков, но ~1.7GB (544MB Q4).
