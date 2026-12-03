"""macOS MLX TTS backend (spec D5): Qwen3-TTS and MOSS-TTS-Nano on Apple
Silicon via the mlx-audio package. Registered under the NAME "mlx_audio_tts".

mlx-audio's Model.generate() is a generator that yields audio chunks; this
backend adapts those chunks to the shared TTS streaming contract (generate /
generate_stream + set_voice / set_builtin_voice / set_speaker / set_language /
sample_rate), so tts_engine drives it exactly like the ONNX streaming backends.

mlx-audio is an Apple-Silicon-only (Metal) wheel. It is imported LAZILY inside
load(), so importing this module on the Linux/Windows dev venv never touches it;
load() raises BackendLoadError when the wheel is absent, which the accel
resolver treats as a normal fallback to the ONNX cpu row."""
import inspect
import os
import tempfile
import time

import numpy as np

from .backends import register_backend, BackendLoadError

# Short id -> mlx-community HF repo. Unknown ids (the usual case: the catalog
# Deployment.artifact already IS the mlx-community repo) pass straight through.
MLX_TTS_REPOS: dict[str, str] = {}


def _extract_samples(chunk) -> np.ndarray:
    """Adapt one mlx-audio generation chunk to a 1-D float32 numpy array.

    mlx-audio's generate() yields GenerationResult-like objects; across releases
    the audio payload has appeared under `.audio` (an mlx array), with `.samples`
    / `.wav` as aliases, and the object is sometimes the raw array itself.
    Multi-channel outputs (e.g. MOSS-Audio-Tokenizer-Nano returns stereo
    `(samples, 2)`) MUST be downmixed to mono rather than flattened with
    `reshape(-1)`, which would interleave L/R samples at half speed.
    """
    data = chunk
    for attr in ("audio", "samples", "wav"):
        val = getattr(chunk, attr, None)
        if val is not None:
            data = val
            break
    arr = np.asarray(data, dtype=np.float32)
    if arr.ndim == 2:
        if arr.shape[1] <= 8 and arr.shape[1] < arr.shape[0]:
            arr = arr.mean(axis=1)
        elif arr.shape[0] <= 8:
            arr = arr.mean(axis=0)
    return arr.reshape(-1)


