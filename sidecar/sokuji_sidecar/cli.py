"""Command-line interface for MAO Chat local speech/translation engine & MCP.

Invoke via `mao-chat <command>` (bin/mao-chat) or `python3 -m sokuji_sidecar.cli`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .agent_client import SidecarSession


def _find_repo_or_resources_root() -> Path:
    """Locate the repo root or packaged app Resources dir containing bin/ and skills/."""
    env_root = (os.environ.get("MAO_CHAT_ROOT") or "").strip()
    if env_root and Path(env_root).exists():
        return Path(env_root)
    here = Path(__file__).resolve()
    # Dev layout: <repo>/sidecar/sokuji_sidecar/cli.py -> <repo>
    # Packaged layout: <App>/Contents/Resources/sidecar/sokuji_sidecar/cli.py -> <App>/Contents/Resources
    for parent in here.parents:
        if (parent / "skills" / "mao-chat" / "SKILL.md").is_file() or (parent / "bin" / "mao-chat").is_file():
            return parent
    return here.parents[2]


def _launcher_path() -> Path:
    root = _find_repo_or_resources_root()
    candidate = root / "bin" / "mao-chat"
    if candidate.is_file():
        return candidate
    packaged = Path("/Applications/MAO Chat.app/Contents/Resources/bin/mao-chat")
    if packaged.is_file():
        return packaged
    return candidate


def _skill_source_dir() -> Path:
    root = _find_repo_or_resources_root()
    candidate = root / "skills" / "mao-chat"
    if (candidate / "SKILL.md").is_file():
        return candidate
    packaged = Path("/Applications/MAO Chat.app/Contents/Resources/skills/mao-chat")
    if (packaged / "SKILL.md").is_file():
        return packaged
    return candidate


def _emit(data: Any, *, as_json: bool) -> None:
    if as_json or not sys.stdout.isatty():
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_cli_install(args: argparse.Namespace) -> int:
    src = _launcher_path().resolve()
    if not src.is_file():
        print(f"Error: launcher not found at {src}", file=sys.stderr)
        return 1
    src.chmod(src.stat().st_mode | 0o755)
    target_dir = Path(args.dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    link = target_dir / "mao-chat"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(src)

    path_entries = [str(Path(p).expanduser().resolve()) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    in_path = str(target_dir) in path_entries
    result = {
        "installed": str(link),
        "target": str(src),
        "inPath": in_path,
        "hint": None if in_path else f'Add to PATH: export PATH="{target_dir}:$PATH"',
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Installed mao-chat CLI -> {link} (target: {src})")
        if not in_path:
            print(f'Note: {target_dir} is not on PATH. Add to ~/.zshrc:\n  export PATH="{target_dir}:$PATH"')
    return 0


def _cmd_skill_install(args: argparse.Namespace) -> int:
    src_dir = _skill_source_dir().resolve()
    if not (src_dir / "SKILL.md").is_file():
        print(f"Error: SKILL.md not found at {src_dir}", file=sys.stderr)
        return 1

    targets = [Path(args.dir).expanduser().resolve()] if args.dir else [
        Path.home() / ".agents" / "skills" / "mao-chat",
        Path.home() / ".claude" / "skills" / "mao-chat",
    ]
    installed: list[str] = []
    for dst in targets:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        dst.symlink_to(src_dir)
        installed.append(str(dst))

    result = {"source": str(src_dir), "installed": installed}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for p in installed:
            print(f"Installed MAO Chat skill -> {p}")
    return 0


def _cmd_mcp_config(args: argparse.Namespace) -> int:
    cmd = shutil.which("mao-chat") or str(_launcher_path().resolve())
    snippet = {
        "mcpServers": {
            "mao-chat": {
                "command": cmd,
                "args": ["mcp"],
            }
        }
    }
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    return 0


async def _run_async(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))

    if args.command == "mcp":
        if getattr(args, "mcp_action", None) == "config":
            return _cmd_mcp_config(args)
        from .mcp_server import run_stdio_server
        await run_stdio_server()
        return 0

    async with SidecarSession() as session:
        if args.command == "status":
            data = await session.status()
            if as_json or not sys.stdout.isatty():
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                hw = data["hardware"]
                cfg = data["config"]
                mode = "reused live desktop sidecar" if data["reusedDesktopSidecar"] else "temporary headless sidecar"
                print(f"MAO Chat Engine: OK (port {data['port']}, {mode})")
                print(f"Hardware:        {hw.get('os')}/{hw.get('arch')}, {hw.get('cpuCores')} cores, accel={hw.get('accelAvailable')}")
                print(f"Model Folder:    {cfg['modelCacheDir']}")
                print(f"Download Source: {cfg['hfEndpoint']}")
                print(f"Downloaded ({len(data['downloadedModels'])}):")
                for m in data["downloadedModels"]:
                    print(f"  - [{m['kind']}] {m['id']} ({m['name']})")
            return 0

        if args.command == "models":
            models = await session.list_models(kind=args.kind, downloaded_only=args.downloaded)
            if as_json or not sys.stdout.isatty():
                print(json.dumps({"models": models}, ensure_ascii=False, indent=2))
            else:
                for m in models:
                    mark = "✓" if m["status"] == "ready" else "·"
                    size_mb = f"{m['sizeBytes'] / (1024 * 1024):.0f}MB" if m.get("sizeBytes") else "?"
                    print(f" {mark} [{m['kind']:9s}] {m['id']:30s} {size_mb:>8s}  {m['name']}")
            return 0

        if args.command == "voices":
            voices = await session.list_voices(model=args.model, language=args.lang or "")
            if as_json or not sys.stdout.isatty():
                print(json.dumps({"model": args.model, "voices": voices}, ensure_ascii=False, indent=2))
            else:
                print(f"Voices for {args.model} ({len(voices)}):")
                for v in voices:
                    lang = v.get("language") or "multi"
                    gender = v.get("gender") or "-"
                    default_tag = " [default]" if v.get("default") else ""
                    print(f"  - {v['name']:22s} ({lang}, {gender}){default_tag}")
            return 0

        if args.command == "download":
            def _progress(done: int, total: int):
                if total and sys.stderr.isatty():
                    pct = min(100.0, done * 100.0 / total)
                    mb_done = done / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    sys.stderr.write(f"\rDownloading {args.model}: {pct:5.1f}% ({mb_done:.1f}/{mb_tot:.1f} MB)")
                    sys.stderr.flush()

            res = await session.download_model(args.model, on_progress=_progress)
            if sys.stderr.isatty():
                sys.stderr.write("\n")
            _emit(res, as_json=as_json)
            return 0

        if args.command == "tts":
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            res = await session.tts(
                text=text,
                output_path=args.output,
                model=args.model,
                voice=args.voice,
                language=args.lang or "",
                speed=args.speed,
                ref_audio=args.ref_audio,
                ref_text=args.ref_text or "",
                device=args.device,
            )
            if as_json or not sys.stdout.isatty():
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Saved {res['outputPath']} "
                    f"({res['durationSec']}s, {res['sampleRate']}Hz, model={res['model']}, voice={res['voice']}, {res['generationTimeMs']}ms)"
                )
            return 0

        if args.command == "translate":
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            res = await session.translate(
                text=text,
                source_lang=args.source_lang,
                target_lang=args.target_lang,
                model=args.model,
                device=args.device,
                system_prompt=args.prompt or "",
                glossary=args.glossary,
            )
            if as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(res["translatedText"])
            return 0

        if args.command == "translate-srt":
            res = await session.translate_srt(
                srt_path=args.file,
                source_lang=args.source_lang,
                target_lang=args.target_lang,
                model=args.model,
                device=args.device,
                system_prompt=args.prompt or "",
                glossary=args.glossary,
                layout=args.layout,
                output_path=args.output,
            )
            if as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.output:
                print(f"Saved {res['outputPath']} ({res['cueCount']} cues, layout={res['layout']}, model={res['model']})")
            else:
                print(res.get("srt") or "", end="")
            return 0

        if args.command == "transcribe":
            res = await session.transcribe(
                audio_path=args.file,
                model=args.model,
                language=args.lang or "",
                output_format=args.format,
                output_path=args.output,
                device=args.device,
            )
            if as_json or args.format == "json":
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.format == "srt":
                print(res.get("srt") or "", end="")
            else:
                print(res.get("text") or "")
            return 0

        if args.command == "dub":
            from .dubbing import dub_media
            res = await dub_media(
                session,
                input_path=args.file,
                output_path=args.output,
                source_lang=args.source_lang or "",
                target_lang=args.target_lang,
                srt_path=args.srt,
                skip_translate=args.skip_translate,
                asr_model=args.asr_model,
                translate_model=args.translate_model,
                tts_model=args.tts_model,
                voice=args.voice,
                ref_audio=args.ref_audio,
                ref_text=args.ref_text or "",
                glossary=args.glossary,
                system_prompt=args.prompt or "",
                speed=args.speed,
                max_speed=args.max_speed,
                bg_volume=args.bg_volume,
                subtitles=args.subtitles,
                subtitle_layout=args.subtitle_layout,
                device=args.device,
            )
            if as_json or not sys.stdout.isatty():
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Dubbed {res['outputPath']} ({res['durationSec']}s, "
                    f"{res['cueCount']} cues, time-fitted={res['timeFittedCues']}, "
                    f"tts={res['ttsModel']}, voice={res['voice']})"
                )
                if res.get("subtitlePath"):
                    print(f"Subtitles: {res['subtitlePath']}")
            return 0

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mao-chat",
        description="MAO Chat CLI & MCP server for local offline ASR, translation, and TTS.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show local engine, hardware, mirror, and downloaded models")
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_models = sub.add_parser("models", help="List available and downloaded local models")
    p_models.add_argument("--kind", choices=["asr", "translate", "tts"], help="Filter by model kind")
    p_models.add_argument("--downloaded", action="store_true", help="Show only downloaded models")
    p_models.add_argument("--json", action="store_true", help="Output JSON")

    p_voices = sub.add_parser("voices", help="List built-in voices for a TTS model")
    p_voices.add_argument("--model", default="kokoro-82m", help="TTS model id (default: kokoro-82m)")
    p_voices.add_argument("--lang", default="", help="Filter by ISO language code (e.g. zh, en, ja)")
    p_voices.add_argument("--json", action="store_true", help="Output JSON")

    p_dl = sub.add_parser("download", help="Download a local model using configured mirror & storage dir")
    p_dl.add_argument("model", help="Catalog model id (e.g. kokoro-82m, sense-voice)")
    p_dl.add_argument("--json", action="store_true", help="Output JSON")

    p_tts = sub.add_parser("tts", help="Synthesize speech to a WAV file offline")
    p_tts.add_argument("text", help="Text to speak (use '-' to read from stdin)")
    p_tts.add_argument("-o", "--output", required=True, help="Output .wav path")
    p_tts.add_argument("--model", default=None, help="TTS model id (auto-picks downloaded model if omitted)")
    p_tts.add_argument("--voice", default=None, help="Built-in voice name (e.g. af_heart, zf_xiaoxiao)")
    p_tts.add_argument("--lang", default="", help="Language code (en, zh, ja, es, fr, it, pt, hi)")
    p_tts.add_argument("--speed", type=float, default=1.0, help="Speech speed multiplier (default: 1.0)")
    p_tts.add_argument("--ref-audio", default=None, help="Reference audio file for voice cloning models")
    p_tts.add_argument("--ref-text", default="", help="Reference transcript for ICL voice cloning models")
    p_tts.add_argument("--device", default="auto", help="Device override (auto/cpu/gpu)")
    p_tts.add_argument("--json", action="store_true", help="Output JSON metadata")

    p_tr = sub.add_parser("translate", help="Translate text offline using a local translation model")
    p_tr.add_argument("text", help="Text to translate (use '-' to read from stdin)")
    p_tr.add_argument("--from", dest="source_lang", default="en", help="Source language code (default: en)")
    p_tr.add_argument("--to", dest="target_lang", default="zh", help="Target language code (default: zh)")
    p_tr.add_argument("--model", default=None, help="Translation model id (auto-picks downloaded model)")
    p_tr.add_argument("--glossary", default=None, help="Glossary file path or inline 'term=translation; ...'")
    p_tr.add_argument("--prompt", default="", help="Optional style or terminology instruction")
    p_tr.add_argument("--device", default="auto", help="Device override")
    p_tr.add_argument("--json", action="store_true", help="Output JSON")

    p_srt = sub.add_parser("translate-srt", help="Batch-translate an SRT subtitle file with context window & glossary")
    p_srt.add_argument("file", help="Path to source .srt file")
    p_srt.add_argument("--from", dest="source_lang", default="en", help="Source language code (default: en)")
    p_srt.add_argument("--to", dest="target_lang", default="zh", help="Target language code (default: zh)")
    p_srt.add_argument("-o", "--output", default=None, help="Optional output .srt path")
    p_srt.add_argument(
        "--layout",
        choices=["translation-first", "source-first", "translation-only"],
        default="translation-first",
        help="Subtitle layout (default: translation-first bilingual)",
    )
    p_srt.add_argument("--model", default=None, help="Translation model id (auto-picks downloaded model)")
    p_srt.add_argument("--glossary", default=None, help="Glossary file path or inline 'term=translation; ...'")
    p_srt.add_argument("--prompt", default="", help="Optional style or terminology instruction")
    p_srt.add_argument("--device", default="auto", help="Device override")
    p_srt.add_argument("--json", action="store_true", help="Output JSON")

    p_asr = sub.add_parser("transcribe", help="Transcribe a local audio or video file offline")
    p_asr.add_argument("file", help="Path to local audio or video file")
    p_asr.add_argument("--model", default=None, help="ASR model id (auto-picks downloaded model)")
    p_asr.add_argument("--lang", default="", help="Spoken language hint (empty = auto)")
    p_asr.add_argument("--format", choices=["text", "srt", "json"], default="text", help="Output format")
    p_asr.add_argument("-o", "--output", default=None, help="Optional file path to save output")
    p_asr.add_argument("--device", default="auto", help="Device override")
    p_asr.add_argument("--json", action="store_true", help="Output JSON")

    p_dub = sub.add_parser("dub", help="End-to-end offline video/audio dubbing with time-fit & auto-ducking")
    p_dub.add_argument("file", help="Input video (.mp4/.mov) or audio (.wav/.mp3/.m4a) path")
    p_dub.add_argument("-o", "--output", required=True, help="Output video (.mp4) or audio (.wav) path")
    p_dub.add_argument("--from", dest="source_lang", default="", help="Source language code (empty = auto)")
    p_dub.add_argument("--to", dest="target_lang", default="zh", help="Target dubbing language code (default: zh)")
    p_dub.add_argument("--srt", default=None, help="Optional pre-existing .srt file (skips ASR)")
    p_dub.add_argument("--skip-translate", action="store_true", help="Skip translation (re-voice in same language or use already-translated SRT)")
    p_dub.add_argument("--asr-model", default=None, help="ASR model id")
    p_dub.add_argument("--translate-model", default=None, help="Translation model id")
    p_dub.add_argument("--tts-model", default=None, help="TTS model id (e.g. kokoro-82m, qwen3-tts-0.6b, moss-tts-8b)")
    p_dub.add_argument("--voice", default=None, help="Built-in voice name")
    p_dub.add_argument("--ref-audio", default=None, help="Reference audio clip for voice cloning")
    p_dub.add_argument("--ref-text", default="", help="Reference transcript for ICL voice cloning")
    p_dub.add_argument("--glossary", default=None, help="Glossary file path or inline 'term=translation; ...'")
    p_dub.add_argument("--prompt", default="", help="Optional translation style instruction")
    p_dub.add_argument("--speed", type=float, default=1.0, help="Base TTS speed (default: 1.0)")
    p_dub.add_argument("--max-speed", type=float, default=1.35, help="Max auto time-fit TTS speed (default: 1.35)")
    p_dub.add_argument("--bg-volume", type=float, default=0.15, help="Auto-ducked original background volume 0.0-1.0 (default: 0.15)")
    p_dub.add_argument("--subtitles", choices=["sidecar", "burn", "none"], default="sidecar", help="Subtitle export mode (default: sidecar)")
    p_dub.add_argument("--subtitle-layout", choices=["translation-first", "source-first", "translation-only"], default="translation-first")
    p_dub.add_argument("--device", default="auto", help="Device override")
    p_dub.add_argument("--json", action="store_true", help="Output JSON")

    p_mcp = sub.add_parser("mcp", help="Run the MCP stdio server (or print client config)")
    p_mcp.add_argument("mcp_action", nargs="?", choices=["config"], help="Optional sub-action: 'config'")

    p_cli = sub.add_parser("cli", help="Manage mao-chat CLI installation")
    cli_sub = p_cli.add_subparsers(dest="cli_action", required=True)
    p_cli_install = cli_sub.add_parser("install", help="Install mao-chat symlink into PATH")
    p_cli_install.add_argument("--dir", default="~/.local/bin", help="Install directory (default: ~/.local/bin)")
    p_cli_install.add_argument("--json", action="store_true", help="Output JSON")

    p_skill = sub.add_parser("skill", help="Manage MAO Chat agent skill installation")
    skill_sub = p_skill.add_subparsers(dest="skill_action", required=True)
    p_skill_install = skill_sub.add_parser("install", help="Install SKILL.md into ~/.agents/skills and ~/.claude/skills")
    p_skill_install.add_argument("--dir", default=None, help="Custom target directory for the skill folder")
    p_skill_install.add_argument("--json", action="store_true", help="Output JSON")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "cli" and args.cli_action == "install":
            return _cmd_cli_install(args)
        if args.command == "skill" and args.skill_action == "install":
            return _cmd_skill_install(args)
        return asyncio.run(_run_async(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
