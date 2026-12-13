# Стриминговая транскрибация + LID + VAD + barge-in на RTX 2000 Ada 16 GB

Дата: 2026-12-13. GPU: NVIDIA RTX 2000 Ada Generation, 16 GB GDDR6 (AD107, 2816 CUDA, 88 Tensor, 224 GB/s, 70 W).

## 0. TL;DR

- «Barge-in» — это не модель, а пайплайн: AEC → VAD → streaming ASR → turn detector → политика прерывания.
- На GPU реально живёт только ASR; LID, VAD и turn detector на этой карте спокойно работают на CPU и почти не едят VRAM.
- Для русского лучший баланс — GigaAM-v4 (238M, MIT): ~1–1.5 GB VRAM, нативный стриминг 160/320/640 мс.
- Для 40 языков и смешанного трафика — Nemotron-3.5-ASR-Streaming-0.6B (~2 GB, встроенный LID).
- Для телефонии 8 кГц — T-one (71.7M, Apache 2.0, 0.6–1.5 GB, можно на CPU).
- Voxtral Mini 4B Realtime — только если весь GPU отдан под ASR: 8.8 GB BF16, на 16 GB требует тюнинга vLLM.
- Whisper large-v3-turbo и Parakeet-TDT-0.6B-v3 хороши для batch/файлов, но не для barge-in.
- Инференс и медиа-пайплайн — Python; JS — сигналинг, UI и управляющая оркестрация. n8n/Dify для реального времени не подходят.

## 1. Ключевое: barge-in — не модель

```
mic → AEC → VAD (речь/тишина) → streaming ASR (partials)
                                   ↓
                         turn detector (конец реплики)
                                   ↓
        если бот говорит и VAD поймал речь → стоп TTS/LLM → слушаем
```

- AEC обязателен, если TTS играет рядом с микрофоном.
- VAD ловит начало речи и тишину; turn detector решает, закончил ли человек мысль.
- Barge-in срабатывает по началу речи, а не по концу фразы: TTS надо останавливать за 20–50 мс после VAD, не дожидаясь ASR.
- Защита от ложных прерываний: минимальная длительность речи 300–500 мс, адаптивный классификатор («угу», кашель), `resume_false_interruption` при пустом транскрипте.
- Бюджет задержки: VAD 20–30 мс + стоп TTS <50 мс + partial ASR 160–500 мс + turn detector 10–60 мс. Итого реакция на перебивание ~0.2–0.5 с.

## 2. Streaming ASR

| Модель | Размер | Языки | Стриминг | VRAM (fp16) | Лицензия | Комментарий |
|---|---|---|---|---|---|---|
| **GigaAM-v4 RNN-T** | 238M | ru + en | нативный, lookahead 160/320/640 мс | ~1–1.5 GB | MIT | Лучший RU-WER на такой размер: 5.99% full / 7.85% @640 / 9.53% @160 |
| **GigaAM-Multilingual-v2** | 776M | 21 (RU, СНГ, EU) | нативный, 160/320/640 мс | ~2–2.5 GB | MIT | RU 2.30% full; avg 3.96% full / 5.58% @640; есть ONNX/TensorRT |
| **Nemotron-3.5-ASR-Streaming-0.6B** | 638M | 40 локалей, RU в топ-тире | нативный cache-aware, 80–1120 мс | ~2 GB | OpenMDW-1.1 | Встроенный LID; RU FLEURS 9.17% @1.12 с, 10.84% @80 мс; 240 потоков на H100 @80 мс |
| **T-one** | 71.7M | ru, телефония | чанки 300 мс | 0.6–1.5 GB | Apache 2.0 | CPU-first, Triton/TensorRT, 8 кГц телефония, без пунктуации |
| **Vosk small streaming ru** | small Zipformer2 | ru | нативный | CPU, ~0.5 GB RAM | Apache 2.0 | WER 11.3% на Common Voice; дёшево, но точность ниже |
| **sherpa-onnx zipformer ru-vosk int8** | small | ru | нативный | CPU/GPU <0.5 GB | Apache 2.0 | Тот же Vosk-чекпойнт в ONNX, удобно для k8s |
| **Voxtral-Mini-4B-Realtime** | 4B (3.4B LM + 0.97B enc) | 13, включая ru | нативный, delay 80–2400 мс (480 — дефолт) | 8.8 GB BF16; ~15.4 GB на 13 потоков | Apache 2.0 | Лучший мультиязычный, но забирает всю карту; stock vLLM OOM на 16 GB |
| **Parakeet-TDT-0.6B-v3** | 0.6B | 25, включая ru | buffered: 2 с chunk + 10 с left + 2 с right | ~2–4 GB | CC-BY-4.0 | Уже развёрнут; RTFx 3332, но задержка ~2–4 с — не для barge-in |
| **Kyutai STT 1B** | 1B | en + fr | нативный, 0.5 с delay | ~2.5 GB | CC-BY-4.0 | Отличный стриминг, но русского нет |
| **Whisper large-v3-turbo** | 809M | 99 | псевдо (VAD + чанки) | ~3–4 GB | MIT | Уже развёрнут; LID внутри, но задержка 0.5–2+ с |

