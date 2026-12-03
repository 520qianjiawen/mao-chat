"""Speech document utilities: monotonic timestamps, smart SRT segmentation,
SRT parsing/formatting, and glossary/context translation prompt assembly.

Shared by MAO Chat offline transcription, bilingual SRT translation, and
video dubbing pipelines.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?])\s*|(?<=[.;])\s+(?=[A-Z0-9\u4e00-\u9fff\"'(])")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[，、；：,:])\s*")
_SRT_TIME_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def is_mostly_cjk(text: str) -> bool:
    if not text:
        return False
    cjk = len(_CJK_RE.findall(text))
    non_space = len(re.sub(r"\s+", "", text))
    return non_space > 0 and (cjk / non_space) >= 0.3


def format_srt_timestamp(ms: float) -> str:
    total_ms = max(0, int(round(ms)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _parse_srt_ms(h: str, m: str, s: str, ms: str) -> float:
    ms_norm = int(ms.ljust(3, "0")[:3])
    return (int(h) * 3600 + int(m) * 60 + int(s)) * 1000.0 + ms_norm


def normalize_segments(
    segments: list[dict[str, Any]],
    *,
    min_duration_ms: float = 400.0,
    max_total_ms: float | None = None,
) -> list[dict[str, Any]]:
    """Enforce strictly monotonic, non-overlapping absolute timestamps."""
    cleaned: list[dict[str, Any]] = []
    for raw in segments:
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        start_ms = max(0.0, float(raw.get("startMs") or 0.0))
        dur_ms = float(raw.get("durationMs") or 0.0)
        end_ms = float(raw.get("endMs") or (start_ms + max(dur_ms, min_duration_ms)))
        if end_ms <= start_ms:
            end_ms = start_ms + max(dur_ms, min_duration_ms)
        cleaned.append({**raw, "text": text, "startMs": start_ms, "endMs": end_ms})

    cleaned.sort(key=lambda s: (s["startMs"], s["endMs"]))

    out: list[dict[str, Any]] = []
    prev_end = 0.0
    for seg in cleaned:
        start_ms = seg["startMs"]
        end_ms = seg["endMs"]
        if start_ms < prev_end:
            # Clamp start forward to previous end; keep original duration if possible
            orig_dur = max(end_ms - start_ms, min_duration_ms)
            start_ms = prev_end
            end_ms = max(end_ms, start_ms + min(orig_dur, 1200.0))
        if max_total_ms is not None and max_total_ms > 0:
            end_ms = min(end_ms, max_total_ms)
            if start_ms >= end_ms:
                start_ms = max(prev_end, max(0.0, end_ms - min_duration_ms))
        if end_ms <= start_ms:
            end_ms = start_ms + min_duration_ms
        prev_end = end_ms
        out.append({
            **seg,
            "startMs": round(start_ms, 1),
            "endMs": round(end_ms, 1),
            "durationMs": round(end_ms - start_ms, 1),
        })
    return out


def _split_long_piece(piece: str, max_len: int, cjk: bool) -> list[str]:
    piece = piece.strip()
    if not piece or len(piece) <= max_len:
        return [piece] if piece else []

    # 1. Try splitting at clause punctuation
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(piece) if c.strip()]
    if len(clauses) > 1:
        packed = _pack_units(clauses, max_len, "" if cjk else " ")
        out: list[str] = []
        for item in packed:
            if len(item) > max_len:
                out.extend(_hard_split(item, max_len, cjk))
            else:
                out.append(item)
        return out
    return _hard_split(piece, max_len, cjk)


def _pack_units(units: list[str], max_len: int, joiner: str) -> list[str]:
    packed: list[str] = []
    buf = ""
    for u in units:
        if not buf:
            buf = u
        elif len(buf) + len(joiner) + len(u) <= max_len:
            buf = buf + joiner + u
        else:
            packed.append(buf)
            buf = u
    if buf:
        packed.append(buf)
    return packed


def _hard_split(text: str, max_len: int, cjk: bool) -> list[str]:
    text = text.strip()
    if len(text) <= max_len:
        return [text] if text else []
    if not cjk:
        words = text.split()
        if len(words) > 1:
            return _pack_units(words, max_len, " ")
    # Balanced split to avoid orphan 1-2 char tails
    n_chunks = max(2, (len(text) + max_len - 1) // max_len)
    target = (len(text) + n_chunks - 1) // n_chunks
    return [text[i:i + target].strip() for i in range(0, len(text), target) if text[i:i + target].strip()]


def split_text_for_subtitles(
    text: str,
    *,
    max_cjk_chars: int = 22,
    max_latin_chars: int = 46,
) -> list[str]:
    raw = re.sub(r"\s+", " ", (text or "")).strip()
    if not raw:
        return []
    cjk = is_mostly_cjk(raw)
    max_len = max_cjk_chars if cjk else max_latin_chars
    if len(raw) <= max_len:
        return [raw]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(raw) if s.strip()]
    if not sentences:
        sentences = [raw]

    cues: list[str] = []
    for sent in sentences:
        cues.extend(_split_long_piece(sent, max_len, cjk))

    # Merge tiny trailing fragments (< 30% of max_len) back into previous cue when safe
    merged: list[str] = []
    joiner = "" if cjk else " "
    for cue in cues:
        if merged and len(cue) < max(3, int(max_len * 0.25)) and len(merged[-1]) + len(joiner) + len(cue) <= int(max_len * 1.15):
            merged[-1] = merged[-1] + joiner + cue
        else:
            merged.append(cue)
    return merged


def _char_weight(text: str) -> int:
    core = re.sub(r"[\s.,;:!?。！？、，；：\"'()（）]+", "", text)
    return max(1, len(core))


def split_segments_for_subtitles(
    segments: list[dict[str, Any]],
    *,
    max_cjk_chars: int = 22,
    max_latin_chars: int = 46,
    max_total_ms: float | None = None,
) -> list[dict[str, Any]]:
    """Normalize timeline and split long utterances into readable subtitle cues
    with proportional timestamp interpolation."""
    normalized = normalize_segments(segments, max_total_ms=max_total_ms)
    out: list[dict[str, Any]] = []
    for seg in normalized:
        pieces = split_text_for_subtitles(
            seg["text"],
            max_cjk_chars=max_cjk_chars,
            max_latin_chars=max_latin_chars,
        )
        if len(pieces) <= 1:
            out.append(seg)
            continue
        start_ms = float(seg["startMs"])
        end_ms = float(seg["endMs"])
        span = max(1.0, end_ms - start_ms)
        weights = [_char_weight(p) for p in pieces]
        total_w = float(sum(weights))
        cursor = start_ms
        for i, (piece, w) in enumerate(zip(pieces, weights)):
            next_t = end_ms if i == len(pieces) - 1 else cursor + span * (w / total_w)
            out.append({
                "startMs": round(cursor, 1),
                "endMs": round(next_t, 1),
                "durationMs": round(max(1.0, next_t - cursor), 1),
                "language": seg.get("language"),
                "text": piece,
            })
            cursor = next_t
    return normalize_segments(out, max_total_ms=max_total_ms)


def parse_srt(srt_text: str) -> list[dict[str, Any]]:
    """Parse an SRT string into structured segments."""
    text = (srt_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text.strip())
    cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [ln.rstrip() for ln in block.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        time_line_idx = 0
        if not _SRT_TIME_RE.match(lines[0]) and len(lines) >= 2 and _SRT_TIME_RE.match(lines[1]):
            time_line_idx = 1
        m = _SRT_TIME_RE.match(lines[time_line_idx])
        if not m:
            continue
        start_ms = _parse_srt_ms(m.group(1), m.group(2), m.group(3), m.group(4))
        end_ms = _parse_srt_ms(m.group(5), m.group(6), m.group(7), m.group(8))
        body = "\n".join(lines[time_line_idx + 1:]).strip()
        if not body:
            continue
        cues.append({
            "index": len(cues) + 1,
            "startMs": round(start_ms, 1),
            "endMs": round(max(end_ms, start_ms + 100.0), 1),
            "durationMs": round(max(100.0, end_ms - start_ms), 1),
            "text": body,
        })
    return cues


def format_srt(segments: list[dict[str, Any]], text_key: str = "text") -> str:
    blocks: list[str] = []
    idx = 1
    for seg in segments:
        body = str(seg.get(text_key) or "").strip()
        if not body:
            continue
        start_ms = float(seg.get("startMs") or 0.0)
        end_ms = float(seg.get("endMs") or (start_ms + max(500.0, float(seg.get("durationMs") or 0.0))))
        if end_ms <= start_ms:
            end_ms = start_ms + 500.0
        blocks.append(f"{idx}\n{format_srt_timestamp(start_ms)} --> {format_srt_timestamp(end_ms)}\n{body}\n")
        idx += 1
    return "\n".join(blocks).strip() + ("\n" if blocks else "")


def format_bilingual_srt(
    segments: list[dict[str, Any]],
    *,
    layout: str = "translation-first",
) -> str:
    """Format translated segments as bilingual or translation-only SRT.

    layout:
      - 'translation-first' (default): translated line on top, original below
      - 'source-first': original line on top, translated below
      - 'translation-only': translated text only
    """
    blocks: list[str] = []
    idx = 1
    for seg in segments:
        src = str(seg.get("text") or "").strip()
        tr = str(seg.get("translation") or "").strip()
        if layout == "translation-only":
            body = tr or src
        elif layout == "source-first":
            body = f"{src}\n{tr}" if (src and tr and tr != src) else (src or tr)
        else:
            body = f"{tr}\n{src}" if (src and tr and tr != src) else (tr or src)
        if not body:
            continue
        start_ms = float(seg.get("startMs") or 0.0)
        end_ms = float(seg.get("endMs") or (start_ms + max(500.0, float(seg.get("durationMs") or 0.0))))
        if end_ms <= start_ms:
            end_ms = start_ms + 500.0
        blocks.append(f"{idx}\n{format_srt_timestamp(start_ms)} --> {format_srt_timestamp(end_ms)}\n{body}\n")
        idx += 1
    return "\n".join(blocks).strip() + ("\n" if blocks else "")


def parse_glossary(raw: str | dict[str, str] | None) -> dict[str, str]:
    """Parse glossary entries from a dict, JSON string, or lines like `term=translation` / `term: translation`."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip() and str(v).strip()}
    text = str(raw).strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return parse_glossary(obj)
        except Exception:
            pass
    entries: dict[str, str] = {}
    # Split by newlines or semicolons
    for line in re.split(r"[\r\n;；]+", text):
        cleaned = line.strip().lstrip("-*• ").strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        sep_match = re.search(r"\s*(?:=>|->|=|\t|:|：)\s*", cleaned)
        if not sep_match:
            continue
        k = cleaned[:sep_match.start()].strip()
        v = cleaned[sep_match.end():].strip()
        if k and v:
            entries[k] = v
    return entries


