"""End-to-end offline video/audio dubbing pipeline for MAO Chat.

Pipeline:
  1. Probe input media & obtain timestamped cues (transcribe offline or load SRT)
  2. Translate cues with sliding context window + terminology glossary (optional)
  3. Synthesize each cue on one warm local TTS session (Kokoro / Qwen3 / MOSS)
     with automatic time-fit (speed adaptation + ffmpeg atempo fallback)
  4. Sample-accurate timeline placement + smooth background auto-ducking mix
  5. Mux dubbed audio back onto the video (fast stream-copy or burned subtitles)
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from .agent_client import (
    TTS_SAMPLE_RATE,
    SidecarSession,
    decode_audio_to_float32,
    write_wav_int16,
)
from .speech_doc import format_bilingual_srt, normalize_segments, parse_srt

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts"}


def probe_media(media_path: Path) -> dict[str, Any]:
    """Return {'durationMs': float, 'hasVideo': bool, 'hasAudio': bool}."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        proc = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type",
                "-of", "json",
                str(media_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode == 0:
            try:
                info = json.loads(proc.stdout.decode("utf-8", errors="replace"))
                streams = info.get("streams") or []
                has_video = any(s.get("codec_type") == "video" for s in streams)
                has_audio = any(s.get("codec_type") == "audio" for s in streams)
                dur_s = float((info.get("format") or {}).get("duration") or 0.0)
                return {
                    "durationMs": max(0.0, dur_s * 1000.0),
                    "hasVideo": has_video,
                    "hasAudio": has_audio,
                }
            except Exception:
                pass
    # Fallback for plain audio when ffprobe is unavailable
    samples, sr = decode_audio_to_float32(media_path)
    return {
        "durationMs": (samples.size / float(sr)) * 1000.0 if sr else 0.0,
        "hasVideo": media_path.suffix.lower() in VIDEO_EXTENSIONS,
        "hasAudio": True,
    }


def _apply_edge_fades(samples: np.ndarray, sr: int, fade_ms: float = 8.0) -> np.ndarray:
    if samples.size == 0:
        return samples
    out = samples.astype(np.float32, copy=True)
    fade_n = min(int(sr * fade_ms / 1000.0), out.size // 4)
    if fade_n > 1:
        ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32)))
        out[:fade_n] *= ramp
        out[-fade_n:] *= ramp[::-1]
    return out


def _atempo_filter_chain(factor: float) -> str:
    """Build a valid ffmpeg atempo chain (each filter must be in [0.5, 2.0])."""
    f = max(0.5, min(4.0, float(factor)))
    stages: list[str] = []
    while f > 2.0:
        stages.append("atempo=2.0")
        f /= 2.0
    while f < 0.5:
        stages.append("atempo=0.5")
        f /= 0.5
    stages.append(f"atempo={f:.4f}")
    return ",".join(stages)


