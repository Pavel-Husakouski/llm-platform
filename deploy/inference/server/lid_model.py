"""LID (language identification) — VoxLingua107 ECAPA-TDNN, общий модуль.

Загружает ONNX-модель christopherthompson81/voxlingua107-lid-onnx (onnxruntime CPU) и
lang_map.json из HF-кэша. Используется и whisper-транскрибацией (in-process, language=auto),
и отдельным LID-сервисом (lid.py). Модель сырая: вход 16 kHz mono float32 [1, samples],
выход — 107 logits; препроцессинг (FBANK/нормализация) уже внутри графа.
"""
import json
import os
import time

import numpy as np

LID_MODEL_NAME = os.environ.get("LID_MODEL_NAME", "christopherthompson81/voxlingua107-lid-onnx")
LID_CONFIDENCE_THRESHOLD = float(os.environ.get("LID_CONFIDENCE_THRESHOLD", "0.7"))
# На клипах короче этого LID ненадёжен (VoxLingua107 уверенно ошибается на <3–5с, см. LID-gate-plan.md):
# язык не форсим, Whisper детектит сам.
LID_MIN_DURATION_SECONDS = float(os.environ.get("LID_MIN_DURATION_SECONDS", "3.0"))
# Whitelist языков, которые LID может вернуть в Whisper: на коротких клипах вылезает уверенная
# экзотика (ba/is/sr), и Whisper декодирует в неё. Пустая строка отключает whitelist.
LID_LANG_WHITELIST = frozenset(
    c.strip().lower()
    for c in os.environ.get("LID_LANG_WHITELIST", "ru,en,uk,de,fr,es,it,pt,pl,tr").split(",")
    if c.strip()
)

# Whisper (large-v3 / turbo) поддерживает эти 100 кодов. VoxLingua107 отдаёт ISO-коды,
# в основном совпадающие; единственное расхождение — иврит: VoxLingua `iw` → Whisper `he`.
WHISPER_LANGS = frozenset("""
af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr
gl gu ha haw he hi hr ht hu hy id is it ja jw ka kk km kn ko la lb ln lo lt lv
mg mi mk ml mn mr ms mt my ne nl nn no oc pa pl ps pt ro ru sa sd si sk sl sn
so sq sr su sv sw ta te tg th tk tl tr tt uk ur uz vi yi yo yue zh
""".split())
ISO_TO_WHISPER = {"iw": "he"}

_sess = None   # onnxruntime.InferenceSession или None, если LID не загрузился
_input = None  # имя входного тензора
_logits = None # имя выхода logits [1, 107]
_iso = None    # class index -> ISO-код (107)
_name = None   # class index -> человекочитаемое имя (107)


def load():
    """Загрузить ONNX-сессию + lang_map (идемпотентно)."""
    global _sess, _input, _logits, _iso, _name
    if _sess is not None:
        return
    import onnxruntime as ort
    from huggingface_hub import snapshot_download

    t0 = time.time()
    path = snapshot_download(LID_MODEL_NAME)
    sess = ort.InferenceSession(
        os.path.join(path, "voxlingua107.onnx"), providers=["CPUExecutionProvider"]
    )
    _input = sess.get_inputs()[0].name
    # Выходов два: logits [1, 107] и embedding [1, 256] — берём по числу классов.
    _logits = next(o.name for o in sess.get_outputs() if o.shape[-1] == 107)
    with open(os.path.join(path, "lang_map.json")) as fh:
        lang_map = json.load(fh)
    _iso = [lang_map[str(i)]["iso"] for i in range(len(lang_map))]
    _name = [lang_map[str(i)]["name"] for i in range(len(lang_map))]
    _sess = sess
    print(f"[lid] {LID_MODEL_NAME} ready in {time.time() - t0:.1f}s", flush=True)


def available() -> bool:
    return _sess is not None


def predict(audio: np.ndarray) -> dict | None:
    """16 kHz mono float32 -> {"iso", "name", "confidence"} (сырой top-1, без порога).

    None — если модель не загружена или инференс упал.
    """
    if _sess is None or audio.size == 0:
        return None
    try:
        x = np.ascontiguousarray(audio, dtype=np.float32).reshape(1, -1)
        logits = _sess.run([_logits], {_input: x})[0][0]
    except Exception:  # LID — вспомогательный: любой сбой -> None, не роняем запрос
        return None
    logits = logits - logits.max()  # численно стабильный softmax
    probs = np.exp(logits)
    probs /= probs.sum()
    idx = int(probs.argmax())
    conf = float(probs[idx])
    if not np.isfinite(conf):
        return None
    return {"iso": _iso[idx], "name": _name[idx], "confidence": conf}


def detect_whisper_language(audio: np.ndarray) -> str | None:
    """Whisper-код языка либо None: короткий клип, низкий confidence, язык вне whitelist
    или код не мапится в Whisper."""
    if audio.size / 16000.0 < LID_MIN_DURATION_SECONDS:
        return None
    pred = predict(audio)
    if pred is None or pred["confidence"] < LID_CONFIDENCE_THRESHOLD:
        return None
    code = ISO_TO_WHISPER.get(pred["iso"], pred["iso"])
    if code not in WHISPER_LANGS:
        return None
    if LID_LANG_WHITELIST and code not in LID_LANG_WHITELIST:
        return None
    return code
