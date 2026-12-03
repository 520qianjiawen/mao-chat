import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { createRequire } from 'module';
import path from 'path';

// CJS require() that shares the Node module cache with the module under test.
// Monkey-patching built-ins (child_process, readline) here is visible to any
// subsequent require('child_process') / require('readline') inside native-host-manager.js.
const req = createRequire(import.meta.url);

import { parseHandshake, resolvePython } from './native-host-manager.js';

describe('parseHandshake', () => {
  it('extracts the bound port from the handshake JSON line', () => {
    expect(parseHandshake('{"port": 51791}')).toBe(51791);
  });
  it('returns null for non-handshake lines', () => {
    expect(parseHandshake('loading model…')).toBeNull();
    expect(parseHandshake('{"type":"ready"}')).toBeNull();
  });
});

describe('resolvePython', () => {
  it('honors SOKUJI_SIDECAR_PYTHON when set', () => {
    const prev = process.env.SOKUJI_SIDECAR_PYTHON;
    process.env.SOKUJI_SIDECAR_PYTHON = '/custom/python';
    expect(resolvePython()).toBe('/custom/python');
    process.env.SOKUJI_SIDECAR_PYTHON = prev;
  });
});

// ---------------------------------------------------------------------------
// Timeout-path tests for NativeHostManager.start()
//
// Approach: monkey-patch child_process.spawn and readline.createInterface on
// the shared CJS module cache via createRequire().  The module under test also
// uses require(), so both sides see the same cached export objects.
//
// We also set SOKUJI_SIDECAR_PYTHON (skips venv path) and HF_HOME (skips
// electron.app.getPath()) so the real Electron runtime is not needed.
// ---------------------------------------------------------------------------
describe('NativeHostManager.start() handshake timeout', () => {
  const cp = req('child_process');
  const rl = req('readline');

  let killSpy;
  let origSpawn;
  let origCreateInterface;

  beforeEach(() => {
    vi.useFakeTimers();

    // Stub env vars so start() skips electron.app.getPath() (via HF_HOME ||)
    // and resolvePython() returns a fixed path.
    process.env.SOKUJI_SIDECAR_PYTHON = '/fake/python';
    process.env.HF_HOME = '/fake/hf-home';

    // Save originals.
    origSpawn = cp.spawn;
    origCreateInterface = rl.createInterface;

    // Build a fake child that never emits the handshake line.
    killSpy = vi.fn();
    const fakeChild = {
      stdout: { on: vi.fn() },
      stderr: { on: vi.fn() },
      on: vi.fn(),
      kill: killSpy,
    };

    // readline.createInterface returns a fake reader that stays silent.
    const fakeRl = { on: vi.fn(), off: vi.fn() };

    // Patch the shared CJS module cache objects.
    cp.spawn = vi.fn(() => fakeChild);
    rl.createInterface = vi.fn(() => fakeRl);
  });

  afterEach(() => {
    // Restore the originals before real-timers resume.
    cp.spawn = origSpawn;
    rl.createInterface = origCreateInterface;

    delete process.env.SOKUJI_SIDECAR_PYTHON;
    delete process.env.HF_HOME;

    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('rejects with timeout error, kills child, and clears _starting', async () => {
    // Import NativeHostManager here so it picks up the mocked spawn/readline.
    // (The module is already cached, so the class itself uses the same require()
    // cache objects that we patched above.)
    const { NativeHostManager } = await import('./native-host-manager.js');
    const manager = new NativeHostManager();

    // Call start() — no handshake will ever arrive → will timeout at the deadline.
    const p1 = manager.start();
    // Attach a catch immediately so Node does not report an unhandled rejection
    // while fake timers fire before the assertion below can add its own handler.
    const p1settled = p1.catch((e) => e);

    // Advance past the handshake deadline.
    const { HANDSHAKE_TIMEOUT_MS } = await import('./native-host-manager.js');
    await vi.advanceTimersByTimeAsync(HANDSHAKE_TIMEOUT_MS + 1);

    // 1. Promise rejects with the expected timeout message.
    const err = await p1settled;
    expect(err).toBeInstanceOf(Error);
    expect(err.message).toBe('native-host handshake timeout');

    // 2. The orphaned child process was killed.
    expect(killSpy).toHaveBeenCalledOnce();

    // 3. _starting is cleared → a second call must return a NEW promise,
    //    not the same stale rejected one (which would make retries impossible).
    const p2 = manager.start();
    expect(p2).not.toBe(p1);

    // Attach a catch handler BEFORE advancing timers to avoid an unhandled
    // rejection warning while the second timeout fires.
    const p2settled = p2.catch(() => {});
    await vi.advanceTimersByTimeAsync(HANDSHAKE_TIMEOUT_MS + 1);
    await p2settled;
  });

  it('first-boot budget: handshake deadline is at least 90s (cold bundle import)', async () => {
    // Level B field finding: the first boot after a bundle install (cold page
    // cache + first onnxruntime import + CUDA preload) exceeded 30s on NVMe.
    const { HANDSHAKE_TIMEOUT_MS } = await import('./native-host-manager.js');
    expect(HANDSHAKE_TIMEOUT_MS).toBeGreaterThanOrEqual(90000);
  });

  it('logs the handshake duration and launch source on success', async () => {
    const { NativeHostManager } = await import('./native-host-manager.js');
    const manager = new NativeHostManager();
    const logSpy = vi.spyOn(console, 'log').mockImplementation(() => {});
    const p = manager.start();
    // Feed the handshake line through the recorded readline 'line' handler.
    const fakeRl = rl.createInterface.mock.results[0].value;
    const onLine = fakeRl.on.mock.calls.find(([ev]) => ev === 'line')[1];
    onLine(JSON.stringify({ port: 12345 }));
    await expect(p).resolves.toEqual({ port: 12345 });
    expect(logSpy).toHaveBeenCalledWith(
      expect.stringMatching(/handshake in \d+ ms \(source: env, port 12345\)/));
  });

  it('rejects immediately (no watchdog wait) when the child exits pre-handshake', async () => {
    const { NativeHostManager } = await import('./native-host-manager.js');
    const manager = new NativeHostManager();
    const p = manager.start();
    const settled = p.catch((e) => e);
    // Fire the recorded 'exit' listener: the child crashed on boot.
    const fakeChild = cp.spawn.mock.results[0].value;
    const exitHandler = fakeChild.on.mock.calls.find(([ev]) => ev === 'exit')[1];
    exitHandler(1);
    const err = await settled;
    expect(err).toBeInstanceOf(Error);
    expect(err.message).toMatch(/exited before handshake/);
    // Cleared state → an immediate retry gets a fresh promise.
    expect(manager.start()).not.toBe(p);
  });
});

import { resolveSidecarLaunch } from './native-host-manager.js';

describe('resolveSidecarLaunch launch order', () => {
  const devCwd = '/repo/sidecar';
  const devVenv = '/repo/sidecar/.venv/bin/python';

  it('env override wins and keeps the dev cwd', () => {
    const l = resolveSidecarLaunch({
      platform: 'linux', envOverride: '/x/py', bundleRoot: '/u/sidecar/nvidia',
      devVenvPython: devVenv, devCwd, existsSync: () => true,
    });
    expect(l).toEqual({ python: '/x/py', cwd: devCwd, source: 'env' });
  });

  it('uses the installed bundle python when present (linux)', () => {
    const l = resolveSidecarLaunch({
      platform: 'linux', envOverride: undefined, bundleRoot: '/u/sidecar/nvidia',
      devVenvPython: devVenv, devCwd,
      existsSync: (p) => p === '/u/sidecar/nvidia/python/bin/python3',
    });
    expect(l.python).toBe('/u/sidecar/nvidia/python/bin/python3');
    expect(l.cwd).toBe('/u/sidecar/nvidia/app');
    expect(l.source).toBe('bundle');
  });

  it('uses the embedded macOS runtime before a downloaded bundle', () => {
    const l = resolveSidecarLaunch({
      platform: 'darwin', envOverride: undefined,
      embeddedRoot: '/Applications/MAO Chat.app/Contents/Resources/sidecar-runtime',
      bundleRoot: '/u/sidecar/mac', devVenvPython: devVenv, devCwd,
      existsSync: (p) => p.endsWith('/sidecar-runtime/python/bin/python3'),
    });
    expect(l).toEqual({
      python: '/Applications/MAO Chat.app/Contents/Resources/sidecar-runtime/python/bin/python3',
      cwd: '/Applications/MAO Chat.app/Contents/Resources/sidecar-runtime/app',
      source: 'embedded',
    });
  });

  it('windows bundle python is python/python.exe', () => {
    const l = resolveSidecarLaunch({
      platform: 'win32', envOverride: undefined, bundleRoot: 'C:\\u\\sidecar\\directml',
      devVenvPython: devVenv, devCwd, existsSync: () => true,
    });
    expect(l.python).toBe(path.win32.join('C:\\u\\sidecar\\directml', 'python', 'python.exe'));
    expect(l.cwd).toBe(path.win32.join('C:\\u\\sidecar\\directml', 'app'));
    expect(l.source).toBe('bundle');
  });

  it('falls back to the dev venv when no bundle is installed', () => {
    const l = resolveSidecarLaunch({
      platform: 'linux', envOverride: undefined, bundleRoot: '/u/sidecar/nvidia',
      devVenvPython: devVenv, devCwd, existsSync: () => false,
    });
    expect(l).toEqual({ python: devVenv, cwd: devCwd, source: 'venv' });
  });
});

describe('resolveSidecarLaunch strict version matching (spec S2)', () => {
  const base = {
    platform: 'linux', envOverride: undefined, bundleRoot: '/u/sidecar/linux-nvidia',
    devVenvPython: '/repo/sidecar/.venv/bin/python', devCwd: '/repo/sidecar',
    existsSync: () => true,
  };
  it('accepts the bundle when versions match', () => {
    const l = resolveSidecarLaunch({ ...base, requiredVersion: '0.1.0', readVersion: () => '0.1.0' });
    expect(l.source).toBe('bundle');
  });
  it('rejects a stale bundle and falls back to venv', () => {
    const l = resolveSidecarLaunch({ ...base, requiredVersion: '0.2.0', readVersion: () => '0.1.0' });
    expect(l.source).toBe('venv');
  });
  it('no requiredVersion keeps the old behavior (bundle accepted)', () => {
    const l = resolveSidecarLaunch({ ...base, requiredVersion: null, readVersion: () => '0.1.0' });
    expect(l.source).toBe('bundle');
  });
  it('env override bypasses the version gate entirely', () => {
    const l = resolveSidecarLaunch({
      ...base, envOverride: '/x/py', requiredVersion: '9.9.9', readVersion: () => '0.0.1',
    });
    expect(l.source).toBe('env');
  });
});

import os from 'os';
import fs from 'fs';
import {
  DEFAULT_HF_ENDPOINT,
  HF_MIRROR_ENDPOINT,
  readCustomModelDir,
  writeCustomModelDir,
  resolveModelCacheDir,
  normalizeHfEndpoint,
  readCustomHfEndpoint,
  writeCustomHfEndpoint,
  resolveHfEndpoint,
  writeRuntimeDiscovery,
  readRuntimeDiscovery,
  clearRuntimeDiscovery,
} from './native-host-manager.js';

describe('custom model cache directory config', () => {
  let tmpDir;

  beforeEach(() => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'mao-model-dir-'));
  });

  afterEach(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  it('defaults to userData/hf-cache when no config or env override exists', () => {
    expect(readCustomModelDir(tmpDir)).toBeNull();
    expect(resolveModelCacheDir({ envHfHome: '', userDataDir: tmpDir, customDir: null })).toEqual({
      dir: path.join(tmpDir, 'hf-cache'),
      defaultDir: path.join(tmpDir, 'hf-cache'),
      isCustom: false,
      envOverride: false,
    });
  });

  it('persists and reads back a custom external drive path, then clears on reset', () => {
    const extPath = '/Volumes/Damao/Large Models/mao-chat-hf-cache';
    writeCustomModelDir(tmpDir, extPath);
    expect(readCustomModelDir(tmpDir)).toBe(extPath);
    expect(resolveModelCacheDir({ envHfHome: '', userDataDir: tmpDir, customDir: readCustomModelDir(tmpDir) })).toEqual({
      dir: extPath,
      defaultDir: path.join(tmpDir, 'hf-cache'),
      isCustom: true,
      envOverride: false,
    });

    writeCustomModelDir(tmpDir, null);
    expect(readCustomModelDir(tmpDir)).toBeNull();
  });

  it('prioritizes explicit HF_HOME env override over custom config', () => {
    expect(resolveModelCacheDir({
      envHfHome: '/env/hf-home',
      userDataDir: tmpDir,
      customDir: '/Volumes/Damao/Large Models',
    })).toEqual({
      dir: '/env/hf-home',
      defaultDir: path.join(tmpDir, 'hf-cache'),
      isCustom: false,
      envOverride: true,
    });
  });
});