Важно про **NVIDIA NIM/Riva**: это удобная упаковка Nemotron/Parakeet, но NIM-профили резервируют ~13.75–14 GB GPU на Parakeet 0.6B, плюс лицензия AI Enterprise. На карте 16 GB рядом с чем-то ещё это не поместится — берите raw NeMo/ONNX/TensorRT, а не NIM.

## 3. LID

| Вариант | Языки | Размер / latency | Лицензия | Когда использовать |
|---|---|---|---|---|
| **VoxLingua107 ECAPA** | 107 | ~20M, ~20–30 мс/фрагмент, CPU RTF ~0.1 | Apache 2.0 | Уже развёрнут; хорош для pre-routing по первым 1–2 с |
| **Nemotron auto LID** | 40 локалей | 0 доп. VRAM, внутри ASR | OpenMDW-1.1 | Лучший дефолт для смешанного трафика: LID + ASR одним вызовом |
| **GigaAM auto language** | 21 | внутри модели | MIT | Если используете GigaAM Multilingual-v2 |
| **MMS-LID-126** | 126 | 1B, ~0.4 с | CC-BY-NC 4.0 | Только non-commercial; на шумной телефонии точнее VoxLingua |
| **Whisper LID** | 99 | 0.3–5+ с | MIT | Точен на сложном аудио, но слишком медленный для стриминга |

Практика: не доверяйте LID по 300–500 мс. На реальной телефонии VoxLingua107 может падать с 93% на синтетике до ~20% recall на русском в латвийско-русских звонках. Схема: VoxLingua как hint → ASR auto-LID как источник истины.

## 4. VAD и turn detection

| Компонент | Что делает | Размер | CPU | Лицензия | Комментарий |
|---|---|---|---|---|---|
| **Silero VAD v5/v6** | речь/тишина | ~2 MB | <1 мс на 30 мс чанк, 1 поток | MIT | Безопасный дефолт; 8 и 16 кГц; threshold ~0.65, min_speech 250 мс, silence 450–500 мс |
| **TEN VAD** | речь/тишина | ~300 KB lib | RTF 0.0086–0.016, hop 10/16 мс | Apache 2.0 + доп. условия | Быстрее детектит конец речи, лучше для barge-in; только 16 кГц, слабее на шуме |
| **WebRTC VAD** | грубый gate | КБ | тривиально | BSD | Только как предфильтр, не для endpointing |
| **Smart Turn v3.2** | конец реплики по аудио | 8M / 8 MB int8 | ~10–30 мс | BSD-2 | 23 языка, включая ru (93.5% accuracy); лучший локальный вариант для Pipecat |
| **LiveKit turn detector** | конец реплики по тексту | 0.1B int8 ONNX | <500 MB RAM | LiveKit model license | 14 языков, включая ru; TPR 99.3%, TNR 85–96%; требует транскрипт |
| **LiveKit adaptive interruption** | классификатор barge-in | внутри Agents | ≤30 мс, медиана 216 мс аудио | LiveKit | Отсекает ~51% ложных barge-in; self-hosted нужно явно включить `mode: adaptive` |

