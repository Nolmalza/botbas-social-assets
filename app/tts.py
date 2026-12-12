"""TTS providers: Edge (default, WordBoundary karaoke), ElevenLabs, Google (prepared), and dummy."""
import asyncio
import base64
import concurrent.futures
import hashlib
import json
import os
import random
import shutil
import subprocess
import time

import requests

API = "https://api.elevenlabs.io/v1"
KEY = os.environ.get("ELEVENLABS_API_KEY", "")
MODEL = os.environ.get("ELEVEN_MODEL", "eleven_v4")
FALLBACK_MODEL = os.environ.get("ELEVEN_FALLBACK_MODEL", "eleven_v4_turbo")
FALLBACK_BELOW = int(os.environ.get("FALLBACK_WHEN_CREDITS_BELOW", "15000"))
PROVIDER = (os.environ.get("TTS_PROVIDER") or "edge").strip().lower()

CACHE = os.path.join(os.environ.get("DATA_DIR", "/data"), "tts_cache")
STATS = {"hits": 0, "misses": 0, "chars_billed": 0, "voice_fallbacks": 0}

SPEED = float(os.environ.get("VOICE_SPEED", "1.0"))   # 0.7-1.2; >1 = faster, less drawn-out speech
STITCH = os.environ.get("TTS_STITCH", "1") != "0"     # send neighbour sentences as context (smoother prosody)
_STITCH_OK = {"v": True}
_SPEED_OK = {"v": True}

_VALID_PROVIDERS = {"edge", "elevenlabs", "google", "dummy"}
_HERE = os.path.dirname(os.path.abspath(__file__))
# repo layout: <root>/app/tts.py + <root>/config/voices.json; Docker image: /app/tts.py + /app/config/voices.json
_VOICES_CONFIG_CANDIDATES = [
    os.path.join(_HERE, "config", "voices.json"),
    os.path.join(os.path.dirname(_HERE), "config", "voices.json"),
]
_VOICES_CONFIG_PATH = _VOICES_CONFIG_CANDIDATES[0]
_DEFAULT_EDGE_VOICE = "th-TH-PremwadeeNeural"


def _load_voices_config():
    paths = ([os.environ["VOICES_CONFIG"]] if os.environ.get("VOICES_CONFIG") else []) + _VOICES_CONFIG_CANDIDATES
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            continue
    return {
            "version": 2,
            "default_provider": "edge",
            "default_alias": "default",
            "aliases": {"default": {"edge": _DEFAULT_EDGE_VOICE}},
            "providers": {
                "edge": {
                    "rate": "+15%",
                    "fallback_voices": ["th-TH-NiwatNeural"],
                    "voices": {"default": _DEFAULT_EDGE_VOICE},
                },
                "google": {
                    "model": "chirp-3-hd",
                    "language_code": "th-TH",
                    "voices": {"default": ""},
                },
                "elevenlabs": {"voices": {}},
            },
        }


def _check_provider():
    if PROVIDER not in _VALID_PROVIDERS:
        raise ValueError(f"unsupported TTS_PROVIDER: {PROVIDER!r} (expected one of {sorted(_VALID_PROVIDERS)})")


def _edge_rate():
    env_rate = (os.environ.get("EDGE_RATE") or "").strip()
    if env_rate:
        return env_rate
    cfg = _load_voices_config()
    return (cfg.get("providers", {}).get("edge", {}).get("rate") or "+15%").strip()


def _edge_fallback_voices():
    env_fb = os.environ.get("EDGE_FALLBACK_VOICES", "").strip()
    if env_fb:
        return [v.strip() for v in env_fb.split(",") if v.strip()]
    cfg = _load_voices_config()
    return [v.strip() for v in (cfg.get("providers", {}).get("edge", {}).get("fallback_voices") or []) if v and v.strip()]