def time_stretch_audio(samples: np.ndarray, sr: int, target_samples: int) -> np.ndarray:
    """Pitch-preserving time-stretch via ffmpeg atempo (falls back to linear resample)."""
    if samples.size == 0 or target_samples <= 0 or samples.size <= target_samples:
        return samples
    factor = samples.size / float(target_samples)
    if factor <= 1.02:
        return samples
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        with tempfile.TemporaryDirectory(prefix="maochat-atempo-") as tmpdir:
            in_wav = Path(tmpdir) / "in.wav"
            out_wav = Path(tmpdir) / "out.wav"
            pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
            write_wav_int16(in_wav, pcm, sample_rate=sr)
            proc = subprocess.run(
                [
                    ffmpeg, "-y", "-v", "error",
                    "-i", str(in_wav),
                    "-filter:a", _atempo_filter_chain(factor),
                    "-ar", str(sr), "-ac", "1",
                    str(out_wav),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if proc.returncode == 0 and out_wav.is_file():
                stretched, _ = decode_audio_to_float32(out_wav, target_sr=sr)
                if stretched.size > 0:
                    return stretched[:target_samples]
    # Pure-numpy fallback if ffmpeg is absent
    pos = np.linspace(0.0, samples.size - 1, target_samples, dtype=np.float64)
    i0 = np.floor(pos).astype(np.int64)
    frac = (pos - i0).astype(np.float32)
    a = samples[np.clip(i0, 0, samples.size - 1)]
    b = samples[np.clip(i0 + 1, 0, samples.size - 1)]
    return (a + (b - a) * frac).astype(np.float32)


def compute_cue_slot_ms(cues: list[dict[str, Any]], idx: int, total_duration_ms: float) -> float:
    """Compute maximum safe playback slot for cue `idx` without colliding with cue `idx+1`."""
    cur = cues[idx]
    start_ms = float(cur["startMs"])
    end_ms = float(cur["endMs"])
    base_dur = max(350.0, end_ms - start_ms)
    # Allow borrowing up to 350ms of following silence, while keeping a 40ms guard before next cue
    if idx + 1 < len(cues):
        next_start = float(cues[idx + 1]["startMs"])
        hard_limit = max(350.0, next_start - start_ms - 40.0)
        return min(hard_limit, max(base_dur * 1.25, base_dur + 350.0))
    if total_duration_ms > start_ms:
        return max(base_dur, min(total_duration_ms - start_ms + 500.0, base_dur * 1.35 + 500.0))
    return base_dur * 1.35 + 500.0


def mix_dubbed_timeline(
    placed_cues: list[tuple[int, np.ndarray]],
    total_samples: int,
    sr: int,
    *,
    bg_audio: np.ndarray | None = None,
    bg_volume: float = 0.15,
) -> np.ndarray:
    """Assemble dubbed cues onto a sample-accurate canvas with optional auto-ducked background."""
    needed = total_samples
    for start_idx, wav in placed_cues:
        needed = max(needed, start_idx + wav.size)
    needed = max(1, needed)

    dub = np.zeros(needed, dtype=np.float32)
    speech_mask = np.zeros(needed, dtype=np.float32)

    for start_idx, wav in placed_cues:
        if wav.size == 0:
            continue
        clipped = _apply_edge_fades(wav, sr)
        end_idx = min(needed, start_idx + clipped.size)
        n = end_idx - start_idx
        if n > 0:
            dub[start_idx:end_idx] += clipped[:n]
            speech_mask[start_idx:end_idx] = 1.0

    if bg_audio is not None and bg_audio.size > 0 and bg_volume > 0.0:
        bg = np.zeros(needed, dtype=np.float32)
        copy_n = min(needed, bg_audio.size)
        bg[:copy_n] = bg_audio[:copy_n]

        # Smooth 60 ms moving-average envelope for natural broadcast auto-ducking
        win_n = max(1, int(sr * 0.06))
        kernel = np.ones(win_n, dtype=np.float32) / float(win_n)
        smooth_mask = np.convolve(speech_mask, kernel, mode="same")
        smooth_mask = np.clip(smooth_mask, 0.0, 1.0)

        ducked_gain = float(bg_volume)
        idle_gain = min(0.65, ducked_gain * 2.5)
        gain_env = idle_gain * (1.0 - smooth_mask) + ducked_gain * smooth_mask
        mixed = dub + bg * gain_env
    else:
        mixed = dub

    # Soft peak limiter to prevent clipping while preserving full loudness
    peak = float(np.max(np.abs(mixed))) if mixed.size else 0.0
    if peak > 0.96:
        mixed = mixed * (0.96 / peak)
    return mixed.astype(np.float32)


def _escape_ffmpeg_subtitle_path(path: Path) -> str:
    s = str(path.resolve())
    return s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


async def dub_media(
    session: SidecarSession,
    input_path: str | Path,
    output_path: str | Path,
    *,
    source_lang: str = "",
    target_lang: str = "zh",
    srt_path: str | Path | None = None,
    skip_translate: bool = False,
    asr_model: str | None = None,
    translate_model: str | None = None,
    tts_model: str | None = None,
    voice: str | None = None,
    ref_audio: str | Path | None = None,
    ref_text: str = "",
    glossary: str | Path | dict[str, str] | None = None,
    system_prompt: str = "",
    speed: float = 1.0,
    max_speed: float = 1.35,
    bg_volume: float = 0.15,
    subtitles: str = "sidecar",
    subtitle_layout: str = "translation-first",
    device: str = "auto",
) -> dict[str, Any]:
    src_file = Path(input_path).expanduser().resolve()
    if not src_file.is_file():
        raise FileNotFoundError(f"Input media not found: {src_file}")
    dst_file = Path(output_path).expanduser().resolve()
    dst_file.parent.mkdir(parents=True, exist_ok=True)

    probe = probe_media(src_file)
    total_dur_ms = float(probe["durationMs"])
    has_video = bool(probe["hasVideo"])

    # 1. Obtain timestamped source cues
    used_asr_model: str | None = None
    if srt_path:
        srt_file = Path(srt_path).expanduser().resolve()
        cues = normalize_segments(parse_srt(srt_file.read_text(encoding="utf-8-sig")))
    else:
        tr_res = await session.transcribe(
            src_file,
            model=asr_model,
            language=source_lang,
            output_format="json",
            device=device,
        )
        cues = tr_res.get("segments") or []
        used_asr_model = tr_res.get("model")

    if not cues:
        raise RuntimeError(f"No speech segments detected in {src_file.name}")

    # 2. Translate cues (unless skipped or same language)
    used_translate_model: str | None = None
    eff_source_lang = source_lang or str(cues[0].get("language") or "") or "en"
    if skip_translate or (eff_source_lang.lower() == target_lang.lower()):
        translated_cues = [{**c, "translation": c["text"]} for c in cues]
    else:
        translated_cues, tr_meta = await session.translate_segments(
            cues,
            source_lang=eff_source_lang,
            target_lang=target_lang,
            model=translate_model,
            device=device,
            system_prompt=system_prompt,
            glossary=glossary,
        )
        used_translate_model = tr_meta.get("model")

    # 3. Synthesize each cue on ONE warm TTS session with automatic time-fit
    chosen_tts = tts_model or await session._pick_default_model(
        "tts", ("kokoro-82m", "qwen3-tts-0.6b", "moss-tts-nano", "moss-tts-8b")
    )
    chosen_voice = voice
    if not chosen_voice and not ref_audio:
        avail = await session.list_voices(chosen_tts, language=target_lang)
        default_v = next((v for v in avail if v.get("default")), None) or (avail[0] if avail else None)
        if default_v:
            chosen_voice = default_v["name"]

    placed_cues: list[tuple[int, np.ndarray]] = []
    time_fitted_count = 0
    sr = TTS_SAMPLE_RATE

    async def _synth_once(ws, text: str, spd: float) -> tuple[np.ndarray, int]:
        gen_id = f"dub-{uuid.uuid4().hex[:10]}"
        await ws.send(json.dumps({
            "type": "tts_generate",
            "id": gen_id,
            "text": text,
            "speed": float(spd),
        }))
        parts: list[bytes] = []
        pending_bin: bytes | None = None
        out_sr = sr
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=600.0)
            if isinstance(raw, (bytes, bytearray)):
                pending_bin = bytes(raw)
                continue
            obj = json.loads(raw)
            if obj.get("id") != gen_id:
                pending_bin = None
                continue
            mtype = obj.get("type")
            if mtype == "error":
                raise RuntimeError(obj.get("message") or "TTS synthesis failed during dubbing")
            if mtype == "tts_chunk":
                if pending_bin:
                    parts.append(pending_bin)
                pending_bin = None
            elif mtype == "tts_done":
                break
            elif mtype == "tts_generate_result":
                if pending_bin:
                    parts.append(pending_bin)
                out_sr = int(obj.get("sampleRate") or out_sr)
                break
        pcm = b"".join(parts)
        if not pcm:
            return np.zeros(0, dtype=np.float32), out_sr
        wav = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        return wav, out_sr

    async with await session._open_ws() as ws:
        ready, _ = await session._rpc(
            ws,
            {
                "type": "tts_init",
                "model": chosen_tts,
                "device": device,
                "language": target_lang,
            },
            timeout=300.0,
        )
        sr = int(ready.get("sampleRate") or TTS_SAMPLE_RATE)

        if ref_audio:
            ref_samples, ref_sr = decode_audio_to_float32(ref_audio, target_sr=sr)
            await session._rpc(
                ws,
                {"type": "set_voice", "sampleRate": ref_sr, "refText": ref_text or ""},
                binary_before=ref_samples.astype(np.float32).tobytes(),
                timeout=120.0,
            )
        elif chosen_voice:
            await session._rpc(ws, {"type": "set_voice", "voice": chosen_voice}, timeout=60.0)

        for idx, cue in enumerate(translated_cues):
            spoken = str(cue.get("translation") or cue.get("text") or "").strip()
            if not spoken:
                continue
            slot_ms = compute_cue_slot_ms(translated_cues, idx, total_dur_ms)
            wav, sr = await _synth_once(ws, spoken, speed)
            if wav.size == 0:
                continue
            actual_ms = (wav.size / float(sr)) * 1000.0

            # Auto time-fit if synthesized audio overflows the cue slot
            if actual_ms > slot_ms * 1.04 and slot_ms >= 350.0:
                time_fitted_count += 1
                needed_speed = speed * (actual_ms / slot_ms)
                if needed_speed <= max_speed:
                    wav2, sr = await _synth_once(ws, spoken, needed_speed)
                    if wav2.size > 0:
                        wav = wav2
                        actual_ms = (wav.size / float(sr)) * 1000.0
                # Hard guard: if still overflowing slot, apply pitch-preserving atempo
                if actual_ms > slot_ms * 1.02:
                    target_n = max(1, int(round((slot_ms / 1000.0) * sr)))
                    wav = time_stretch_audio(wav, sr, target_n)

            start_idx = max(0, int(round((float(cue["startMs"]) / 1000.0) * sr)))
            placed_cues.append((start_idx, wav))

    # 4. Mix dubbed cues + auto-ducked original background audio
    bg_audio: np.ndarray | None = None
    if bg_volume > 0.0 and probe.get("hasAudio", True):
        try:
            bg_audio, _ = decode_audio_to_float32(src_file, target_sr=sr)
        except Exception:
            bg_audio = None

    total_samples = int(round((total_dur_ms / 1000.0) * sr)) if total_dur_ms > 0 else 0
    mixed = mix_dubbed_timeline(
        placed_cues,
        total_samples=total_samples,
        sr=sr,
        bg_audio=bg_audio,
        bg_volume=bg_volume,
    )
    mixed_pcm = (np.clip(mixed, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()

    # 5. Write optional SRT subtitle file & mux output
    srt_content = format_bilingual_srt(translated_cues, layout=subtitle_layout)
    subtitle_file: Path | None = None
    if subtitles in ("sidecar", "burn"):
        subtitle_file = dst_file.with_suffix(".srt")
        subtitle_file.write_text(srt_content, encoding="utf-8")

    want_video_out = has_video and dst_file.suffix.lower() in VIDEO_EXTENSIONS
    if not want_video_out:
        if dst_file.suffix.lower() == ".wav":
            write_wav_int16(dst_file, mixed_pcm, sample_rate=sr)
        else:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ffmpeg is required to export non-WAV audio formats (`brew install ffmpeg`)")
            with tempfile.TemporaryDirectory(prefix="maochat-dub-") as tmpdir:
                tmp_wav = Path(tmpdir) / "dubbed.wav"
                write_wav_int16(tmp_wav, mixed_pcm, sample_rate=sr)
                proc = subprocess.run(
                    [ffmpeg, "-y", "-v", "error", "-i", str(tmp_wav), str(dst_file)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"ffmpeg audio export failed: {proc.stderr.decode('utf-8', errors='replace')}")
    else:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg is required to mux dubbed video (`brew install ffmpeg`)")
        with tempfile.TemporaryDirectory(prefix="maochat-dub-") as tmpdir:
            tmp_wav = Path(tmpdir) / "dubbed.wav"
            write_wav_int16(tmp_wav, mixed_pcm, sample_rate=sr)
            if subtitles == "burn" and subtitle_file is not None:
                esc_srt = _escape_ffmpeg_subtitle_path(subtitle_file)
                cmd = [
                    ffmpeg, "-y", "-v", "error",
                    "-i", str(src_file),
                    "-i", str(tmp_wav),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-vf", f"subtitles='{esc_srt}'",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    "-shortest",
                    str(dst_file),
                ]
            else:
                cmd = [
                    ffmpeg, "-y", "-v", "error",
                    "-i", str(src_file),
                    "-i", str(tmp_wav),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    "-shortest",
                    str(dst_file),
                ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg video mux failed: {proc.stderr.decode('utf-8', errors='replace')}")

    return {
        "outputPath": str(dst_file),
        "subtitlePath": str(subtitle_file) if subtitle_file else None,
        "durationSec": round(mixed.size / float(sr), 3) if sr else 0.0,
        "sampleRate": sr,
        "cueCount": len(translated_cues),
        "timeFittedCues": time_fitted_count,
        "asrModel": used_asr_model,
        "translateModel": used_translate_model,
        "ttsModel": chosen_tts,
        "voice": chosen_voice or (str(ref_audio) if ref_audio else None),
        "sourceLang": eff_source_lang,
        "targetLang": target_lang,
        "subtitles": subtitles,
        "bgVolume": bg_volume,
    }