## 5. Что влезает в RTX 2000 Ada 16 GB

Карта: AD107, 2816 CUDA, 88 Tensor, 16 GB GDDR6, 224 GB/s, 70 W, FP8 ~192 TFLOPS sparse. Это не 4090: bandwidth в ~2.5 раза ниже, поэтому 4B-модели будут заметно медленнее, а маленькие 0.2–0.8B — оптимальны.

| Сценарий | GPU-бюджет | Итог |
|---|---|---|
| GigaAM-v4 + Silero/SmartTurn/VoxLingua на CPU + LLM 7B Q4 + TTS | ~1.5 + 5–6 + 1–3 = **8–10 GB** | Влезает с запасом |
| Nemotron 0.6B + то же | ~2 + 5–6 + 1–3 = **9–11 GB** | Влезает |
| Текущий стек (Whisper turbo + Parakeet v3 + e5 + Qwen3) + streaming-модель | 3–4 + 2–4 + ~2 + streaming 2 | Может не влезть одновременно — выгружайте batch-модели |
| Voxtral Mini 4B Realtime | **9–15.4 GB только под ASR** | LLM/TTS рядом не поместятся |

Оценки конкурентности (экстраполяция, обязательно мерить на своей карте):

- Nemotron 0.6B: ~10–20 потоков на 80 мс, ~100+ на 1.1 с.
- GigaAM-v4: десятки потоков; на 4090-class TensorRT даёт >100× realtime, на 2000 Ada ожидаемо в 2–3 раза меньше.
- Voxtral Mini 4B: ~4–6 потоков (на 4090 Laptop 16 GB измерено 11–13).
- T-one: очень высокая, упирается в CPU-фронт и сеть, не в GPU.

## 6. Рекомендуемые стеки

**A. RU-first, лучший баланс (рекомендуется)**
GigaAM-v4 RNN-T streaming 320 мс + Silero VAD + Smart Turn v3.2 + VoxLingua107 как hint + AEC на клиенте.
VRAM ~1.5 GB, MIT, русский WER лучше, чем у Nemotron при низкой задержке. ONNX/TensorRT/transformers.

**B. 40 языков / смешанный трафик**
Nemotron-3.5-ASR-Streaming-0.6B + Silero + Smart Turn.
VRAM ~2 GB, встроенный LID, высокая конкурентность. Русский слабее GigaAM (~9–10% против ~6–8%), но один сервис закрывает 40 локалей.

**C. Телефония 8 кГц, RU**
T-one + Silero VAD (8 кГц) + Smart Turn (ресемпл в 16 кГц) + WebRTC AEC3.
VRAM 0.6–1.5 GB, Apache 2.0, можно вообще на CPU. Нет пунктуации из коробки.

**D. Максимальное мультиязычное качество**
Voxtral-Mini-4B-Realtime (480 мс) на vLLM. Только если весь GPU отдан ASR; на 16 GB нужен fork с RoPE re-anchoring и ограниченным `max-model-len`, иначе OOM на старте.

**E. Для файлов/офлайна — оставить как есть**
Whisper large-v3-turbo и Parakeet v3 хороши для batch-транскрибации, но не для стриминга/barge-in.

## 7. Чего избегать

- Parakeet v3 для barge-in: buffered 2 с + 2 с right context → задержка ~2–4 с.
- Whisper для низкой задержки: псевдо-стриминг, 0.5–2+ с, плюс дрейф на длинных сегментах.
- Kyutai STT для русского: только en/fr.
- MMS-LID в коммерческом продукте: CC-BY-NC.
- TEN VAD для 8 кГц телефонии: только 16 кГц.
- VoxLingua107 как единственный LID на шумной телефонии: используйте как hint.
- Voxtral на 16 GB без тюнинга: stock vLLM падает по VRAM.

