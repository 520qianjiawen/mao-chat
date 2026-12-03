"""Shared local runtime client for the MAO Chat CLI and MCP server.

Connects to an already-running MAO Chat desktop sidecar (via runtime.json)
when available so models stay warm in memory, or spawns a temporary local
sidecar using the exact same native-host-config.json (modelCacheDir +
hfEndpoint) when the desktop app is closed.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .speech_doc import (
    build_translation_prompt,
    format_bilingual_srt,
    format_srt,
    load_glossary,
    normalize_segments,
    parse_srt,
    split_segments_for_subtitles,
)

DEFAULT_HF_ENDPOINT = "https://huggingface.co"
ASR_SAMPLE_RATE = 16000
TTS_SAMPLE_RATE = 24000


def default_userdata_dir() -> Path:
    env_dir = (os.environ.get("SOKUJI_USERDATA") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MAO Chat"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "MAO Chat"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "MAO Chat"


def load_native_config(userdata_dir: Path | None = None) -> dict[str, Any]:
    root = userdata_dir or default_userdata_dir()
    cfg_path = root / "native-host-config.json"
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {}


def read_runtime_discovery(userdata_dir: Path | None = None) -> dict[str, Any] | None:
    root = userdata_dir or default_userdata_dir()
    disc_path = root / "runtime.json"
    try:
        parsed = json.loads(disc_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict) and isinstance(parsed.get("port"), int) and parsed["port"] > 0:
            return parsed
    except Exception:
        pass
    return None


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def resolve_effective_config(userdata_dir: Path | None = None) -> dict[str, Any]:
    root = userdata_dir or default_userdata_dir()
    cfg = load_native_config(root)

    env_hf_home = (os.environ.get("HF_HOME") or "").strip()
    custom_dir = str(cfg.get("modelCacheDir") or "").strip()
    hf_home = env_hf_home or custom_dir or str(root / "hf-cache")

    env_ep = (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/")
    custom_ep = str(cfg.get("hfEndpoint") or "").strip().rstrip("/")
    hf_endpoint = env_ep or custom_ep or DEFAULT_HF_ENDPOINT

    extras_dir = (os.environ.get("SOKUJI_EXTRAS_DIR") or "").strip() or str(root / "sidecar-extras")
    return {
        "userDataDir": str(root),
        "modelCacheDir": hf_home,
        "hfEndpoint": hf_endpoint,
        "extrasDir": extras_dir,
    }


def build_sidecar_env(userdata_dir: Path | None = None) -> dict[str, str]:
    eff = resolve_effective_config(userdata_dir)
    env = dict(os.environ)
    env["HF_HOME"] = eff["modelCacheDir"]
    env["SOKUJI_EXTRAS_DIR"] = eff["extrasDir"]
    if eff["hfEndpoint"] and eff["hfEndpoint"].lower() != DEFAULT_HF_ENDPOINT:
        env["HF_ENDPOINT"] = eff["hfEndpoint"]
        env.setdefault("HF_HUB_DISABLE_XET", "1")
    elif not os.environ.get("HF_ENDPOINT"):
        env.pop("HF_ENDPOINT", None)
    return env


def format_segments_as_srt(segments: list[dict[str, Any]]) -> str:
    return format_srt(segments)


def write_wav_int16(output_path: str | Path, pcm_bytes: bytes, sample_rate: int = TTS_SAMPLE_RATE) -> Path:
    dst = Path(output_path).expanduser().resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dst), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm_bytes)
    return dst


def _read_wav_pcm(wav_path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sampwidth == 2:
        data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 4:
        data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sampwidth == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise RuntimeError(f"Unsupported WAV sample width: {sampwidth} bytes")
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data.astype(np.float32), int(sr)


def _resample_float32(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or samples.size == 0:
        return samples.astype(np.float32, copy=False)
    ratio = float(dst_sr) / float(src_sr)
    n = max(1, int(round(samples.size * ratio)))
    pos = np.arange(n, dtype=np.float64) / ratio
    i0 = np.floor(pos).astype(np.int64)
    frac = (pos - i0).astype(np.float32)
    a = samples[np.clip(i0, 0, samples.size - 1)]
    b = samples[np.clip(i0 + 1, 0, samples.size - 1)]
    return (a + (b - a) * frac).astype(np.float32)


def decode_audio_to_float32(audio_path: str | Path, target_sr: int | None = None) -> tuple[np.ndarray, int]:
    """Decode an audio or video file to mono Float32 PCM.

    Order:
    1. stdlib `wave` for plain PCM `.wav`
    2. macOS built-in `afconvert` for audio formats (zero external dependencies)
    3. `ffmpeg` on PATH for video containers (.mp4/.mov/.mkv/.webm) and fallback
    """
    src = Path(audio_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Audio file not found: {src}")

    if src.suffix.lower() == ".wav":
        try:
            samples, sr = _read_wav_pcm(src)
            if target_sr and sr != target_sr:
                samples = _resample_float32(samples, sr, target_sr)
                sr = target_sr
            return samples, sr
        except Exception:
            pass

    sr_arg = int(target_sr or ASR_SAMPLE_RATE)
    ffmpeg = shutil.which("ffmpeg")
    afconvert = shutil.which("afconvert") if sys.platform == "darwin" else None

    with tempfile.TemporaryDirectory(prefix="maochat-audio-") as tmpdir:
        out_wav = Path(tmpdir) / "decoded.wav"
        errors: list[str] = []

        # Prefer afconvert for audio files on macOS when ffmpeg isn't needed for video
        video_exts = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".flv", ".m4v", ".ts"}
        tools: list[tuple[str, list[str]]] = []
        if afconvert and src.suffix.lower() not in video_exts:
            tools.append((
                "afconvert",
                [afconvert, "-f", "WAVE", "-d", f"LEI16@{sr_arg}", "-c", "1", str(src), str(out_wav)],
            ))
        if ffmpeg:
            tools.append((
                "ffmpeg",
                [ffmpeg, "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", str(sr_arg),
                 "-f", "wav", "-acodec", "pcm_s16le", str(out_wav)],
            ))
        if afconvert and src.suffix.lower() in video_exts:
            tools.append((
                "afconvert",
                [afconvert, "-f", "WAVE", "-d", f"LEI16@{sr_arg}", "-c", "1", str(src), str(out_wav)],
            ))

        for name, cmd in tools:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
                return _read_wav_pcm(out_wav)
            errors.append(f"{name}: {proc.stderr.decode('utf-8', errors='replace').strip()[:200]}")

        hint = "Install ffmpeg (`brew install ffmpeg`) to decode video/compressed formats." if not ffmpeg else ""
        raise RuntimeError(f"Failed to decode {src.name}. {'; '.join(errors)} {hint}".strip())


def decode_audio_to_int16_16k(audio_path: str | Path) -> bytes:
    samples, _sr = decode_audio_to_float32(audio_path, target_sr=ASR_SAMPLE_RATE)
    clipped = np.clip(samples, -1.0, 1.0)
    return (clipped * 32767.0).astype(np.int16).tobytes()


class SidecarSession:
    """Async session managing discovery/spawn of the local MAO Chat sidecar."""

    def __init__(self, userdata_dir: Path | None = None, spawn_timeout_s: float = 30.0):
        self.userdata_dir = userdata_dir or default_userdata_dir()
        self.spawn_timeout_s = spawn_timeout_s
        self.port: int | None = None
        self.reused: bool = False
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None

    async def __aenter__(self) -> "SidecarSession":
        await self.ensure_started()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def _try_ping(self, port: int, timeout: float = 1.5) -> bool:
        import websockets
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}", open_timeout=timeout) as ws:
                req_id = f"ping-{uuid.uuid4().hex[:8]}"
                await ws.send(json.dumps({"type": "ping", "id": req_id}))
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                msg = json.loads(raw)
                return msg.get("type") == "pong" and msg.get("id") == req_id
        except Exception:
            return False

    async def ensure_started(self) -> int:
        if self.port is not None and await self._try_ping(self.port, timeout=1.0):
            return self.port

        # 1. Try reusing the live MAO Chat desktop app's sidecar via runtime.json
        disc = read_runtime_discovery(self.userdata_dir)
        if disc is not None:
            pid = disc.get("pid")
            port = disc.get("port")
            if (pid is None or _pid_alive(pid)) and await self._try_ping(port):
                self.port = port
                self.reused = True
                return port

        # 2. Spawn a temporary headless sidecar with the exact same config
        env = build_sidecar_env(self.userdata_dir)
        Path(env["HF_HOME"]).mkdir(parents=True, exist_ok=True)
        sidecar_module = "sokuji_sidecar.live_caption_main" if sys.platform == "darwin" else "sokuji_sidecar"
        self._proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            sidecar_module,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        assert self._proc.stdout is not None
        assert self._proc.stderr is not None

        stderr_lines: list[str] = []

        async def _drain_stderr():
            assert self._proc and self._proc.stderr
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if len(stderr_lines) < 40:
                    stderr_lines.append(text)

        self._stderr_task = asyncio.create_task(_drain_stderr())

        try:
            deadline = asyncio.get_running_loop().time() + self.spawn_timeout_s
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for MAO Chat sidecar handshake")
                line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=remaining)
                if not line:
                    rc = await self._proc.wait()
                    tail = "\n".join(stderr_lines[-10:])
                    raise RuntimeError(f"MAO Chat sidecar exited before handshake (code {rc}): {tail}")
                try:
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                    if isinstance(obj.get("port"), int):
                        self.port = obj["port"]
                        self.reused = False
                        return self.port
                except Exception:
                    continue
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    self._proc.kill()
                    await self._proc.wait()
            except Exception:
                pass
            self._proc = None
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None
        if not self.reused:
            self.port = None

    async def _rpc(self, ws, payload: dict[str, Any], *, binary_before: bytes | None = None,
                   timeout: float = 120.0) -> tuple[dict[str, Any], bytes | None]:
        req_id = payload.get("id") or f"req-{uuid.uuid4().hex[:10]}"
        msg = {**payload, "id": req_id}
        if binary_before is not None:
            await ws.send(binary_before)
        await ws.send(json.dumps(msg))

        pending_bin: bytes | None = None
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            if isinstance(raw, (bytes, bytearray)):
                pending_bin = bytes(raw)
                continue
            obj = json.loads(raw)
            if obj.get("id") == req_id:
                if obj.get("type") == "error":
                    raise RuntimeError(obj.get("message") or "Sidecar error")
                return obj, pending_bin
            pending_bin = None

    async def _open_ws(self):
        import websockets
        port = await self.ensure_started()
        return websockets.connect(f"ws://127.0.0.1:{port}", max_size=64 * 1024 * 1024)

    async def hardware_info(self) -> dict[str, Any]:
        async with await self._open_ws() as ws:
            res, _ = await self._rpc(ws, {"type": "hardware_info"})
            return res

    async def list_models(self, kind: str | None = None, downloaded_only: bool = False) -> list[dict[str, Any]]:
        kinds = [kind] if kind else ["asr", "translate", "tts"]
        async with await self._open_ws() as ws:
            models: list[dict[str, Any]] = []
            for k in kinds:
                res, _ = await self._rpc(ws, {"type": "models_catalog", "kind": k})
                for item in res.get("models") or []:
                    models.append(item)
            ids = [m["id"] for m in models]
            statuses: dict[str, str] = {}
            if ids:
                st, _ = await self._rpc(ws, {"type": "model_status", "models": ids})
                statuses = st.get("statuses") or {}
            out = []
            for m in models:
                entry = {
                    "id": m["id"],
                    "name": m.get("name") or m["id"],
                    "kind": m.get("kind"),
                    "languages": m.get("languages") or [],
                    "recommended": bool(m.get("recommended")),
                    "sizeBytes": m.get("sizeBytes"),
                    "clones": bool(m.get("clones")),
                    "status": statuses.get(m["id"], "absent"),
                }
                if not downloaded_only or entry["status"] == "ready":
                    out.append(entry)
            return out

    async def status(self) -> dict[str, Any]:
        hw = await self.hardware_info()
        downloaded = await self.list_models(downloaded_only=True)
        return {
            "connected": True,
            "reusedDesktopSidecar": self.reused,
            "port": self.port,
            "config": resolve_effective_config(self.userdata_dir),
            "hardware": {
                "os": hw.get("os"),
                "arch": hw.get("arch"),
                "cpuCores": hw.get("cpuCores"),
                "gpus": hw.get("gpus") or [],
                "accelAvailable": hw.get("accelAvailable") or [],
            },
            "downloadedModels": [
                {"id": m["id"], "kind": m["kind"], "name": m["name"]}
                for m in downloaded
            ],
        }

    async def list_voices(self, model: str = "kokoro-82m", language: str = "") -> list[dict[str, Any]]:
        async with await self._open_ws() as ws:
            res, _ = await self._rpc(ws, {"type": "list_tts_voices", "model": model})
            voices = res.get("voices") or []
            if language:
                lang_l = language.lower()
                voices = [v for v in voices if not v.get("language") or str(v.get("language")).lower() == lang_l]
            return voices

    async def download_model(
        self,
        model_id: str,
        on_progress: Callable[[int, int], None] | None = None,
        timeout: float = 3600.0,
    ) -> dict[str, Any]:
        async with await self._open_ws() as ws:
            await ws.send(json.dumps({"type": "model_download", "model": model_id}))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                if isinstance(raw, (bytes, bytearray)):
                    continue
                obj = json.loads(raw)
                mtype = obj.get("type")
                if mtype == "model_progress" and obj.get("model") == model_id:
                    if on_progress:
                        on_progress(int(obj.get("downloaded") or 0), int(obj.get("total") or 0))
                elif mtype == "model_download_done" and obj.get("model") == model_id:
                    return {"model": model_id, "status": obj.get("status")}
                elif mtype == "error":
                    raise RuntimeError(obj.get("message") or f"Failed to download {model_id}")

    async def _pick_default_model(self, kind: str, preferred: tuple[str, ...]) -> str:
        ready = await self.list_models(kind=kind, downloaded_only=True)
        if not ready:
            raise RuntimeError(
                f"No downloaded local {kind} model found. "
                f"Download one in MAO Chat Settings or run `mao-chat models --kind {kind}`."
            )
        by_id = {m["id"]: m for m in ready}
        for candidate in preferred:
            if candidate in by_id:
                return candidate
        for m in ready:
            if m.get("recommended"):
                return m["id"]
        return ready[0]["id"]

    async def tts(
        self,
        text: str,
        output_path: str | Path,
        *,
        model: str | None = None,
        voice: str | None = None,
        language: str = "",
        speed: float = 1.0,
        ref_audio: str | Path | None = None,
        ref_text: str = "",
        device: str = "auto",
    ) -> dict[str, Any]:
        if not text or not text.strip():
            raise ValueError("TTS text cannot be empty")
        chosen_model = model or await self._pick_default_model(
            "tts", ("kokoro-82m", "qwen3-tts-0.6b", "moss-tts-nano", "moss-tts-8b")
        )

        # Resolve voice default for named-voice models if user gave neither voice nor ref_audio
        chosen_voice = voice
        if not chosen_voice and not ref_audio:
            avail = await self.list_voices(chosen_model, language=language)
            default_v = next((v for v in avail if v.get("default")), None) or (avail[0] if avail else None)
            if default_v:
                chosen_voice = default_v["name"]

        async with await self._open_ws() as ws:
            ready, _ = await self._rpc(
                ws,
                {
                    "type": "tts_init",
                    "model": chosen_model,
                    "device": device,
                    "language": language,
                },
                timeout=300.0,
            )
            sr = int(ready.get("sampleRate") or TTS_SAMPLE_RATE)
            streaming = bool(ready.get("streaming"))

            if ref_audio:
                ref_samples, ref_sr = decode_audio_to_float32(ref_audio, target_sr=sr)
                await self._rpc(
                    ws,
                    {
                        "type": "set_voice",
                        "sampleRate": ref_sr,
                        "refText": ref_text or "",
                    },
                    binary_before=ref_samples.astype(np.float32).tobytes(),
                    timeout=120.0,
                )
            elif chosen_voice:
                await self._rpc(ws, {"type": "set_voice", "voice": chosen_voice}, timeout=60.0)

            gen_id = f"tts-{uuid.uuid4().hex[:10]}"
            await ws.send(json.dumps({
                "type": "tts_generate",
                "id": gen_id,
                "text": text,
                "speed": float(speed),
            }))

            pcm_parts: list[bytes] = []
            gen_ms = 0
            pending_bin: bytes | None = None
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=600.0)
                if isinstance(raw, (bytes, bytearray)):
                    pending_bin = bytes(raw)
                    continue
                obj = json.loads(raw)
                mtype = obj.get("type")
                if obj.get("id") != gen_id:
                    pending_bin = None
                    continue
                if mtype == "error":
                    raise RuntimeError(obj.get("message") or "TTS generation failed")
                if mtype == "tts_chunk":
                    if pending_bin:
                        pcm_parts.append(pending_bin)
                    pending_bin = None
                elif mtype == "tts_done":
                    gen_ms = int(obj.get("generationTimeMs") or 0)
                    break
                elif mtype == "tts_generate_result":
                    if pending_bin:
                        pcm_parts.append(pending_bin)
                    sr = int(obj.get("sampleRate") or sr)
                    gen_ms = int(obj.get("generationTimeMs") or 0)
                    break

            pcm_all = b"".join(pcm_parts)
            saved_path = write_wav_int16(output_path, pcm_all, sample_rate=sr)
            total_samples = len(pcm_all) // 2
            return {
                "outputPath": str(saved_path),
                "model": chosen_model,
                "voice": chosen_voice or (str(ref_audio) if ref_audio else None),
                "language": language or None,
                "sampleRate": sr,
                "samples": total_samples,
                "durationSec": round(total_samples / float(sr), 3) if sr else 0.0,
                "generationTimeMs": gen_ms,
                "streaming": streaming,
                "backend": ready.get("backend"),
                "device": ready.get("device"),
            }

    async def translate(
        self,
        text: str,
        *,
        source_lang: str = "en",
        target_lang: str = "zh",
        model: str | None = None,
        device: str = "auto",
        system_prompt: str = "",
        glossary: str | Path | dict[str, str] | None = None,
        context_history: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        if not text or not text.strip():
            return {
                "model": model,
                "sourceLang": source_lang,
                "targetLang": target_lang,
                "sourceText": text,
                "translatedText": "",
                "inferenceTimeMs": 0,
            }
        chosen_model = model or await self._pick_default_model(
            "translate",
            ("hy-mt15-1.8b", "translategemma-4b", "qwen2.5-1.5b", "qwen2.5-0.5b"),
        )
        glossary_map = load_glossary(glossary)
        effective_prompt = build_translation_prompt(
            glossary=glossary_map,
            context_history=context_history,
            custom_prompt=system_prompt,
        )
        async with await self._open_ws() as ws:
            ready, _ = await self._rpc(
                ws,
                {
                    "type": "translate_init",
                    "model": chosen_model,
                    "sourceLang": source_lang,
                    "targetLang": target_lang,
                    "device": device,
                },
                timeout=300.0,
            )
            res, _ = await self._rpc(
                ws,
                {
                    "type": "translate",
                    "text": text,
                    "systemPrompt": effective_prompt,
                },
                timeout=300.0,
            )
            return {
                "model": chosen_model,
                "sourceLang": source_lang,
                "targetLang": target_lang,
                "sourceText": res.get("sourceText", text),
                "translatedText": res.get("translatedText", ""),
                "inferenceTimeMs": int(res.get("inferenceTimeMs") or 0),
                "glossaryTerms": len(glossary_map),
                "backend": ready.get("backend"),
                "device": ready.get("device"),
            }

    async def translate_segments(
        self,
        segments: list[dict[str, Any]],
        *,
        source_lang: str = "en",
        target_lang: str = "zh",
        model: str | None = None,
        device: str = "auto",
        system_prompt: str = "",
        glossary: str | Path | dict[str, str] | None = None,
        context_window: int = 3,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Translate subtitle segments sequentially on one warm sidecar session,
        carrying a sliding context window and terminology glossary."""
        chosen_model = model or await self._pick_default_model(
            "translate",
            ("hy-mt15-1.8b", "translategemma-4b", "qwen2.5-1.5b", "qwen2.5-0.5b"),
        )
        glossary_map = load_glossary(glossary)
        out: list[dict[str, Any]] = []
        history: list[tuple[str, str]] = []
        total_ms = 0

        async with await self._open_ws() as ws:
            ready, _ = await self._rpc(
                ws,
                {
                    "type": "translate_init",
                    "model": chosen_model,
                    "sourceLang": source_lang,
                    "targetLang": target_lang,
                    "device": device,
                },
                timeout=300.0,
            )
            for seg in segments:
                src = str(seg.get("text") or "").strip()
                if not src:
                    out.append({**seg, "translation": ""})
                    continue

                ctx = history[-context_window:] if context_window > 0 else []
                prompt = build_translation_prompt(
                    glossary=glossary_map,
                    context_history=ctx,
                    custom_prompt=system_prompt,
                )
                res, _ = await self._rpc(
                    ws,
                    {"type": "translate", "text": src, "systemPrompt": prompt},
                    timeout=180.0,
                )
                tr = str(res.get("translatedText") or "").strip()
                total_ms += int(res.get("inferenceTimeMs") or 0)

                # Sanity fallback: if a small local model echoed context or returned empty,
                # retry once with glossary-only prompt (no sliding context).
                too_long = bool(ctx) and len(tr) > max(80, len(src) * 4)
                if (not tr or too_long) and ctx:
                    retry_prompt = build_translation_prompt(
                        glossary=glossary_map,
                        context_history=None,
                        custom_prompt=system_prompt,
                    )
                    res2, _ = await self._rpc(
                        ws,
                        {"type": "translate", "text": src, "systemPrompt": retry_prompt},
                        timeout=180.0,
                    )
                    tr2 = str(res2.get("translatedText") or "").strip()
                    total_ms += int(res2.get("inferenceTimeMs") or 0)
                    if tr2:
                        tr = tr2

                history.append((src, tr))
                out.append({**seg, "translation": tr})

        meta = {
            "model": chosen_model,
            "sourceLang": source_lang,
            "targetLang": target_lang,
            "glossaryTerms": len(glossary_map),
            "totalInferenceTimeMs": total_ms,
            "backend": ready.get("backend"),
            "device": ready.get("device"),
        }
        return out, meta

    async def translate_srt(
        self,
        srt_path: str | Path,
        *,
        source_lang: str = "en",
        target_lang: str = "zh",
        model: str | None = None,
        device: str = "auto",
        system_prompt: str = "",
        glossary: str | Path | dict[str, str] | None = None,
        layout: str = "translation-first",
        output_path: str | Path | None = None,
        context_window: int = 3,
    ) -> dict[str, Any]:
        src_file = Path(srt_path).expanduser().resolve()
        if not src_file.is_file():
            raise FileNotFoundError(f"SRT file not found: {src_file}")
        cues = parse_srt(src_file.read_text(encoding="utf-8-sig"))
        if not cues:
            raise ValueError(f"No valid SRT cues found in {src_file}")

        translated_cues, meta = await self.translate_segments(
            cues,
            source_lang=source_lang,
            target_lang=target_lang,
            model=model,
            device=device,
            system_prompt=system_prompt,
            glossary=glossary,
            context_window=context_window,
        )
        srt_out = format_bilingual_srt(translated_cues, layout=layout)

        saved_path: str | None = None
        if output_path:
            dst = Path(output_path).expanduser().resolve()
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(srt_out, encoding="utf-8")
            saved_path = str(dst)

        result: dict[str, Any] = {
            **meta,
            "inputPath": str(src_file),
            "layout": layout,
            "cueCount": len(translated_cues),
            "segments": translated_cues,
            "srt": srt_out,
        }
        if saved_path:
            result["outputPath"] = saved_path
        return result

    async def transcribe(
        self,
        audio_path: str | Path,
        *,
        model: str | None = None,
        language: str = "",
        output_format: str = "text",
        output_path: str | Path | None = None,
        device: str = "auto",
        smart_split: bool = True,
        max_cjk_chars: int = 22,
        max_latin_chars: int = 46,
    ) -> dict[str, Any]:
        pcm_bytes = decode_audio_to_int16_16k(audio_path)
        audio_duration_ms = (len(pcm_bytes) / 2.0 / float(ASR_SAMPLE_RATE)) * 1000.0
        chosen_model = model or await self._pick_default_model(
            "asr", ("hayamimi-asr", "sense-voice", "parakeet-tdt-0.6b-v3", "whisper-large-v3-turbo")
        )

        # Feed PCM in 3200-byte (100 ms @ 16kHz Int16) chunks + 1.2 s silence tail so VAD closes cleanly
        chunk_bytes = 3200
        silence_tail = b"\x00" * (ASR_SAMPLE_RATE * 2 * 12 // 10)
        stream_data = pcm_bytes + silence_tail

        segments: list[dict[str, Any]] = []
        by_seg_id: dict[Any, int] = {}
        cursor_ms = 0.0

        async with await self._open_ws() as ws:
            ready, _ = await self._rpc(
                ws,
                {
                    "type": "asr_init",
                    "model": chosen_model,
                    "language": language,
                    "sampleRate": ASR_SAMPLE_RATE,
                    "device": device,
                    # Offline transcription: let Silero VAD segment at real speech
                    # pauses instead of forcing 1.8s live-caption cap splits.
                    "vadMaxSpeechDuration": 15.0,
                    "vadMinSilenceDuration": 0.45,
                },
                timeout=300.0,
            )

            def _record_msg(obj: dict[str, Any]) -> None:
                nonlocal cursor_ms
                mtype = obj.get("type")
                if mtype == "result":
                    txt = str(obj.get("text") or "").strip()
                    if not txt:
                        return
                    dur_ms = float(obj.get("durationMs") or 0.0)
                    start_sample = obj.get("startSample")
                    if isinstance(start_sample, (int, float)) and start_sample >= 0:
                        start_ms = (float(start_sample) / float(ASR_SAMPLE_RATE)) * 1000.0
                    else:
                        start_ms = cursor_ms
                    end_ms = start_ms + max(dur_ms, 500.0)
                    cursor_ms = max(cursor_ms, end_ms)
                    seg = {
                        "segmentId": obj.get("segmentId"),
                        "startMs": round(start_ms, 1),
                        "endMs": round(end_ms, 1),
                        "durationMs": round(dur_ms, 1),
                        "language": obj.get("language") or language or None,
                        "text": txt,
                    }
                    if seg["segmentId"] is not None:
                        by_seg_id[seg["segmentId"]] = len(segments)
                    segments.append(seg)
                elif mtype == "refine":
                    txt = str(obj.get("text") or "").strip()
                    seg_ids = obj.get("segmentIds") or []
                    idxs = [by_seg_id[sid] for sid in seg_ids if sid in by_seg_id]
                    if txt and idxs:
                        first = idxs[0]
                        merged_start = min(segments[i]["startMs"] for i in idxs)
                        merged_end = max(segments[i]["endMs"] for i in idxs)
                        ref_start = obj.get("startSample")
                        ref_dur = float(obj.get("durationMs") or 0.0)
                        if isinstance(ref_start, (int, float)) and ref_start >= 0 and ref_dur > 0:
                            merged_start = (float(ref_start) / float(ASR_SAMPLE_RATE)) * 1000.0
                            merged_end = max(merged_end, merged_start + ref_dur)
                        segments[first]["text"] = txt
                        segments[first]["startMs"] = round(merged_start, 1)
                        segments[first]["endMs"] = round(merged_end, 1)
                        segments[first]["durationMs"] = round(max(1.0, merged_end - merged_start), 1)
                        if obj.get("language"):
                            segments[first]["language"] = obj["language"]
                        for dup_idx in idxs[1:]:
                            segments[dup_idx]["text"] = ""

            # Drain incoming events while feeding chunks
            flush_id = f"flush-{uuid.uuid4().hex[:8]}"
            flush_done = asyncio.Event()
            recv_err: list[Exception] = []

            async def _reader():
                try:
                    while not flush_done.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=120.0)
                        if isinstance(raw, (bytes, bytearray)):
                            continue
                        obj = json.loads(raw)
                        if obj.get("id") == flush_id:
                            if obj.get("type") == "error":
                                recv_err.append(RuntimeError(obj.get("message") or "ASR flush error"))
                            flush_done.set()
                            break
                        if obj.get("type") == "error":
                            recv_err.append(RuntimeError(obj.get("message") or "ASR error"))
                            flush_done.set()
                            break
                        _record_msg(obj)
                except Exception as exc:
                    recv_err.append(exc)
                    flush_done.set()

            reader_task = asyncio.create_task(_reader())
            try:
                for offset in range(0, len(stream_data), chunk_bytes):
                    if flush_done.is_set():
                        break
                    await ws.send(stream_data[offset:offset + chunk_bytes])
                    # Yield periodically so the sidecar & reader stay interleaved smoothly
                    if (offset // chunk_bytes) % 10 == 0:
                        await asyncio.sleep(0)
                await ws.send(json.dumps({"type": "asr_flush", "id": flush_id}))
                await asyncio.wait_for(flush_done.wait(), timeout=300.0)
            finally:
                reader_task.cancel()
                try:
                    await reader_task
                except BaseException:
                    pass

            if recv_err:
                raise recv_err[0]

        if smart_split:
            segments = split_segments_for_subtitles(
                segments,
                max_cjk_chars=max_cjk_chars,
                max_latin_chars=max_latin_chars,
                max_total_ms=audio_duration_ms if audio_duration_ms > 0 else None,
            )
        else:
            segments = normalize_segments(
                segments,
                max_total_ms=audio_duration_ms if audio_duration_ms > 0 else None,
            )

        full_text = "\n".join(s["text"] for s in segments if s.get("text")).strip()
        srt_text = format_segments_as_srt(segments) if output_format == "srt" else None

        saved_path: str | None = None
        if output_path:
            dst = Path(output_path).expanduser().resolve()
            dst.parent.mkdir(parents=True, exist_ok=True)
            if output_format == "srt":
                dst.write_text(srt_text or "", encoding="utf-8")
            elif output_format == "json":
                dst.write_text(
                    json.dumps({"model": chosen_model, "text": full_text, "segments": segments},
                               ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            else:
                dst.write_text(full_text + ("\n" if full_text else ""), encoding="utf-8")
            saved_path = str(dst)

        result: dict[str, Any] = {
            "model": chosen_model,
            "audioPath": str(Path(audio_path).expanduser().resolve()),
            "text": full_text,
            "segments": segments,
            "backend": ready.get("backend"),
            "device": ready.get("device"),
        }
        if srt_text is not None:
            result["srt"] = srt_text
        if saved_path is not None:
            result["outputPath"] = saved_path
        return result