def resolve_voice(name):
    """Provider-aware voice resolution.
    - edge: alias lookup (case-insensitive) -> th-TH-* passthrough -> default voice with WARNING.
    - google: alias/config lookup -> th-TH-* passthrough -> default (empty until configured).
    - dummy: returns 'dummy'.
    - elevenlabs: My Voices lookup cached in DATA_DIR/voice_ids.json (exact existing behaviour).
    Never calls the ElevenLabs API when PROVIDER != 'elevenlabs'.
    """
    _check_provider()
    if PROVIDER == "dummy":
        return "dummy"

    cfg = _load_voices_config()
    aliases = {
        ak.strip().lower(): av
        for ak, av in (cfg.get("aliases") or {}).items()
        if isinstance(av, dict)
    }
    raw = (name or "").strip()
    k = raw.lower()
    default_alias = (cfg.get("default_alias") or "default").strip().lower()

    if PROVIDER == "edge":
        edge_cfg = cfg.get("providers", {}).get("edge", {})
        edge_voices = {vk.strip().lower(): vv for vk, vv in (edge_cfg.get("voices") or {}).items()}
        default_voice = (
            (aliases.get(default_alias) or {}).get("edge")
            or edge_voices.get("default")
            or _DEFAULT_EDGE_VOICE
        )
        if not k:
            return default_voice
        if k in aliases and aliases[k].get("edge"):
            return aliases[k]["edge"]
        if k in edge_voices and edge_voices[k]:
            return edge_voices[k]
        if raw.startswith("th-TH-"):
            return raw
        print(f"WARNING: unknown edge voice {raw!r}, falling back to {default_voice}", flush=True)
        return default_voice

    if PROVIDER == "google":
        g_cfg = cfg.get("providers", {}).get("google", {})
        g_voices = {vk.strip().lower(): vv for vk, vv in (g_cfg.get("voices") or {}).items()}
        default_voice = (aliases.get(default_alias) or {}).get("google") or g_voices.get("default") or ""
        if not k:
            return default_voice
        if k in aliases and aliases[k].get("google"):
            return aliases[k]["google"]
        if k in g_voices and g_voices[k]:
            return g_voices[k]
        if raw.startswith("th-TH-"):
            return raw
        return default_voice

    # elevenlabs provider: keep existing My Voices behaviour intact
    el_voices = {
        vk.strip().lower(): vv
        for vk, vv in (cfg.get("providers", {}).get("elevenlabs", {}).get("voices") or {}).items()
    }
    if k in el_voices and el_voices[k]:
        return el_voices[k]

    path = os.path.join(os.environ.get("DATA_DIR", "/data"), "voice_ids.json")
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    if k in cache:
        return cache[k]
    r = requests.get(f"{API}/voices", headers={"xi-api-key": KEY}, timeout=30)
    r.raise_for_status()
    vs = r.json().get("voices", [])
    nm = lambda v: (v.get("name") or "").strip().lower()
    hit = (
        next((v for v in vs if nm(v) == k), None)
        or next((v for v in vs if nm(v).startswith(k)), None)
        or next((v for v in vs if k in nm(v)), None)
    )
    if not hit:
        raise RuntimeError(
            f"voice '{name}' not found in My Voices ({len(vs)} voices). Add it from the Voice Library first."
        )
    cache[k] = hit["voice_id"]
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass
    return hit["voice_id"]


def credits_left():
    """Remaining ElevenLabs characters in this billing period, or None if unknown."""
    if PROVIDER != "elevenlabs":
        return None
    try:
        r = requests.get(f"{API}/user/subscription", headers={"xi-api-key": KEY}, timeout=15)
        r.raise_for_status()
        j = r.json()
        return int(j["character_limit"]) - int(j["character_count"])
    except Exception:
        return None


def pick_model():
    _check_provider()
    if PROVIDER == "edge":
        return "edge", None
    if PROVIDER == "google":
        return "google", None
    if PROVIDER == "dummy":
        return "dummy", None
    left = credits_left()
    if left is not None and left < FALLBACK_BELOW:
        return FALLBACK_MODEL, left
    return MODEL, left


def _cache_params(text, voice_id, model):
    if PROVIDER == "edge":
        voice = resolve_voice(voice_id)
        rate = _edge_rate()
        extra = {}
        return voice, rate, extra
    if PROVIDER == "google":
        cfg = _load_voices_config().get("providers", {}).get("google", {})
        voice = (voice_id or "").strip() or (cfg.get("voices") or {}).get("default", "").strip()
        rate = ""
        extra = {"language_code": cfg.get("language_code") or "th-TH", "config_model": cfg.get("model") or "chirp-3-hd"}
        return voice, rate, extra
    if PROVIDER == "dummy":
        return voice_id or "dummy", "", {}
    # elevenlabs
    extra = {"stability": os.environ.get("VOICE_STABILITY", "0.5")}
    if SPEED != 1.0:
        extra["speed"] = SPEED
    return voice_id, "", extra