describe('custom model download mirror config (HF_ENDPOINT)', () => {
  let tmpDir;

  beforeEach(() => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'mao-model-mirror-'));
  });

  afterEach(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  it('defaults to official huggingface.co when unset', () => {
    expect(readCustomHfEndpoint(tmpDir)).toBeNull();
    expect(resolveHfEndpoint({ envHfEndpoint: '', customEndpoint: null })).toEqual({
      endpoint: DEFAULT_HF_ENDPOINT,
      preset: 'official',
      isCustom: false,
      envOverride: false,
    });
  });

  it('persists HF-Mirror preset and custom URL while preserving modelCacheDir', () => {
    writeCustomModelDir(tmpDir, '/Volumes/Damao/hf-cache');
    writeCustomHfEndpoint(tmpDir, 'https://hf-mirror.com/');
    expect(readCustomHfEndpoint(tmpDir)).toBe(HF_MIRROR_ENDPOINT);
    expect(readCustomModelDir(tmpDir)).toBe('/Volumes/Damao/hf-cache');
    expect(resolveHfEndpoint({ envHfEndpoint: '', customEndpoint: readCustomHfEndpoint(tmpDir) })).toEqual({
      endpoint: HF_MIRROR_ENDPOINT,
      preset: 'hf-mirror',
      isCustom: true,
      envOverride: false,
    });

    writeCustomHfEndpoint(tmpDir, 'https://mirror.example.com/hf/');
    expect(readCustomHfEndpoint(tmpDir)).toBe('https://mirror.example.com/hf');
    expect(resolveHfEndpoint({ envHfEndpoint: '', customEndpoint: readCustomHfEndpoint(tmpDir) })).toEqual({
      endpoint: 'https://mirror.example.com/hf',
      preset: 'custom',
      isCustom: true,
      envOverride: false,
    });

    // Resetting to official or empty clears hfEndpoint without touching modelCacheDir
    writeCustomHfEndpoint(tmpDir, DEFAULT_HF_ENDPOINT);
    expect(readCustomHfEndpoint(tmpDir)).toBeNull();
    expect(readCustomModelDir(tmpDir)).toBe('/Volumes/Damao/hf-cache');
  });

  it('rejects malformed or non-http mirror URLs', () => {
    expect(() => normalizeHfEndpoint('not-a-url')).toThrow(/Invalid mirror URL/);
    expect(() => normalizeHfEndpoint('ftp://mirror.example.com')).toThrow(/Invalid mirror URL/);
  });

  it('prioritizes HF_ENDPOINT env override over custom config', () => {
    expect(resolveHfEndpoint({
      envHfEndpoint: 'https://hf-mirror.com/',
      customEndpoint: 'https://mirror.example.com',
    })).toEqual({
      endpoint: HF_MIRROR_ENDPOINT,
      preset: 'hf-mirror',
      isCustom: false,
      envOverride: true,
    });
  });
});

describe('runtime.json port discovery', () => {
  let tmpDir;

  beforeEach(() => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'mao-runtime-disc-'));
  });

  afterEach(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  it('writes, reads, and clears discovery only when pid matches', () => {
    expect(readRuntimeDiscovery(tmpDir)).toBeNull();
    writeRuntimeDiscovery(tmpDir, { port: 54321, pid: 1001, source: 'embedded' });
    const info = readRuntimeDiscovery(tmpDir);
    expect(info?.port).toBe(54321);
    expect(info?.pid).toBe(1001);
    expect(info?.source).toBe('embedded');

    // Mismatched PID must not delete a newer runtime's discovery file
    clearRuntimeDiscovery(tmpDir, 9999);
    expect(readRuntimeDiscovery(tmpDir)?.port).toBe(54321);

    // Matching PID cleans it up
    clearRuntimeDiscovery(tmpDir, 1001);
    expect(readRuntimeDiscovery(tmpDir)).toBeNull();
  });
});
