"""Genuine Thai CTC forced alignment using Wav2Vec2 (optional, host-side only).

Runtime characteristics:
- CPU only (optional dependency; not installed in the lean reels-engine Docker image).
- Uses ~1.5 GB RAM during inference.
- Performs a one-time model download (~1.2 GB) into ``model_dir`` or the local
  Hugging Face cache on first run.
- Word and character timings returned by this module are real acoustic
  measurements from CTC Viterbi forced alignment, never interpolated or
  estimated timings.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
from typing import Any

MODEL_ID = "airesearch/wav2vec2-large-xlsr-53-th"
TARGET_SAMPLE_RATE = 16000

logger = logging.getLogger(__name__)

_MODEL_CACHE: dict[tuple[str, str], tuple[Any, Any]] = {}


def _import_deps():
    """Lazily import heavy alignment dependencies so module import stays lean."""
    try:
        import numpy as np
        import soundfile as sf
        import torch
        from scipy.signal import resample_poly
        from transformers import AutoProcessor, Wav2Vec2ForCTC
    except ImportError as exc:
        raise RuntimeError(
            f"Missing optional alignment dependency ({exc}). "
            "Install host-side alignment packages with: "
            "pip install -r requirements-align.txt "
            "--index-url https://download.pytorch.org/whl/cpu"
        ) from exc
    return np, sf, torch, resample_poly, AutoProcessor, Wav2Vec2ForCTC


def _load_model(model_dir: str | None, device: str):
    """Load and cache the Wav2Vec2ForCTC model and processor."""
    _, _, _, _, AutoProcessor, Wav2Vec2ForCTC = _import_deps()

    source = model_dir if model_dir else MODEL_ID
    if model_dir and not os.path.exists(model_dir):
        raise RuntimeError(f"Model directory does not exist: {model_dir}")

    cache_key = (source, str(device))
    cached = _MODEL_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        processor = AutoProcessor.from_pretrained(source)
        model = Wav2Vec2ForCTC.from_pretrained(source)
        model.to(device)
        model.eval()
    except Exception as exc:
        raise RuntimeError(
            f"Failed to load Wav2Vec2 CTC model/processor from '{source}': {exc}"
        ) from exc

    _MODEL_CACHE[cache_key] = (processor, model)
    return processor, model


@contextmanager
def _ensure_wav_path(audio_path: str):
    """Yield a WAV file path, decoding MP3 to a temporary WAV via ffmpeg when needed."""
    if not audio_path or not os.path.isfile(audio_path):
        raise RuntimeError(f"Audio file not found: {audio_path}")

    ext = os.path.splitext(audio_path)[1].lower()
    if ext != ".mp3":
        yield audio_path
        return

    with tempfile.TemporaryDirectory(prefix="align_ctc_") as tmp_dir:
        tmp_wav = os.path.join(tmp_dir, "decoded.wav")
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            audio_path,
            "-ac",
            "1",
            "-ar",
            str(TARGET_SAMPLE_RATE),
            "-f",
            "wav",
            tmp_wav,
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
        except FileNotFoundError as exc:
            raise RuntimeError(
                "ffmpeg is required to decode MP3 input but was not found in PATH."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise RuntimeError(
                f"ffmpeg failed to decode MP3 '{audio_path}': {stderr or exc}"
            ) from exc

        if not os.path.isfile(tmp_wav) or os.path.getsize(tmp_wav) == 0:
            raise RuntimeError(f"ffmpeg produced an empty WAV file for '{audio_path}'.")
        yield tmp_wav


def _load_audio_16k_mono(wav_path: str):
    """Read audio with soundfile, convert to mono float32, resample to 16 kHz."""
    try:
        import numpy as np
        import soundfile as sf
        from scipy.signal import resample_poly
    except ImportError as exc:
        raise RuntimeError(
            f"Missing optional alignment dependency ({exc}). "
            "Install host-side alignment packages with: "
            "pip install -r requirements-align.txt "
            "--index-url https://download.pytorch.org/whl/cpu"
        ) from exc

    try:
        audio, sample_rate = sf.read(wav_path, dtype="float32", always_2d=False)
    except Exception as exc:
        raise RuntimeError(f"Failed to read audio file '{wav_path}': {exc}") from exc

    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim > 1:
        audio = audio.mean(axis=-1, dtype=np.float32)

    if audio.size == 0 or not sample_rate or int(sample_rate) <= 0:
        raise RuntimeError(
            f"Audio file '{wav_path}' is empty or has an invalid sample rate ({sample_rate})."
        )

    if not np.all(np.isfinite(audio)):
        raise RuntimeError(f"Audio file '{wav_path}' contains non-finite samples.")

    sr = int(sample_rate)
    if sr != TARGET_SAMPLE_RATE:
        g = math.gcd(sr, TARGET_SAMPLE_RATE)
        up = TARGET_SAMPLE_RATE // g
        down = sr // g
        audio = resample_poly(audio, up, down).astype(np.float32, copy=False)
        sr = TARGET_SAMPLE_RATE

    if audio.size == 0:
        raise RuntimeError(f"Resampled audio from '{wav_path}' is empty.")

    audio_seconds = float(audio.shape[0]) / float(sr)
    if audio_seconds <= 0.0:
        raise RuntimeError(f"Audio duration must be positive (got {audio_seconds}).")

    return audio, audio_seconds


def _compute_emissions(audio, processor, model, device: str):
    """Run Wav2Vec2ForCTC forward pass and return (T, V) log-probabilities."""
    np, _, torch, _, _, _ = _import_deps()

    try:
        inputs = processor(
            audio,
            sampling_rate=TARGET_SAMPLE_RATE,
            return_tensors="pt",
            padding=False,
        )
        input_values = inputs["input_values"].to(device)
        attention_mask = inputs.get("attention_mask")
        if attention_mask is not None:
            attention_mask = attention_mask.to(device)

        with torch.no_grad():
            if attention_mask is not None:
                logits = model(input_values, attention_mask=attention_mask).logits[0]
            else:
                logits = model(input_values).logits[0]
            log_probs = torch.log_softmax(logits, dim=-1)
    except Exception as exc:
        raise RuntimeError(f"Acoustic model inference failed: {exc}") from exc

    emissions = log_probs.detach().cpu().numpy().astype(np.float64, copy=False)
    if emissions.ndim != 2 or emissions.shape[0] == 0 or emissions.shape[1] == 0:
        raise RuntimeError(
            f"Acoustic model returned invalid emissions shape: {emissions.shape}."
        )
    if np.any(np.isnan(emissions)) or np.any(np.isposinf(emissions)):
        raise RuntimeError("Acoustic model emissions contain NaN or +inf values.")

    return emissions


def _tokenize_transcript(text: str, tokenizer, vocab_size: int):
    """Map transcript characters to CTC token IDs and word indices.

    Characters not known to the tokenizer vocabulary are skipped and counted.
    """
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("Transcript text must be a non-empty string.")

    blank_id = getattr(tokenizer, "pad_token_id", None)
    if blank_id is None or not isinstance(blank_id, int) or not (0 <= blank_id < vocab_size):
        raise RuntimeError(
            f"Tokenizer pad_token_id (CTC blank id) is missing or invalid: {blank_id!r}."
        )

    unk_id = getattr(tokenizer, "unk_token_id", None)
    vocab = tokenizer.get_vocab() if hasattr(tokenizer, "get_vocab") else None

    # Split words on whitespace (matching app/render.py text.split()) and map each char position.
    words_list: list[str] = []
    char_to_word: list[int | None] = [None] * len(text)
    for word_idx, match in enumerate(re.finditer(r"\S+", text)):
        words_list.append(match.group(0))
        for pos in range(match.start(), match.end()):
            char_to_word[pos] = word_idx

    chars = list(text)
    raw_ids = tokenizer.convert_tokens_to_ids(chars)
    if isinstance(raw_ids, int):
        raw_ids = [raw_ids]

    label_ids: list[int] = []
    label_meta: list[dict[str, Any]] = []
    skipped_chars = 0

    for pos, (ch, tid) in enumerate(zip(chars, raw_ids)):
        is_known = (
            tid is not None
            and isinstance(tid, int)
            and 0 <= tid < vocab_size
            and tid != blank_id
            and (unk_id is None or tid != unk_id)
            and (vocab is None or ch in vocab)
        )
        if not is_known:
            skipped_chars += 1
            continue
        label_ids.append(tid)
        label_meta.append(
            {
                "char": ch,
                "pos": pos,
                "word_idx": char_to_word[pos],
            }
        )

    logger.info(
        "Tokenized transcript: %d alignable chars, %d skipped out-of-vocab chars",
        len(label_ids),
        skipped_chars,
    )

    if not label_ids:
        raise RuntimeError(
            "CTC alignment impossible: no characters in transcript exist in the model vocabulary."
        )

    return blank_id, label_ids, label_meta, words_list, skipped_chars


def _ctc_viterbi_align(emissions, label_ids: list[int], blank_id: int):
    """Run vectorised CTC Viterbi forced alignment over the 2L+1 state graph.

    Returns a list of (start_frame, end_frame_exclusive) pairs, one per label.
    """
    try:
        import numpy as np
    except ImportError as exc:
        raise RuntimeError(
            f"Missing optional alignment dependency ({exc}). "
            "Install host-side alignment packages with: "
            "pip install -r requirements-align.txt "
            "--index-url https://download.pytorch.org/whl/cpu"
        ) from exc

    num_frames, vocab_size = emissions.shape
    num_labels = len(label_ids)

    if num_labels == 0:
        raise RuntimeError("CTC alignment impossible: empty label sequence.")
    if num_frames < num_labels:
        raise RuntimeError(
            f"CTC alignment impossible: audio has fewer frames (T={num_frames}) "
            f"than target labels (L={num_labels})."
        )

    num_repeats = sum(
        1 for k in range(1, num_labels) if label_ids[k] == label_ids[k - 1]
    )
    min_frames = num_labels + num_repeats
    if num_frames < min_frames:
        raise RuntimeError(
            f"CTC alignment impossible: audio frames (T={num_frames}) is smaller than "
            f"minimum required frames ({min_frames} for L={num_labels} labels with "
            f"{num_repeats} adjacent repeated characters)."
        )

    num_states = 2 * num_labels + 1
    states = np.full(num_states, blank_id, dtype=np.int64)
    states[1::2] = np.asarray(label_ids, dtype=np.int64)

    if np.any((states < 0) | (states >= vocab_size)):
        raise RuntimeError("CTC state token IDs are out of vocabulary range.")

    # Skip transition (s - 2 -> s) is allowed only between two distinct adjacent label states.
    skip_allowed = np.zeros(num_states, dtype=bool)
    for k in range(1, num_labels):
        if label_ids[k] != label_ids[k - 1]:
            skip_allowed[2 * k + 1] = True

    neg_inf = -np.inf
    log_alpha = np.full(num_states, neg_inf, dtype=np.float64)
    log_alpha[0] = emissions[0, states[0]]
    log_alpha[1] = emissions[0, states[1]]

    if not np.any(np.isfinite(log_alpha)):
        raise RuntimeError(
            "CTC Viterbi alignment impossible: initial frame t=0 has all -inf scores."
        )

    # Backpointers store the state delta in {0 (stay), 1 (advance), 2 (skip)}.
    backptr = np.zeros((num_frames, num_states), dtype=np.int8)

    adv = np.full(num_states, neg_inf, dtype=np.float64)
    skip = np.full(num_states, neg_inf, dtype=np.float64)

    for t in range(1, num_frames):
        stay = log_alpha

        adv[0] = neg_inf
        adv[1:] = log_alpha[:-1]

        skip[:2] = neg_inf
        skip[2:] = np.where(skip_allowed[2:], log_alpha[:-2], neg_inf)

        best = stay.copy()
        bp = np.zeros(num_states, dtype=np.int8)

        better_adv = adv > best
        best = np.where(better_adv, adv, best)
        bp = np.where(better_adv, 1, bp)

        better_skip = skip > best
        best = np.where(better_skip, skip, best)
        bp = np.where(better_skip, 2, bp)

        emit_t = emissions[t, states]
        log_alpha = best + emit_t
        backptr[t] = bp

        if not np.any(np.isfinite(log_alpha)):
            raise RuntimeError(
                f"CTC Viterbi alignment impossible: all states became -inf at frame {t}/{num_frames}."
            )

    end_label_score = log_alpha[num_states - 2]
    end_blank_score = log_alpha[num_states - 1]
    if not (np.isfinite(end_label_score) or np.isfinite(end_blank_score)):
        raise RuntimeError(
            "CTC Viterbi alignment failed: no finite path reached the end of the transcript."
        )

    curr_state = num_states - 1 if end_blank_score >= end_label_score else num_states - 2
    path = [0] * num_frames
    s = curr_state
    for t in range(num_frames - 1, -1, -1):
        path[t] = s
        if t > 0:
            s -= int(backptr[t, s])

    starts = [-1] * num_labels
    ends = [-1] * num_labels
    for t, state_idx in enumerate(path):
        if state_idx % 2 == 1:
            k = (state_idx - 1) // 2
            if starts[k] == -1:
                starts[k] = t
            elif ends[k] != t - 1:
                raise RuntimeError(
                    f"CTC backtrace produced non-contiguous frames for label index {k}."
                )
            ends[k] = t

    spans: list[tuple[int, int]] = []
    for k in range(num_labels):
        if starts[k] == -1 or ends[k] < starts[k]:
            raise RuntimeError(
                f"CTC backtrace missed label index {k}; forced alignment is incomplete."
            )
        spans.append((starts[k], ends[k] + 1))

    return spans


def _build_and_validate_words(
    label_meta: list[dict[str, Any]],
    spans: list[tuple[int, int]],
    words_list: list[str],
    num_frames: int,
    frame_seconds: float,
    duration: float,
) -> list[dict[str, Any]]:
    """Convert label frame spans to word timings and enforce post-conditions."""
    if len(label_meta) != len(spans):
        raise RuntimeError(
            f"Label/span count mismatch: {len(label_meta)} labels vs {len(spans)} spans."
        )

    aligned_chars_all: list[str] = []
    word_buckets: dict[int, list[list[Any]]] = {}

    for meta, (f_start, f_end_excl) in zip(label_meta, spans):
        start_sec = float(f_start) * frame_seconds
        end_sec = duration if f_end_excl == num_frames else float(f_end_excl) * frame_seconds
        aligned_chars_all.append(meta["char"])

        word_idx = meta["word_idx"]
        if word_idx is not None:
            word_buckets.setdefault(word_idx, []).append([meta["char"], start_sec, end_sec])

    words_out: list[dict[str, Any]] = []
    for word_idx, word_text in enumerate(words_list):
        char_entries = word_buckets.get(word_idx)
        if not char_entries:
            logger.info(
                "Skipping whitespace-delimited token %r with no in-vocabulary characters",
                word_text,
            )
            continue
        words_out.append(
            {
                "word": word_text,
                "start": char_entries[0][1],
                "end": char_entries[-1][2],
                "chars": char_entries,
            }
        )

    if not words_out:
        raise RuntimeError(
            "CTC alignment produced no aligned words (no non-whitespace vocabulary characters)."
        )

    # Post-condition 1: within each word, 0 <= start <= end <= duration; ordered non-decreasing starts.
    prev_word_start = -1.0
    output_chars: list[str] = []
    for idx, entry in enumerate(words_out):
        w_start = entry["start"]
        w_end = entry["end"]
        if not (math.isfinite(w_start) and math.isfinite(w_end)):
            raise RuntimeError(f"Post-condition violated: non-finite timing on word {idx}.")
        if not (0.0 <= w_start <= w_end <= duration):
            raise RuntimeError(
                f"Post-condition violated on word {idx} ({entry['word']!r}): "
                f"expected 0 <= {w_start} <= {w_end} <= {duration}."
            )
        if idx > 0 and w_start < prev_word_start:
            raise RuntimeError(
                f"Post-condition violated: word {idx} start ({w_start}) < "
                f"previous word start ({prev_word_start})."
            )
        prev_word_start = w_start

        prev_char_start = -1.0
        for ch, c_start, c_end in entry["chars"]:
            if not (0.0 <= c_start <= c_end <= duration):
                raise RuntimeError(
                    f"Post-condition violated on char {ch!r}: "
                    f"expected 0 <= {c_start} <= {c_end} <= {duration}."
                )
            if prev_char_start >= 0.0 and c_start < prev_char_start:
                raise RuntimeError(
                    f"Post-condition violated: char {ch!r} start ({c_start}) < "
                    f"previous char start ({prev_char_start})."
                )
            prev_char_start = c_start
            output_chars.append(ch)

    # Post-condition 2: every character of text in the vocabulary appears exactly once.
    expected_all = [m["char"] for m in label_meta]
    expected_word_chars = [m["char"] for m in label_meta if m["word_idx"] is not None]
    if aligned_chars_all != expected_all or output_chars != expected_word_chars:
        raise RuntimeError(
            "Post-condition violated: aligned characters do not match in-vocabulary transcript characters."
        )

    return words_out


def _align_with_metadata(
    wav_path: str,
    text: str,
    model_dir: str | None = None,
    device: str = "cpu",
) -> dict[str, Any]:
    """Run full CTC forced alignment and return words plus frame metadata."""
    _import_deps()

    with _ensure_wav_path(wav_path) as resolved_wav:
        audio, audio_seconds = _load_audio_16k_mono(resolved_wav)

    processor, model = _load_model(model_dir=model_dir, device=device)
    emissions = _compute_emissions(audio, processor, model, device=device)

    num_frames, vocab_size = emissions.shape
    frame_seconds = audio_seconds / float(num_frames)

    blank_id, label_ids, label_meta, words_list, skipped_chars = _tokenize_transcript(
        text, processor.tokenizer, vocab_size
    )
    spans = _ctc_viterbi_align(emissions, label_ids, blank_id)
    words = _build_and_validate_words(
        label_meta=label_meta,
        spans=spans,
        words_list=words_list,
        num_frames=num_frames,
        frame_seconds=frame_seconds,
        duration=audio_seconds,
    )

    return {
        "words": words,
        "frames": int(num_frames),
        "frame_seconds": float(frame_seconds),
        "skipped_chars": int(skipped_chars),
    }


def align_words(wav_path, text, model_dir=None, device="cpu"):
    """CTC forced alignment of a known transcript against its audio.

    Returns list[dict] in order:
      {"word": str, "start": float, "end": float,
       "chars": [[char, start, end], ...]}
    Raises RuntimeError when the model/deps are missing or the alignment is impossible.
    Never returns uniform/estimated timings.
    """
    return _align_with_metadata(
        wav_path=wav_path,
        text=text,
        model_dir=model_dir,
        device=device,
    )["words"]


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for standalone Thai CTC forced alignment."""
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(levelname)s: %(message)s",
    )
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Thai CTC forced alignment using Wav2Vec2 (CPU-only)."
    )
    parser.add_argument("audio", help="Path to input audio file (.wav or .mp3).")
    parser.add_argument("text", help="Known transcript text to force-align.")
    parser.add_argument(
        "--model-dir",
        default=None,
        help=f"Optional local model directory (defaults to Hugging Face '{MODEL_ID}').",
    )
    args = parser.parse_args(argv)

    try:
        result = _align_with_metadata(
            wav_path=args.audio,
            text=args.text,
            model_dir=args.model_dir,
            device="cpu",
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