def _key(provider, voice, model, rate, text, extra):
    payload = [provider, voice, model, rate, text, extra]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def synth_ex(text, out_mp3, voice_id, model, prev_text=None, next_text=None):
    """-> (align, words)
    align: list[(char, start_s, end_s)] covering EVERY character of `text` in order
           (spaces included, zero-length allowed), monotonic non-decreasing.
    words: list[(word_text, start_s, end_s)] absolute seconds from audio start, or [] when the
           provider gives no word boundaries.
    """
    _check_provider()
    os.makedirs(CACHE, exist_ok=True)
    voice, rate, extra = _cache_params(text, voice_id, model)
    k = _key(PROVIDER, voice, model, rate, text, extra)
    mp3 = os.path.join(CACHE, f"{k}.mp3")
    js = os.path.join(CACHE, f"{k}.json")

    if os.path.exists(mp3) and os.path.exists(js):
        shutil.copyfile(mp3, out_mp3)
        os.utime(mp3)
        STATS["hits"] += 1
        with open(js, encoding="utf-8") as f:
            rec = json.load(f)
        if isinstance(rec, dict):
            align = [tuple(x) for x in rec.get("align", [])]
            words = [tuple(x) for x in rec.get("words", [])]
        else:
            align = [tuple(x) for x in rec]
            words = []
        return align, words

    align, words, used_voice = _synth_api(text, out_mp3, voice, model, rate, prev_text, next_text)

    shutil.copyfile(out_mp3, mp3 + ".tmp")
    os.replace(mp3 + ".tmp", mp3)
    rec = {
        "provider": PROVIDER,
        "voice": used_voice,
        "rate": rate,
        "model": model,
        "align": [list(x) for x in align],
        "words": [list(x) for x in words],
    }
    with open(js + ".tmp", "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)
    os.replace(js + ".tmp", js)

    STATS["misses"] += 1
    if PROVIDER not in ("edge", "dummy"):
        STATS["chars_billed"] += len(text)
    return align, words


def synth(text, out_mp3, voice_id, model, prev_text=None, next_text=None):
    """Backwards-compatible wrapper around synth_ex returning only char alignment."""
    align, _ = synth_ex(text, out_mp3, voice_id, model, prev_text, next_text)
    return align


def _synth_api(text, out_mp3, voice, model, rate, prev_text=None, next_text=None):
    if PROVIDER == "edge":
        return _synth_edge(text, out_mp3, voice, rate)
    if PROVIDER == "google":
        return _synth_google(text, out_mp3, voice, model)
    if PROVIDER == "dummy":
        return _dummy(text, out_mp3)
    return _synth_elevenlabs(text, out_mp3, voice, model, prev_text, next_text)


# ---------- Edge TTS provider ----------
def _run_coro(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


def _edge_transient_errors():
    errs = [OSError, asyncio.TimeoutError]
    try:
        import edge_tts.exceptions as ee
        for name in ("NoAudioReceived", "UnexpectedResponse", "WebSocketError"):
            cls = getattr(ee, name, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                errs.append(cls)
    except Exception:
        pass
    try:
        import aiohttp
        errs.append(aiohttp.ClientError)
    except Exception:
        pass
    return tuple(errs)


async def _edge_stream_once(text, voice, rate):
    import edge_tts
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    audio = bytearray()
    words = []
    async for chunk in comm.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            data = chunk.get("data")
            if data:
                audio.extend(data)
        elif ctype == "WordBoundary":
            offset = chunk.get("offset", 0)
            duration = chunk.get("duration", 0)
            start_s = max(0.0, offset / 1e7)
            end_s = max(start_s, (offset + duration) / 1e7)
            words.append((chunk.get("text", ""), start_s, end_s))
    if not audio:
        raise edge_tts.exceptions.NoAudioReceived("no audio bytes received from edge-tts")
    return bytes(audio), words


def _edge_attempt_voice(text, voice, rate):
    transient = _edge_transient_errors()
    timeout_s = float(os.environ.get("EDGE_TIMEOUT", "60"))
    last_err = None
    for attempt in range(3):
        try:
            return _run_coro(asyncio.wait_for(_edge_stream_once(text, voice, rate), timeout=timeout_s))
        except transient as e:
            last_err = e
            if attempt < 2:
                time.sleep((1.5 ** attempt) + random.uniform(0.05, 0.25))
    short_msg = str(last_err).strip().replace("\n", " ")[:200]
    raise RuntimeError(f"edge tts failed after 3 attempts: {type(last_err).__name__}: {short_msg}")


def _probe_mp3_duration(mp3_path, text_len):
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", mp3_path,
            ],
            capture_output=True, text=True, check=True, timeout=15,
        )
        d = float(r.stdout.strip())
        if d > 0:
            return d
    except Exception:
        pass
    return max(1.0, text_len * 0.075)


def _proportional_align(text, duration):
    if not text:
        return []
    dur = max(0.0, float(duration))
    step = dur / len(text)
    return [(c, i * step, (i + 1) * step) for i, c in enumerate(text)]


def _assign_span(slots, a, b, start_s, end_s):
    if b <= a:
        return
    s = max(0.0, float(start_s))
    e = max(s, float(end_s))
    span_len = b - a
    step = (e - s) / span_len
    for k in range(span_len):
        slots[a + k] = (s + k * step, s + (k + 1) * step)


def _trim_whitespace_span(text, a, b):
    s, e = a, b
    while s < e and text[s].isspace():
        s += 1
    while e > s and text[e - 1].isspace():
        e -= 1
    return (s, e) if s < e else (a, b)


def _words_to_align(text, words, fallback_dur=None):
    """Map Edge WordBoundary events onto every character of `text` in order.
    Guarantees len(align) == len(text), exact character match, and monotonic non-decreasing times.
    """
    n = len(text)
    if n == 0:
        return []
    if not words:
        return _proportional_align(text, fallback_dur if fallback_dur is not None else max(1.0, n * 0.075))

    slots = [None] * n
    cursor = 0
    matched = []     # list of (word_idx, char_start, char_end, ws, we)
    unmatched = []   # list of (word_idx, ws, we)

    for wi, (w_text, ws, we) in enumerate(words):
        ws = max(0.0, float(ws))
        we = max(ws, float(we))
        idx = -1
        wlen = 0
        if w_text:
            idx = text.find(w_text, cursor)
            if idx >= 0:
                wlen = len(w_text)
            elif w_text.strip() and w_text.strip() != w_text:
                stripped = w_text.strip()
                idx = text.find(stripped, cursor)
                if idx >= 0:
                    wlen = len(stripped)
        if idx >= 0 and wlen > 0:
            _assign_span(slots, idx, idx + wlen, ws, we)
            matched.append((wi, idx, idx + wlen, ws, we))
            cursor = idx + wlen
        else:
            unmatched.append((wi, ws, we))

    # Distribute unmatched words across untimed spans between neighbouring matched words
    if unmatched:
        # Build intervals between matched words: (prev_wi, next_wi, span_start_char, span_end_char)
        boundaries = [(-1, 0, 0)] + [(m[0], m[1], m[2]) for m in matched] + [(len(words), n, n)]
        for bi in range(len(boundaries) - 1):
            prev_wi, _, span_a = boundaries[bi]
            next_wi, span_b, _ = boundaries[bi + 1]
            group = [(ws, we) for wi, ws, we in unmatched if prev_wi < wi < next_wi]
            if not group or span_b <= span_a:
                continue
            ta, tb = _trim_whitespace_span(text, span_a, span_b)
            if tb > ta:
                t_start = group[0][0]
                t_end = max(t_start, group[-1][1])
                _assign_span(slots, ta, tb, t_start, t_end)

    # Fill remaining gaps (spaces/dropped chars) with start == end == prev_end and enforce monotonicity
    prev = 0.0
    out = []
    for i, ch in enumerate(text):
        slot = slots[i]
        if slot is None:
            out.append((ch, prev, prev))
        else:
            s, e = slot
            if s < prev:
                s = prev
            if e < s:
                e = s
            out.append((ch, s, e))
            prev = e
    return out


def _synth_edge(text, out_mp3, primary_voice, rate):
    fallbacks = _edge_fallback_voices()
    candidates = [primary_voice] + [v for v in fallbacks if v and v != primary_voice]
    last_err = None
    audio_bytes = None
    words = []
    used_voice = primary_voice

    for idx, voice in enumerate(candidates):
        try:
            audio_bytes, words = _edge_attempt_voice(text, voice, rate)
            used_voice = voice
            if idx > 0:
                print(f"WARNING: edge voice fallback: {primary_voice} -> {used_voice}", flush=True)
                STATS["voice_fallbacks"] += 1
            break
        except RuntimeError as e:
            last_err = e
    else:
        raise last_err

    with open(out_mp3, "wb") as f:
        f.write(audio_bytes)

    if words:
        align = _words_to_align(text, words)
    else:
        dur = _probe_mp3_duration(out_mp3, len(text))
        align = _proportional_align(text, dur)
    return align, words, used_voice


# ---------- Google TTS provider (PREPARED, not active by default) ----------
def _synth_google(text, out_mp3, voice, model):
    """Google Cloud Text-to-Speech (Chirp 3 HD, prepared; not active by default).

    REST v1 `text:synthesize` returns MP3 audio without word/character timestamps for
    Chirp 3 HD voices. An external CTC aligner (`app/align_ctc.py`) is required for
    karaoke timings on this provider. This function never fabricates timings and
    returns `([], [], voice)` when the API provides no timing data.
    """
    api_key = os.environ.get("GOOGLE_TTS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("google tts not configured: GOOGLE_TTS_API_KEY is blank")
    cfg = _load_voices_config().get("providers", {}).get("google", {})
    use_voice = (voice or "").strip() or (cfg.get("voices") or {}).get("default", "").strip()
    if not use_voice:
        raise RuntimeError("google tts voice not configured: voice selection pending owner approval")
    lang = cfg.get("language_code") or "th-TH"
    body = {
        "input": {"text": text},
        "voice": {"languageCode": lang, "name": use_voice},
        "audioConfig": {"audioEncoding": "MP3"},
    }
    url = f"https://texttospeech.googleapis.com/v1/text:synthesize?key={api_key}"
    r = requests.post(url, json=body, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Google TTS error: {r.status_code} {r.text[:300]}")
    j = r.json()
    audio_b64 = j.get("audioContent")
    if not audio_b64:
        raise RuntimeError("Google TTS error: empty audioContent")
    with open(out_mp3, "wb") as f:
        f.write(base64.b64decode(audio_b64))
    # Google REST v1 returns no timing data for Chirp 3 HD; external CTC aligner
    # (app/align_ctc.py) is required for karaoke. Never fabricate timings.
    return [], [], use_voice


# ---------- ElevenLabs provider (intact) ----------
def _synth_elevenlabs(text, out_mp3, voice_id, model, prev_text=None, next_text=None):
    """Write mp3, return (align, [], voice_id)."""
    body = {
        "text": text,
        "model_id": model,
        "voice_settings": {
            "stability": float(os.environ.get("VOICE_STABILITY", "0.5")),
            "similarity_boost": 0.75,
        },
    }
    if SPEED != 1.0 and _SPEED_OK["v"]:
        body["voice_settings"]["speed"] = max(0.7, min(1.2, SPEED))
    if "v2" in model:  # only v2.x models take language_code; v3/v4 auto-detect
        body["language_code"] = "th"
    if STITCH and _STITCH_OK["v"]:
        if prev_text:
            body["previous_text"] = prev_text[-300:]
        if next_text:
            body["next_text"] = next_text[:300]
    last = None
    for _ in range(4):
        try:
            r = requests.post(
                f"{API}/text-to-speech/{voice_id}/with-timestamps?output_format=mp3_44100_128",
                headers={"xi-api-key": KEY, "Content-Type": "application/json"},
                data=json.dumps(body),
                timeout=120,
            )
            if r.status_code == 200:
                j = r.json()
                with open(out_mp3, "wb") as f:
                    f.write(base64.b64decode(j["audio_base64"]))
                a = j.get("alignment") or j.get("normalized_alignment") or {}
                al = list(zip(
                    a.get("characters", []),
                    a.get("character_start_times_seconds", []),
                    a.get("character_end_times_seconds", []),
                ))
                if SPEED != 1.0 and "speed" not in body["voice_settings"]:
                    al = _tempo(out_mp3, al, SPEED)   # model ignored/refused speed: speed up the audio instead
                return al, [], voice_id
            last = f"{r.status_code} {r.text[:300]}"
            if r.status_code in (400, 422) and "speed" in body["voice_settings"] and "speed" in r.text.lower():
                body["voice_settings"].pop("speed")
                _SPEED_OK["v"] = False
                continue
            if r.status_code in (400, 422) and ("previous_text" in body or "next_text" in body):
                # model does not accept context: drop it for this and later requests, retry
                body.pop("previous_text", None)
                body.pop("next_text", None)
                _STITCH_OK["v"] = False
                continue
            if r.status_code in (400, 401, 403, 422):
                break
        except requests.RequestException as e:
            last = str(e)
    raise RuntimeError(f"ElevenLabs error: {last}")


def _tempo(mp3, align, speed):
    """Pitch-preserving speed change with ffmpeg atempo; scale the character timestamps to match."""
    tmp = mp3 + ".tempo.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", mp3, "-filter:a", f"atempo={speed}", "-b:a", "128k", tmp],
        check=True,
    )
    os.replace(tmp, mp3)
    return [(c, st / speed, en / speed) for c, st, en in align]


# ---------- Dummy provider ----------
def _dummy(text, out_mp3):
    dur = max(1.0, len(text) * 0.075)
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
            f"sine=frequency=220:duration={dur}", "-af", "volume=0.05", out_mp3,
        ],
        check=True,
    )
    return _proportional_align(text, dur), [], "dummy"