## 8. Практические нюансы

- AEC: если TTS играет на том же устройстве, без AEC VAD будет срабатывать на голос бота. Клиентский `echoCancellation` или WebRTC AEC3 с reference-сигналом.
- 8 кГц: Silero поддерживает 8 кГц; TEN и Smart Turn — только 16 кГц, нужен ресемпл.
- TensorRT: SM 8.9 (Ada) поддерживается движками Ampere+, но версия TensorRT должна совпадать; собирайте engine под свой рантайм.
- Одна GPU, без MIG: делите по процессам, не переподписывайте память; для стабильности — отдельные Deployment'ы с `nvidia.com/gpu: 1` и лимитами.
- WER на своих аудио важнее лидербордов: синтетические бенчмарки систематически завышают качество LID/ASR на телефонии.
- При реализации по конвенции проекта: новый Deployment в `deploy/inference` + `IngressRoute` с `<name>.llm.internal` + строка в `README.md`.

## 9. Термины

**AEC (Acoustic Echo Cancellation)** — подавление эха: из сигнала микрофона вычитается то, что играет динамик, иначе VAD/ASR слышат голос самого бота. Для этого нужен reference-сигнал (что именно проигрывается) и один таймфрейм с захватом; на клиенте это `getUserMedia({echoCancellation:true})`, на сервере — WebRTC AEC3, а не Speex, который убирает только линейную часть эха.

**Turn detector** — отдельная маленькая модель, предсказывающая, закончил ли человек реплику, а не просто «наступила тишина». VAD отвечает на вопрос «есть ли речь», turn detector — «можно ли уже отвечать»: Smart Turn v3.2 (8M, аудио, ~10–30 мс на CPU) или LiveKit turn detector (0.1B, по тексту транскрипта). Без него бот перебивает на паузах, с ним — ждёт конца мысли.

**WER (Word Error Rate)** — доля ошибок распознавания: `(замены + пропуски + вставки) / число слов`, чем ниже, тем лучше. Это основная метрика ASR, но сравнивать модели по ней можно только на своих аудио: на синтетике и на телефонных звонках рейтинг моделей часто разворачивается.

**MIG (Multi-Instance GPU)** — технология NVIDIA, которая делит A100/H100 на изолированные GPU-инстансы с собственной памятью и гарантированным QoS. На RTX 2000 Ada (как и на остальных RTX/Ada-картах) MIG нет, поэтому несколько моделей делят 16 ГБ как обычные процессы — без жёсткой изоляции по памяти и производительности.

## 10. Python или JS для пайплайна

Коротко: сам поток (ASR/VAD/turn detection/медиа) лучше держать на Python, а JS — это сигналинг, UI и управляющая оркестрация. Полностью JS-серверный пайплайн возможен, но только на LiveKit Agents (Node); у Pipecat серверного JS нет — его JS-пакеты это клиенты, которые подключаются к Python-боту по RTVI.

| Что | Python | JS/Node |
|---|---|---|
| Pipecat | полноценный серверный фреймворк | только клиент, серверного нет |
| LiveKit Agents | полный набор плагинов (~72) | есть (`@livekit/agents`), но плагинов меньше (~37) |
| Модели (GigaAM/Nemotron, NeMo, ONNX/TensorRT) | родной стек | только через gRPC/HTTP к Python-сервису |
| WebSocket/WebRTC fan-out | нормально | обычно удобнее, libuv |
| AEC/DSP | WebRTC AEC3, speexdsp, native-биндинги | менее зрело |

Практические выводы:

