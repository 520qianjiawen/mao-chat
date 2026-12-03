---
name: mao-chat
description: Use MAO Chat's local offline speech engine via CLI or MCP to synthesize speech (TTS / voice cloning), transcribe audio or video files (TXT / SRT / JSON), translate text offline, and inspect downloaded local models and voices.
---

# MAO Chat Local Speech & Translation Engine

Use `mao-chat` (or its MCP tools `maochat_*`) whenever you need **offline, local, zero-API-cost** speech synthesis, voice cloning, audio/video transcription, or offline text translation on this machine.

MAO Chat automatically reuses the running desktop app's local sidecar (`runtime.json`) when open, or launches a headless sidecar using the user's configured model cache folder and download mirror (`native-host-config.json`) when closed.

## Quick Commands

### 1. Check status and installed local models
```bash
mao-chat status --json
mao-chat models --downloaded --json
mao-chat voices --model kokoro-82m --lang zh --json
```

### 2. Text-to-Speech (TTS & Voice Cloning)
Synthesizes a 24 kHz mono WAV file using locally cached models (e.g. `kokoro-82m`, `qwen3-tts-0.6b`, `moss-tts-8b`):
```bash
# Built-in voice (Kokoro supports en, zh, ja, es, fr, it, pt, hi — 53 voices)
mao-chat tts "你好，这是 MAO Chat 本地离线合成的语音。" -o /tmp/out.wav --model kokoro-82m --voice zf_xiaoxiao --lang zh

# Zero-shot voice cloning (Qwen3-TTS / MOSS-TTS)
mao-chat tts "Hello from my cloned voice." -o /tmp/cloned.wav --model moss-tts-8b --ref-audio /path/to/ref.wav
```

### 3. Transcribe Audio / Video (TXT, SRT, JSON)
Decodes `.wav`, `.mp3`, `.m4a`, `.mp4`, `.mov`, etc. (via `afconvert` / `ffmpeg`) and transcribes offline:
```bash
mao-chat transcribe ~/Movies/demo.mp4 --format srt -o ~/Movies/demo.srt
mao-chat transcribe ~/Downloads/recording.m4a --lang zh --json
```

### 4. Offline Translation & Bilingual SRT
```bash
mao-chat translate "Hello world, welcome to MAO Chat." --from en --to zh --glossary "MAO Chat=猫聊"
mao-chat translate-srt ~/Movies/demo.srt --from en --to zh -o ~/Movies/demo.bilingual.srt --layout translation-first
```

### 5. Offline Video / Audio Dubbing (Auto Time-Fit + Auto-Ducking)
Transcribes, translates with context & glossary, synthesizes time-fitted dubbed speech, mixes with ducked background audio, and outputs MP4 + subtitles:
```bash
mao-chat dub ~/Movies/demo.mp4 --from en --to zh -o ~/Movies/demo-zh.mp4 --voice zf_xiaoxiao --subtitles sidecar
mao-chat dub ~/Movies/demo.mp4 --to en -o ~/Movies/demo-en.mp4 --tts-model moss-tts-8b --ref-audio ~/voice.wav --subtitles burn
```

## MCP Tools (when connected via `mao-chat mcp`)
- `maochat_status` — inspect hardware, storage folder, mirror, and downloaded models
- `maochat_list_models` — list ASR / translate / TTS models and download readiness
- `maochat_list_voices` — list built-in speaker voices for a TTS model
- `maochat_tts` — synthesize speech to WAV (built-in voice or `refAudio` cloning)
- `maochat_transcribe` — transcribe local audio/video into text, segments, or accurate SRT
- `maochat_translate` — translate text offline with optional terminology glossary
- `maochat_translate_srt` — batch-translate an `.srt` file with sliding context window & glossary
- `maochat_dub` — end-to-end offline video/audio dubbing with automatic speed time-fit and background ducking

## Guidelines
- Always check `mao-chat status` (or `maochat_status`) first if unsure which local models are already downloaded.
- Prefer passing `--json` in scripts so output is reliably machine-parseable.
- If a requested model is absent, inform the user or run `mao-chat download <model-id>`.