def load_glossary(glossary_arg: str | Path | dict[str, str] | None) -> dict[str, str]:
    """Load glossary from a file path (JSON/TXT/TSV) or inline text/dict."""
    if not glossary_arg:
        return {}
    if isinstance(glossary_arg, dict):
        return parse_glossary(glossary_arg)
    candidate = Path(str(glossary_arg)).expanduser()
    if candidate.is_file():
        return parse_glossary(candidate.read_text(encoding="utf-8"))
    return parse_glossary(str(glossary_arg))


def build_translation_prompt(
    *,
    glossary: dict[str, str] | None = None,
    context_history: list[tuple[str, str]] | None = None,
    custom_prompt: str = "",
) -> str:
    """Assemble a concise, high-precision system prompt with glossary & sliding context."""
    parts: list[str] = []
    if custom_prompt and custom_prompt.strip():
        parts.append(custom_prompt.strip())
    if glossary:
        lines = [f"- {src} -> {tgt}" for src, tgt in glossary.items()]
        parts.append(
            "Use this terminology glossary strictly when these terms appear:\n"
            + "\n".join(lines)
        )
    if context_history:
        recent = context_history[-3:]
        ctx_lines = [f"  Source: {s}\n  Translation: {t}" for s, t in recent if s and t]
        if ctx_lines:
            parts.append(
                "Previous subtitle lines (for context and consistency ONLY — "
                "do NOT repeat them; translate ONLY the new input text):\n"
                + "\n".join(ctx_lines)
            )
    return "\n\n".join(parts)
