import { describe, it, expect } from 'vitest';
import {
  parseGlossaryText,
  buildGlossaryAndContextPrompt,
  looksLikeSrt,
  parseSrtText,
  formatBilingualSrtText,
} from './srtGlossary';

describe('srtGlossary utilities', () => {
  it('parses inline, newline, and JSON glossary formats', () => {
    expect(parseGlossaryText('MAO Chat=猫聊\nGranulator: 破碎机\n# comment\n- Kokoro -> 可可罗')).toEqual({
      'MAO Chat': '猫聊',
      Granulator: '破碎机',
      Kokoro: '可可罗',
    });
    expect(parseGlossaryText('{"Shredder": "撕碎机"}')).toEqual({ Shredder: '撕碎机' });
  });

  it('builds a combined glossary + sliding context prompt', () => {
    const prompt = buildGlossaryAndContextPrompt(
      'Translate concisely.',
      { 'MAO Chat': '猫聊' },
      [{ source: 'Hello.', translation: '你好。' }],
    );
    expect(prompt).toContain('Translate concisely.');
    expect(prompt).toContain('- MAO Chat -> 猫聊');
    expect(prompt).toContain('Source: Hello.');
    expect(prompt).toContain('Translation: 你好。');
  });

  it('detects, parses, and formats bilingual SRT preserving timecodes', () => {
    const srt = [
      '1',
      '00:00:00,000 --> 00:00:02,100',
      'Hello world.',
      '',
      '2',
      '00:00:02,100 --> 00:00:04,500',
      'Welcome to MAO Chat.',
    ].join('\n');

    expect(looksLikeSrt(srt)).toBe(true);
    expect(looksLikeSrt('Just a regular sentence.')).toBe(false);

    const cues = parseSrtText(srt);
    expect(cues).toHaveLength(2);
    cues[0].translation = '你好世界。';
    cues[1].translation = '欢迎使用猫聊。';

    const bilingual = formatBilingualSrtText(cues, 'translation-first');
    expect(bilingual).toContain('1\n00:00:00,000 --> 00:00:02,100\n你好世界。\nHello world.');
    expect(bilingual).toContain('2\n00:00:02,100 --> 00:00:04,500\n欢迎使用猫聊。\nWelcome to MAO Chat.');

    const trOnly = formatBilingualSrtText(cues, 'translation-only');
    expect(trOnly).not.toContain('Hello world.');
    expect(trOnly).toContain('你好世界。');
  });
});