def _trim_excess_silence(
    samples: np.ndarray,
    sample_rate: int,
    speed: float = 1.0,
    rms_threshold: float = 0.008,
) -> np.ndarray:
    """Cap only abnormally long dead-air gaps (>750ms) while preserving natural
    sentence pauses (periods/commas).

    WSOLA already scales normal pauses proportionally by 1/speed, so normal
    250-650ms sentence breaks must stay intact — compressing them before WSOLA
    would double-shrink pauses and make sentences run together without breath.
    """
    del speed  # Let WSOLA scale normal pauses proportionally instead of double-shrinking.
    wav = np.asarray(samples, dtype=np.float32).reshape(-1)
    n = wav.size
    frame_len = max(1, int(round(sample_rate * 0.010)))  # 10ms frames
    if n < frame_len * 10:
        return wav

    max_pause_ms = 750.0
    keep_pause_ms = 550.0
    max_pause_frames = max(2, int(round(max_pause_ms / 10.0)))
    keep_half_samples = max(frame_len, int(round((keep_pause_ms * 0.5) * sample_rate / 1000.0)))
    fade_samples = min(keep_half_samples // 2, max(1, int(round(sample_rate * 0.012))))

    num_frames = n // frame_len
    frames = wav[: num_frames * frame_len].reshape(num_frames, frame_len)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    silent = rms < rms_threshold

    # Find contiguous silent runs.
    out_parts: list[np.ndarray] = []
    cursor = 0
    i = 0
    while i < num_frames:
        if not silent[i]:
            i += 1
            continue
        j = i
        while j < num_frames and silent[j]:
            j += 1
        run_len = j - i
        if run_len > max_pause_frames:
            seg_start = i * frame_len
            seg_end = j * frame_len
            is_leading = i == 0
            is_trailing = j == num_frames
            if is_leading:
                pad = min(seg_end - seg_start, int(round(sample_rate * 0.040)))
                cursor = seg_end - pad
            elif is_trailing:
                pad = min(seg_end - seg_start, int(round(sample_rate * 0.060)))
                out_parts.append(wav[cursor : seg_start + pad])
                cursor = n
            else:
                left_end = seg_start + keep_half_samples
                right_start = seg_end - keep_half_samples
                if left_end < right_start:
                    out_parts.append(wav[cursor : left_end - fade_samples])
                    # Smooth crossfade across the splice to avoid clicks.
                    fade_out = np.linspace(1.0, 0.0, fade_samples, dtype=np.float32)
                    fade_in = 1.0 - fade_out
                    blended = (
                        wav[left_end - fade_samples : left_end] * fade_out
                        + wav[right_start : right_start + fade_samples] * fade_in
                    )
                    out_parts.append(blended)
                    cursor = right_start + fade_samples
        i = j

    if cursor < n:
        out_parts.append(wav[cursor:])
    if not out_parts:
        return wav
    return np.concatenate(out_parts).astype(np.float32, copy=False)


def _time_stretch_wsola(
    samples: np.ndarray,
    speed: float,
    sample_rate: int,
) -> np.ndarray:
    """Pitch-preserving WSOLA time-stretching for mono float32 speech.

    Used when the underlying MLX model (e.g. MOSS-TTS 8B / MOSS-TTS-Nano)
    ignores the ``speed`` kwarg. 40ms periodic Hann window with 50% overlap
    and ±15ms correlation search preserves pitch and formants cleanly for
    male and female voices without phase-vocoder metallic artifacts.
    """
    wav = np.asarray(samples, dtype=np.float32).reshape(-1)
    spd = max(0.5, min(2.0, float(speed or 1.0)))
    if abs(spd - 1.0) < 1e-3:
        return wav
    win_len = int(round(sample_rate * 0.040))
    if win_len % 2 != 0:
        win_len += 1
    syn_hop = win_len // 2
    if wav.size < win_len * 2:
        return wav

    delta = int(round(sample_rate * 0.015))
    ana_hop = syn_hop * spd
    # Periodic Hann window sums identically to 1.0 at 50% overlap.
    window = (0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(win_len, dtype=np.float32) / win_len)).astype(np.float32)

    n_in = wav.size
    n_frames = max(1, int(np.floor((n_in - win_len) / ana_hop)) + 1)
    n_out = (n_frames - 1) * syn_hop + win_len
    out = np.zeros(n_out, dtype=np.float32)
    weight = np.zeros(n_out, dtype=np.float32)

    # Frame 0 anchored at index 0.
    out[:win_len] += wav[:win_len] * window
    weight[:win_len] += window
    prev_ana = 0

    for k in range(1, n_frames):
        nom_pos = int(round(k * ana_hop))
        if nom_pos + win_len > n_in:
            nom_pos = n_in - win_len
        nat_pos = prev_ana + syn_hop
        if nat_pos + win_len > n_in:
            best_pos = nom_pos
        else:
            search_lo = max(0, nom_pos - delta)
            search_hi = min(n_in - win_len, nom_pos + delta)
            if search_hi <= search_lo:
                best_pos = search_lo
            else:
                ref = wav[nat_pos : nat_pos + win_len]
                region = wav[search_lo : search_hi + win_len]
                # Cross-correlation via numpy; region length is win_len + <=2*delta.
                corr = np.correlate(region, ref, mode="valid")
                best_pos = search_lo + int(np.argmax(corr))

        syn_pos = k * syn_hop
        out[syn_pos : syn_pos + win_len] += wav[best_pos : best_pos + win_len] * window
        weight[syn_pos : syn_pos + win_len] += window
        prev_ana = best_pos

    mask = weight > 1e-6
    out[mask] /= weight[mask]
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


# Qwen3-TTS CustomVoice (mlx-community/*-CustomVoice-*) baked-in speakers.
# Source of truth at load time is model.get_supported_speakers(); this list is
# the offline voice-picker fallback when the model isn't loaded yet.
QWEN3_CUSTOM_VOICE_SPEAKERS = (
    "vivian", "serena", "uncle_fu", "ryan", "aiden",
    "ono_anna", "sohee", "eric", "dylan",
)
_QWEN3_SPEAKER_META = {
    "vivian": {"language": "zh", "curated": True, "default": True},
    "serena": {"language": "en", "curated": True},
    "uncle_fu": {"language": "zh"},
    "ryan": {"language": "en"},
    "aiden": {"language": "en"},
    "ono_anna": {"language": "ja", "curated": True},
    "sohee": {"language": "ko", "curated": True},
    "eric": {"language": "zh"},      # sichuan dialect in upstream config
    "dylan": {"language": "zh"},     # beijing dialect in upstream config
}


