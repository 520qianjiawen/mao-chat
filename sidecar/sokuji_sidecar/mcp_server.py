"""Lightweight MCP (Model Context Protocol) stdio server for MAO Chat.

Zero external MCP SDK dependency — speaks standard newline-delimited
JSON-RPC 2.0 over stdin/stdout (compatible with Claude Code, Codex CLI,
Cursor, Antigravity, and any MCP client). Reuses a single SidecarSession
across tool invocations and never writes logs to stdout.
"""
from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from .agent_client import SidecarSession

SERVER_INFO = {
    "name": "mao-chat",
    "version": "1.0.0",
}

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "maochat_status",
        "description": (
            "Check MAO Chat local engine status, detected hardware acceleration, "
            "configured model cache folder / mirror, and downloaded offline models."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "maochat_list_models",
        "description": (
            "List MAO Chat local ASR, translation, and TTS models with their "
            "languages, sizes, and local download status (ready/absent)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["asr", "translate", "tts"],
                    "description": "Optional filter by model stage.",
                },
                "downloadedOnly": {
                    "type": "boolean",
                    "description": "When true, return only models already downloaded locally.",
                },
            },
        },
    },
    {
        "name": "maochat_list_voices",
        "description": (
            "List built-in speaker voices for a MAO Chat local TTS model "
            "(for example kokoro-82m with 53 voices across 8 languages, or qwen3-tts-0.6b)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {
                    "type": "string",
                    "description": "TTS model id (default: kokoro-82m).",
                },
                "language": {
                    "type": "string",
                    "description": "Optional ISO language filter such as en, zh, ja, es, fr.",
                },
            },
        },
    },
    {
        "name": "maochat_tts",
        "description": (
            "Synthesize speech offline using MAO Chat's local TTS models "
            "(Kokoro 82M, Qwen3-TTS, MOSS-TTS) and save a 24 kHz mono WAV file. "
            "Supports built-in voices or zero-shot voice cloning via refAudio."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["text", "outputPath"],
            "properties": {
                "text": {"type": "string", "description": "Text to speak."},
                "outputPath": {"type": "string", "description": "Destination .wav file path."},
                "model": {"type": "string", "description": "Optional TTS model id (auto-picks a downloaded model if omitted)."},
                "voice": {"type": "string", "description": "Built-in voice name (e.g. af_heart, zf_xiaoxiao, jf_alpha)."},
                "language": {"type": "string", "description": "Optional language code (en, zh, ja, es, fr, it, pt, hi)."},
                "speed": {"type": "number", "description": "Speech speed multiplier (default 1.0)."},
                "refAudio": {"type": "string", "description": "Optional reference audio path for voice cloning models."},
                "refText": {"type": "string", "description": "Optional transcript of refAudio for ICL voice cloning models."},
            },
        },
    },
    {
        "name": "maochat_transcribe",
        "description": (
            "Transcribe a local audio or video file offline using MAO Chat's "
            "local ASR models (Hayamimi, SenseVoice, Parakeet, Whisper). "
            "Can output plain text, timestamped segments, or SRT subtitles."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["audioPath"],
            "properties": {
                "audioPath": {"type": "string", "description": "Path to local audio or video file."},
                "model": {"type": "string", "description": "Optional ASR model id (auto-picks a downloaded model if omitted)."},
                "language": {"type": "string", "description": "Optional spoken language hint (e.g. zh, en, ja; empty = auto)."},
                "format": {
                    "type": "string",
                    "enum": ["text", "srt", "json"],
                    "description": "Output format (default: text).",
                },
                "outputPath": {"type": "string", "description": "Optional file path to save the transcript or SRT."},
            },
        },
    },
    {
        "name": "maochat_translate",
        "description": (
            "Translate text offline using MAO Chat's local translation models "
            "(HY-MT, TranslateGemma, Qwen, Opus-MT) with optional terminology glossary."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["text", "sourceLang", "targetLang"],
            "properties": {
                "text": {"type": "string", "description": "Source text to translate."},
                "sourceLang": {"type": "string", "description": "Source language code (e.g. en, zh, ja)."},
                "targetLang": {"type": "string", "description": "Target language code (e.g. zh, en, ja)."},
                "model": {"type": "string", "description": "Optional translation model id (auto-picks a downloaded model if omitted)."},
                "glossary": {"type": "string", "description": "Optional glossary file path or inline 'term=translation; ...' pairs."},
                "systemPrompt": {"type": "string", "description": "Optional style or terminology instruction."},
            },
        },
    },
    {
        "name": "maochat_translate_srt",
        "description": (
            "Translate a local .srt subtitle file offline with a sliding context window "
            "and optional terminology glossary, preserving exact timestamps and outputting "
            "bilingual or translated SRT."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["srtPath", "sourceLang", "targetLang"],
            "properties": {
                "srtPath": {"type": "string", "description": "Path to input .srt file."},
                "sourceLang": {"type": "string", "description": "Source language code (e.g. en, zh, ja)."},
                "targetLang": {"type": "string", "description": "Target language code (e.g. zh, en, ja)."},
                "outputPath": {"type": "string", "description": "Optional path to save output .srt."},
                "layout": {
                    "type": "string",
                    "enum": ["translation-first", "source-first", "translation-only"],
                    "description": "Output subtitle layout (default: translation-first).",
                },
                "model": {"type": "string", "description": "Optional translation model id."},
                "glossary": {"type": "string", "description": "Optional glossary file path or inline pairs."},
                "systemPrompt": {"type": "string", "description": "Optional style instruction."},
            },
        },
    },
    {
        "name": "maochat_dub",
        "description": (
            "Dub a local video or audio file into another language (or re-voice with a "
            "different/cloned voice) offline: transcribe -> context/glossary translate -> "
            "time-fitted TTS synthesis -> auto-ducked audio mix -> mux MP4 with optional "
            "sidecar or burned bilingual subtitles."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["inputPath", "outputPath", "targetLang"],
            "properties": {
                "inputPath": {"type": "string", "description": "Source video (.mp4/.mov) or audio file path."},
                "outputPath": {"type": "string", "description": "Destination .mp4 or .wav file path."},
                "sourceLang": {"type": "string", "description": "Optional source language code (empty = auto)."},
                "targetLang": {"type": "string", "description": "Target dubbing language code (e.g. zh, en, ja)."},
                "srtPath": {"type": "string", "description": "Optional pre-existing .srt file to skip ASR."},
                "skipTranslate": {"type": "boolean", "description": "Skip translation (re-voice or pre-translated SRT)."},
                "ttsModel": {"type": "string", "description": "Optional TTS model id."},
                "voice": {"type": "string", "description": "Optional built-in voice name."},
                "refAudio": {"type": "string", "description": "Optional reference audio path for voice cloning."},
                "refText": {"type": "string", "description": "Optional reference transcript for ICL cloning."},
                "glossary": {"type": "string", "description": "Optional glossary file path or inline pairs."},
                "bgVolume": {"type": "number", "description": "Original background ducked volume 0.0-1.0 (default 0.15)."},
                "subtitles": {"type": "string", "enum": ["sidecar", "burn", "none"], "description": "Subtitle mode (default: sidecar)."},
                "subtitleLayout": {"type": "string", "enum": ["translation-first", "source-first", "translation-only"]},
            },
        },
    },
]


