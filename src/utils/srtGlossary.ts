/**
 * Pure utilities for Terminology Glossary and Bilingual SRT Subtitle Translation.
 * Used by TextTranslationView so desktop users get the same glossary +
 * context-window + bilingual SRT capabilities as the MAO Chat CLI / MCP.
 */

export type BilingualSrtLayout = 'translation-first' | 'source-first' | 'translation-only';

export interface SrtCue {
  index: number;
  timecode: string;
  text: string;
  translation?: string;
}

const SRT_TIMECODE_RE = /^\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}(?:[^\n]*)$/;

export function parseGlossaryText(raw: string): Record<string, string> {
  const result: Record<string, string> = {};
  if (!raw || !raw.trim()) return result;
  const trimmed = raw.trim();
  if (trimmed.startsWith('{')) {
    try {
      const parsed = JSON.parse(trimmed);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        for (const [k, v] of Object.entries(parsed)) {
          const ks = String(k).trim();
          const vs = String(v).trim();
          if (ks && vs) result[ks] = vs;
        }
        return result;
      }
    } catch {
      // fall through to line parser
    }
  }
  for (const line of trimmed.split(/[\r\n;；]+/)) {
    const cleaned = line.trim().replace(/^[-*•]\s*/, '');
    if (!cleaned || cleaned.startsWith('#')) continue;
    const match = cleaned.match(/\s*(?:=>|->|=|\t|:|：)\s*/);
    if (!match || match.index === undefined) continue;
    const k = cleaned.slice(0, match.index).trim();
    const v = cleaned.slice(match.index + match[0].length).trim();
    if (k && v) result[k] = v;
  }
  return result;
}

export function buildGlossaryAndContextPrompt(
  basePrompt: string,
  glossary: Record<string, string>,
  contextHistory?: Array<{ source: string; translation: string }>,
): string {
  const parts: string[] = [];
  if (basePrompt.trim()) parts.push(basePrompt.trim());

  const entries = Object.entries(glossary);
  if (entries.length > 0) {
    parts.push(
      'Use this terminology glossary strictly whenever these terms appear:\n'
      + entries.map(([src, tgt]) => `- ${src} -> ${tgt}`).join('\n'),
    );
  }

  if (contextHistory && contextHistory.length > 0) {
    const recent = contextHistory.slice(-3).filter((c) => c.source && c.translation);
    if (recent.length > 0) {
      parts.push(
        'Previous subtitle lines (for context and consistency ONLY — do NOT repeat them; output ONLY the translation of the new input):\n'
        + recent.map((c) => `  Source: ${c.source}\n  Translation: ${c.translation}`).join('\n'),
      );
    }
  }

  return parts.join('\n\n');
}

export function looksLikeSrt(text: string): boolean {
  if (!text || text.length < 18) return false;
  const lines = text.replace(/\r\n/g, '\n').split('\n').slice(0, 12);
  return lines.some((ln) => SRT_TIMECODE_RE.test(ln));
}

export function parseSrtText(raw: string): SrtCue[] {
  const normalized = (raw || '').replace(/^\uFEFF/, '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
  if (!normalized) return [];
  const blocks = normalized.split(/\n{2,}/);
  const cues: SrtCue[] = [];
  for (const block of blocks) {
    const lines = block.split('\n').map((l) => l.trimEnd()).filter((l) => l.trim().length > 0);
    if (lines.length < 2) continue;
    let timeIdx = 0;
    if (!SRT_TIMECODE_RE.test(lines[0]) && SRT_TIMECODE_RE.test(lines[1])) {
      timeIdx = 1;
    }
    if (!SRT_TIMECODE_RE.test(lines[timeIdx])) continue;
    const text = lines.slice(timeIdx + 1).join('\n').trim();
    if (!text) continue;
    cues.push({
      index: cues.length + 1,
      timecode: lines[timeIdx].trim(),
      text,
    });
  }
  return cues;
}

export function formatBilingualSrtText(
  cues: SrtCue[],
  layout: BilingualSrtLayout = 'translation-first',
): string {
  const out: string[] = [];
  let idx = 1;
  for (const cue of cues) {
    const src = (cue.text || '').trim();
    const tr = (cue.translation || '').trim();
    let body = '';
    if (layout === 'translation-only') {
      body = tr || src;
    } else if (layout === 'source-first') {
      body = src && tr && tr !== src ? `${src}\n${tr}` : (src || tr);
    } else {
      body = src && tr && tr !== src ? `${tr}\n${src}` : (tr || src);
    }
    if (!body) continue;
    out.push(`${idx}\n${cue.timecode}\n${body}`);
    idx += 1;
  }
  return out.length > 0 ? `${out.join('\n\n')}\n` : '';
}
