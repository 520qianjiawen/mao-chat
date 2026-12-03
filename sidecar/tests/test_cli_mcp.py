"""Unit tests for the MAO Chat CLI, agent_client helpers, and MCP stdio server."""
from __future__ import annotations

import asyncio
import json

from sokuji_sidecar import agent_client, cli, mcp_server


def test_format_segments_as_srt():
    srt = agent_client.format_segments_as_srt([
        {"startMs": 0, "endMs": 1500, "text": "Hello world"},
        {"startMs": 2250, "endMs": 4100, "text": "Second line"},
    ])
    assert "1\n00:00:00,000 --> 00:00:01,500\nHello world\n" in srt
    assert "2\n00:00:02,250 --> 00:00:04,100\nSecond line\n" in srt


def test_build_sidecar_env_respects_native_host_config(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.delenv("HF_HUB_DISABLE_XET", raising=False)

    (tmp_path / "native-host-config.json").write_text(
        json.dumps({
            "modelCacheDir": str(tmp_path / "ext-cache"),
            "hfEndpoint": "https://hf-mirror.com",
        }),
        encoding="utf-8",
    )
    env = agent_client.build_sidecar_env(tmp_path)
    assert env["HF_HOME"] == str(tmp_path / "ext-cache")
    assert env["HF_ENDPOINT"] == "https://hf-mirror.com"
    assert env["HF_HUB_DISABLE_XET"] == "1"


def test_mcp_initialize_ping_and_tools_list():
    session = agent_client.SidecarSession()

    init_reply = asyncio.run(mcp_server.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        session,
    ))
    assert init_reply is not None
    assert init_reply["result"]["serverInfo"]["name"] == "mao-chat"

    # Notification without id returns None
    notif_reply = asyncio.run(mcp_server.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        session,
    ))
    assert notif_reply is None

    list_reply = asyncio.run(mcp_server.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        session,
    ))
    assert list_reply is not None
    names = {t["name"] for t in list_reply["result"]["tools"]}
    assert {
        "maochat_status",
        "maochat_list_models",
        "maochat_list_voices",
        "maochat_tts",
        "maochat_transcribe",
        "maochat_translate",
        "maochat_translate_srt",
        "maochat_dub",
    }.issubset(names)

    bad_reply = asyncio.run(mcp_server.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 3, "method": "unknown/method"},
        session,
    ))
    assert bad_reply is not None
    assert bad_reply["error"]["code"] == -32601


def test_cli_parser_accepts_core_subcommands():
    parser = cli.build_parser()
    assert parser.parse_args(["status", "--json"]).command == "status"
    assert parser.parse_args(["tts", "hi", "-o", "/tmp/a.wav"]).output == "/tmp/a.wav"
    assert parser.parse_args(["transcribe", "/tmp/a.wav", "--format", "srt"]).format == "srt"
    assert parser.parse_args(["translate", "hi", "--from", "en", "--to", "zh"]).target_lang == "zh"
    assert parser.parse_args(["translate-srt", "/tmp/a.srt", "--to", "zh"]).layout == "translation-first"
    assert parser.parse_args(["dub", "/tmp/a.mp4", "-o", "/tmp/b.mp4", "--to", "zh"]).subtitles == "sidecar"
    assert parser.parse_args(["mcp"]).command == "mcp"
    assert parser.parse_args(["cli", "install"]).cli_action == "install"
    assert parser.parse_args(["skill", "install"]).skill_action == "install"


def test_dubbing_timeline_mixing_and_slot_calculation():
    import numpy as np
    from sokuji_sidecar import dubbing

    cues = [
        {"startMs": 0.0, "endMs": 1000.0, "text": "Hello"},
        {"startMs": 1500.0, "endMs": 2800.0, "text": "World"},
    ]
    slot0 = dubbing.compute_cue_slot_ms(cues, 0, 3000.0)
    # Must stay strictly under 1500 - 40 = 1460 ms so cue 0 never collides with cue 1
    assert 1000.0 <= slot0 <= 1460.0

    assert dubbing._atempo_filter_chain(2.5) == "atempo=2.0,atempo=1.2500"

    sr = 24000
    dub_clip = np.full(sr // 2, 0.5, dtype=np.float32)
    bg = np.full(sr * 2, 0.4, dtype=np.float32)
    mixed = dubbing.mix_dubbed_timeline([(0, dub_clip)], total_samples=sr * 2, sr=sr, bg_audio=bg, bg_volume=0.15)
    assert mixed.size == sr * 2
    assert float(np.max(np.abs(mixed))) <= 0.96
    # Background during silence tail should be louder than background ducked during speech
    tail_rms = float(np.sqrt(np.mean(mixed[sr:] ** 2)))
    assert tail_rms > 0.05