async def dispatch_tool(session: SidecarSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    args = arguments or {}
    if name == "maochat_status":
        return await session.status()
    if name == "maochat_list_models":
        return {
            "models": await session.list_models(
                kind=args.get("kind"),
                downloaded_only=bool(args.get("downloadedOnly", False)),
            )
        }
    if name == "maochat_list_voices":
        model = str(args.get("model") or "kokoro-82m")
        return {
            "model": model,
            "voices": await session.list_voices(model=model, language=str(args.get("language") or "")),
        }
    if name == "maochat_tts":
        return await session.tts(
            text=str(args["text"]),
            output_path=str(args["outputPath"]),
            model=args.get("model"),
            voice=args.get("voice"),
            language=str(args.get("language") or ""),
            speed=float(args.get("speed", 1.0)),
            ref_audio=args.get("refAudio"),
            ref_text=str(args.get("refText") or ""),
        )
    if name == "maochat_transcribe":
        return await session.transcribe(
            audio_path=str(args["audioPath"]),
            model=args.get("model"),
            language=str(args.get("language") or ""),
            output_format=str(args.get("format") or "text"),
            output_path=args.get("outputPath"),
        )
    if name == "maochat_translate":
        return await session.translate(
            text=str(args["text"]),
            source_lang=str(args.get("sourceLang") or "en"),
            target_lang=str(args.get("targetLang") or "zh"),
            model=args.get("model"),
            glossary=args.get("glossary"),
            system_prompt=str(args.get("systemPrompt") or ""),
        )
    if name == "maochat_translate_srt":
        return await session.translate_srt(
            srt_path=str(args["srtPath"]),
            source_lang=str(args.get("sourceLang") or "en"),
            target_lang=str(args.get("targetLang") or "zh"),
            model=args.get("model"),
            glossary=args.get("glossary"),
            layout=str(args.get("layout") or "translation-first"),
            output_path=args.get("outputPath"),
            system_prompt=str(args.get("systemPrompt") or ""),
        )
    if name == "maochat_dub":
        from .dubbing import dub_media
        return await dub_media(
            session,
            input_path=str(args["inputPath"]),
            output_path=str(args["outputPath"]),
            source_lang=str(args.get("sourceLang") or ""),
            target_lang=str(args.get("targetLang") or "zh"),
            srt_path=args.get("srtPath"),
            skip_translate=bool(args.get("skipTranslate", False)),
            tts_model=args.get("ttsModel"),
            voice=args.get("voice"),
            ref_audio=args.get("refAudio"),
            ref_text=str(args.get("refText") or ""),
            glossary=args.get("glossary"),
            bg_volume=float(args.get("bgVolume", 0.15)),
            subtitles=str(args.get("subtitles") or "sidecar"),
            subtitle_layout=str(args.get("subtitleLayout") or "translation-first"),
        )
    raise ValueError(f"Unknown tool: {name}")


async def handle_jsonrpc_message(
    msg: dict[str, Any],
    session: SidecarSession,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 message and return a response dict (or None for notifications)."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no reply
    if req_id is None:
        return None

    try:
        if method == "initialize":
            requested_version = params.get("protocolVersion") or PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": requested_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments") or {}
            try:
                data = await dispatch_tool(session, str(tool_name), tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}
                        ],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": str(exc)},
        }


async def run_stdio_server() -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    session = SidecarSession()
    try:
        while True:
            raw_line = await reader.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue

            reply = await handle_jsonrpc_message(msg, session)
            if reply is not None:
                sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        await session.close()


def main() -> None:
    try:
        asyncio.run(run_stdio_server())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