def qwen3_custom_voice_descriptors() -> list[dict]:
    """Voice picker entries for the MLX Qwen3-TTS CustomVoice models."""
    out = []
    for name in QWEN3_CUSTOM_VOICE_SPEAKERS:
        meta = _QWEN3_SPEAKER_META.get(name, {})
        out.append({
            "name": name,
            "language": meta.get("language"),
            "gender": None,
            "curated": bool(meta.get("curated")),
            "unstable": False,
            "default": bool(meta.get("default")),
        })
    return out


@register_backend
class MlxAudioTtsBackend:
    NAME = "mlx_audio_tts"
    # MLX GPU streams are thread-bound (mlx_audio server notes the same).
    # tts_engine drives STREAMING backends in a run_in_executor worker, which
    # then hits: "There is no Stream(gpu, 0) in current thread." Keep one-shot
    # generate on the event-loop thread (same as tts_init/load). Also set
    # THREAD_AFFINE so a future STREAMING=True path stays on that thread.
    STREAMING = False
    THREAD_AFFINE = True
    CLONES = True

    def __init__(self):
        self._model = None
        self._voice = None        # builtin voice name OR a staged reference-clip path
        self._ref_path = None     # temp wav backing a clip clone (cleaned on unload)
        self._ref_text = ""       # reference transcript (ICL) — stored; see checklist
        self._lang = ""
        self._speakers: list[str] = []  # CustomVoice speaker names when available
        self._clone_mode = False  # MOSS-TTS family: generate() wants ref_audio/codes, not voice=
        self._requires_nano_codes = False  # MOSS-TTS-Nano needs builtin codes when no ref_audio
        self._prompt_audio_codes = None  # list[list[int]] from the ONNX builtin manifest
        self.sample_rate = 24000

    # ---- loading -----------------------------------------------------------
    def load(self, model_ref: str, device: str, compute_type: str, config=None) -> None:
        self._model = None
        self._speakers = []
        self._clone_mode = False
        self._requires_nano_codes = False
        self._prompt_audio_codes = None
        try:
            from mlx_audio.tts.utils import load_model
            repo = MLX_TTS_REPOS.get(model_ref, model_ref)
            # The repo is pre-downloaded by native_models; load_model resolves it
            # from the HF cache. device/compute_type are ignored — mlx runs Metal.
            self._model = load_model(repo)
            self.sample_rate = int(getattr(self._model, "sample_rate", 24000) or 24000)
            # Qwen3 CustomVoice exposes get_supported_speakers(); MOSS may not.
            getter = getattr(self._model, "get_supported_speakers", None)
            if callable(getter):
                try:
                    self._speakers = [str(s) for s in (getter() or [])]
                except Exception:
                    self._speakers = []
            # CustomVoice generate() REQUIRES a speaker name — pick a default so
            # a session that never called set_builtin_voice still synthesizes.
            if self._voice is None and self._speakers:
                self._voice = self._default_speaker()
            self._clone_mode = self._detect_clone_mode()
            self._requires_nano_codes = self._detect_requires_nano_codes()
        except Exception as e:  # missing wheel / not Apple Silicon / bad repo → resolver falls back
            self._model = None
            self._speakers = []
            self._clone_mode = False
            self._requires_nano_codes = False
            raise BackendLoadError(str(e))

    def _default_speaker(self) -> str:
        prefs = ("vivian", "serena", "ryan", "aiden")
        for p in prefs:
            if p in self._speakers:
                return p
        return self._speakers[0] if self._speakers else "vivian"

    def _detect_clone_mode(self) -> bool:
        """True for MOSS-TTS-Nano (and siblings) whose generate() clones from
        ``prompt_audio_codes`` / ``ref_audio`` and ignores a speaker ``voice=``.

        Qwen3 CustomVoice exposes get_supported_speakers() and must keep the
        ``voice=`` path. Signature-based detection stays conservative: both
        clone kwargs must be present so an ICL model that only takes ref_audio
        is not misclassified.
        """
        if self._speakers:
            return False
        model_type = str(
            getattr(self._model, "model_type", "")
            or getattr(getattr(self._model, "config", None), "model_type", "")
            or ""
        )
        if "moss" in model_type.lower():
            return True
        gen = getattr(self._model, "generate", None)
        if not callable(gen):
            return False
        try:
            params = inspect.signature(gen).parameters
        except (TypeError, ValueError):
            return False
        return "prompt_audio_codes" in params and "ref_audio" in params

    def _detect_requires_nano_codes(self) -> bool:
        """True for MOSS-TTS-Nano (16-VQ), which needs builtin prompt_audio_codes
        when no ref_audio is provided. Flagship MOSS-TTS 8B (moss_tts_delay / 32-VQ)
        can synthesize without ref_audio and must not receive 16-VQ Nano codes."""
        if not self._clone_mode:
            return False
        model_type = str(
            getattr(self._model, "model_type", "")
            or getattr(getattr(self._model, "config", None), "model_type", "")
            or ""
        ).lower()
        if "nano" in model_type:
            return True
        if "delay" in model_type or "local" in model_type:
            return False
        return True

    # ---- voice / language --------------------------------------------------
    def set_language(self, lang) -> None:
        self._lang = lang or ""

    def set_speaker(self, sid) -> None:
        pass  # mlx voices are named, not a numeric speaker range

    def _resolve_named_speaker(self, name: str | None) -> str:
        """Map a UI/settings voice name onto a supported CustomVoice speaker.

        Stale settings from other models (e.g. MOSS ``Xiaoyu``) must not reach
        generate() — Qwen3 CustomVoice only accepts its own speaker list.
        """
        n = str(name or "").strip()
        if not n:
            return self._default_speaker()
        # Reference-clip path from set_voice() is not a speaker name.
        if self._ref_path and n == self._ref_path:
            return n
        if os.path.isfile(n):
            return n
        if self._speakers:
            for s in self._speakers:
                if s.lower() == n.lower():
                    return s
            return self._default_speaker()
        # Speakers unknown (e.g. MOSS MLX without get_supported_speakers).
        return n

    def set_builtin_voice(self, name: str) -> None:
        self._clear_ref_file()
        self._ref_text = ""
        if self._clone_mode:
            # Store the name; codes resolve lazily in _clone_gen_kwargs so a
            # missing ONNX snapshot during init cannot disable the whole TTS
            # stage (set_voice is called from LocalNativeClient.connect).
            self._voice = str(name or "").strip()
            self._prompt_audio_codes = None
            return
        self._prompt_audio_codes = None
        self._voice = self._resolve_named_speaker(name)

    def set_voice(self, audio, sr, ref_text: str = "") -> None:
        """Zero-shot clone: stage the clip to a temp float32 wav.

        Qwen3 CustomVoice takes that path as ``voice=``. MOSS-TTS-Nano ignores
        ``voice=`` and needs ``ref_audio=`` (or builtin ``prompt_audio_codes``).
        """
        import soundfile
        wav = np.asarray(audio, dtype=np.float32)
        if wav.ndim > 1:
            # Reference clips reach set_voice channel-first ([channels, samples]),
            # matching MOSS._encode_reference and Qwen3TtsOnnxBackend.set_voice —
            # average over the CHANNEL axis (0), not the sample/time axis.
            wav = wav.mean(axis=0).astype(np.float32)
        self._clear_ref_file()
        fd, path = tempfile.mkstemp(prefix="sokuji_mlx_ref_", suffix=".wav")
        os.close(fd)
        # Track the temp path BEFORE writing so a soundfile.write failure can't
        # leak it — the next _clear_ref_file()/unload() then removes it.
        self._ref_path = path
        soundfile.write(path, wav, int(sr))
        self._voice = path
        self._ref_text = ref_text or ""
        self._prompt_audio_codes = None

    def _codes_for_voice(self, name: str | None):
        from .tts_voices import load_builtin_voice_codes
        return load_builtin_voice_codes(name, "moss-tts-nano")

    def _clone_gen_kwargs(self, text, speed) -> dict:
        # moss_tts_nano.generate() requires ref_audio or prompt_audio_codes.
        # Passing voice="Xiaoyu" is silently ignored, then raises ValueError
        # and LocalNativeClient skips the sentence — virtual mic stays silent.
        kw = {"text": str(text or ""), "speed": float(speed)}
        if self._lang:
            kw["lang_code"] = self._lang
        if self._ref_path:
            kw["ref_audio"] = self._ref_path
            if self._ref_text:
                kw["ref_text"] = self._ref_text
            return kw
        if not self._requires_nano_codes:
            # Flagship MOSS-TTS (8B delay / local) synthesizes with its default
            # voice when no ref_audio is set; never feed 16-VQ Nano codes to it.
            return kw
        name = str(self._voice or "").strip()
        if not name or os.path.isfile(name):
            from .tts_voices import default_builtin_voice_name
            name = default_builtin_voice_name(self._lang)
            self._voice = name
        if self._prompt_audio_codes is None:
            self._prompt_audio_codes = self._codes_for_voice(name)
        if not self._prompt_audio_codes:
            raise RuntimeError(
                f"MOSS-TTS voice {name!r} has no prompt_audio_codes; "
                "download the model again or pick a custom reference clip."
            )
        kw["prompt_audio_codes"] = self._prompt_audio_codes
        return kw

    def _gen_kwargs(self, text, speed) -> dict:
        if self._clone_mode:
            return self._clone_gen_kwargs(text, speed)
        tts_model_type = str(
            getattr(getattr(self._model, "config", None), "tts_model_type", "") or ""
        ).lower()
        if self._ref_path:
            if tts_model_type == "custom_voice":
                raise RuntimeError(
                    "Apple Silicon 上的 Qwen3-TTS CustomVoice 权重仅包含内置预设音色，不支持参考音频克隆。"
                    "请改用 MOSS-TTS-Nano (100M) 进行本地克隆，或切换为 Qwen3-TTS Base 权重 / CPU (ONNX) 运行。"
                )
            if tts_model_type == "base":
                kw = {
                    "text": str(text or ""),
                    "speed": float(speed),
                    "ref_audio": self._ref_path,
                }
                if self._lang:
                    kw["lang_code"] = self._lang
                if self._ref_text:
                    kw["ref_text"] = self._ref_text
                return kw
        # CustomVoice models raise if `voice` is omitted or unknown; always
        # resolve to a supported speaker (or a reference-clip path).
        voice = self._resolve_named_speaker(self._voice)
        self._voice = voice
        kw = {"text": str(text or ""), "speed": float(speed), "voice": voice}
        if self._lang:
            # mlx-audio accepts lang_code='auto' or language names; pass raw
            # BCP-47-ish codes through — auto handles most cases when empty.
            kw["lang_code"] = self._lang
        if self._ref_text:
            kw["ref_text"] = self._ref_text
        return kw

    def _invoke_generate(self, text, speed):
        """Call model.generate with only kwargs it actually accepts.

        Qwen3 CustomVoice takes voice=/speed=/lang_code=; MOSS-TTS-Nano
        takes prompt_audio_codes=/ref_audio= and would raise if we only
        sent voice=. Extra keys are dropped when the callable has no
        ``**kwargs``.
        """
        kw = self._gen_kwargs(text, speed)
        gen = self._model.generate
        try:
            params = inspect.signature(gen).parameters
        except (TypeError, ValueError):
            return gen(**kw)
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return gen(**kw)
        return gen(**{k: v for k, v in kw.items() if k in params})

    def _needs_postprocess_speed(self) -> bool:
        """True when the loaded MLX model ignores the ``speed`` kwarg (all MOSS-TTS
        variants and any model whose generate() does not declare an explicit
        ``speed`` parameter)."""
        if self._clone_mode:
            return True
        gen = getattr(self._model, "generate", None)
        if not callable(gen):
            return False
        try:
            params = inspect.signature(gen).parameters
        except (TypeError, ValueError):
            return False
        return "speed" not in params

    def _apply_speed_postprocess(self, samples: np.ndarray, speed: float) -> np.ndarray:
        if not samples.size or not self._needs_postprocess_speed():
            return samples
        spd = max(0.5, min(2.0, float(speed or 1.0)))
        trimmed = _trim_excess_silence(samples, self.sample_rate, speed=spd)
        if abs(spd - 1.0) >= 1e-3:
            return _time_stretch_wsola(trimmed, spd, self.sample_rate)
        return trimmed

    # ---- synthesis ---------------------------------------------------------
    def generate(self, text, speed=1.0):
        t0 = time.time()
        parts = [_extract_samples(c) for c in self._invoke_generate(text, speed)]
        parts = [p for p in parts if p.size]
        # _extract_samples already returns float32 and np.concatenate preserves
        # it, so `full` is float32 — no redundant astype copy of the whole clip.
        full = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        full = self._apply_speed_postprocess(full, speed)
        return full, int((time.time() - t0) * 1000)

    def generate_stream(self, text, speed=1.0):
        for chunk in self._invoke_generate(text, speed):
            samples = _extract_samples(chunk)
            if samples.size:
                yield self._apply_speed_postprocess(samples, speed)

    # ---- lifecycle ---------------------------------------------------------
    def _clear_ref_file(self) -> None:
        if self._ref_path:
            try:
                os.remove(self._ref_path)
            except OSError:
                pass
            self._ref_path = None

    def unload(self) -> None:
        self._model = None
        self._clear_ref_file()
        self._voice = None
        self._ref_text = ""
        self._speakers = []
        self._clone_mode = False
        self._prompt_audio_codes = None

    @property
    def is_loaded(self) -> bool:
        return self._model is not None