1. Если уже есть Python-инференс в k8s (Whisper/Parakeet/LID), логично сделать streaming-воркер тоже на Python: WebSocket/gRPC, 20–100 мс кадры, VAD и turn detector рядом с аудио. JS-фронт держит сессию, авторизацию, UI и вызывает воркер.
2. Если продукт целиком на TypeScript — берите LiveKit Agents Node: там есть Silero VAD и мультиязычный turn detector, а тяжёлый ASR всё равно выносится в Python-микросервис по gRPC. Это нормальная архитектура, просто появляется ещё один язык и сетевой хоп.
3. Язык не определяет задержку. И Python, и Node однопоточны по event loop; проблема не в языке, а в блокирующих вызовах. Ресемплинг, AEC и тяжёлый DSP нельзя гонять в event loop — только в native/отдельном потоке/процессе. И не делайте HTTP-запрос на каждый 20-мс кадр: только стриминговый WebSocket/gRPC и батчи 20–100 мс.
4. n8n/Dify для реального времени не подходят — это control plane: провижининг, пост-анализ, уведомления. Аудио-пайплайн туда не тащите.
5. Barge-in-политику держите там, где живёт медиа-сессия: если медиа в Node — state machine в Node; если Pipecat — в Python. Дробить VAD-решение и стоп TTS по разным процессам — лишняя задержка.

Итого: Python — для аудио и моделей, JS — для фронта и оркестрации. Исключение — TS-команда без Python-экспертизы: LiveKit Agents Node + Python-инференс как отдельный сервис.

## Источники

- NVIDIA RTX 2000 Ada Generation — https://www.nvidia.com/en-eu/products/workstations/rtx-2000/
- Nemotron-3.5-ASR-Streaming-0.6B — https://huggingface.co/nvidia/nemotron-3.5-asr-streaming-0.6b
- GigaAM-v4 — https://huggingface.co/ai-sage/GigaAM-v4
- GigaAM-Multilingual-v2 — https://huggingface.co/ai-sage/GigaAM-Multilingual-v2
- GigaAM GitHub — https://github.com/salute-developers/GigaAM
- Parakeet-TDT-0.6B-v3 — https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3
- Voxtral-Mini-4B-Realtime — https://huggingface.co/mistralai/Voxtral-Mini-4B-Realtime-2602
- Linagora: Voxtral на 16 GB — https://linagora.com/index.php/en/running-sliding-window-decoder-forever-unbounded-real-time-transcription-vllm
- Kyutai STT 1B — https://huggingface.co/kyutai/stt-1b-en_fr
- T-one — https://huggingface.co/t-tech/T-one
- Vosk streaming ru — https://huggingface.co/alphacep/vosk-model-small-streaming-ru
- sherpa-onnx — https://github.com/k2-fsa/sherpa-onnx
- Silero VAD — https://github.com/snakers4/silero-vad
- TEN VAD — https://github.com/TEN-framework/ten-vad
- Smart Turn v3.2 — https://huggingface.co/pipecat-ai/smart-turn-v3
- LiveKit turn detector — https://huggingface.co/livekit/turn-detector
- LiveKit adaptive interruption — https://livekit.com/blog/adaptive-interruption-handling
- VoxLingua107 — https://huggingface.co/speechbrain/lang-id-voxlingua107-ecapa
- MMS-LID-126 — https://huggingface.co/facebook/mms-lid-126
- NVIDIA NIM ASR support matrix — https://docs.nvidia.com/nim/speech/26.11.0/reference/support-matrix/asr.html
- Open-source STT 2026: GPU needs — https://www.thundercompute.com/blog/best-open-source-speech-to-text-models
- LID на реальной телефонии (Latvian/Russian) — https://convershake.com/blog/latvian-russian-language-detection-benchmark
- Pipecat for TypeScript developers — https://micdrop.dev/blog/pipecat-typescript
- Pipecat vs LiveKit Agents — https://micdrop.dev/blog/pipecat-vs-livekit-agents
- LiveKit Agents for Node.js — https://github.com/livekit/agents-js
- LiveKit turn detector docs — https://docs.livekit.io/agents/logic/turns/turn-detector.md
- Diagnosing blocked event loops — https://livekit.com/blog/diagnosing-blocked-event-loops
