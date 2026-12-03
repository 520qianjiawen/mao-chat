import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRequire } from 'node:module';
import { EventEmitter } from 'node:events';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const nodeRequire = createRequire(import.meta.url);
const electronPath = nodeRequire.resolve('electron');
const electronUpdaterPath = nodeRequire.resolve('electron-updater');
const updateManagerPath = nodeRequire.resolve('./update-manager.js');
const childProcess = nodeRequire('child_process');
const https = nodeRequire('https');

describe('electron/update-manager.js', () => {
  let fakeApp;
  let fakeShell;
  let ipcHandlers;
  let fakeAutoUpdater;
  let fakeWindow;
  let mod;
  let tempDirs = [];
  let origExecFile;
  let origSpawn;
  let origHttpsGet;
  let origPlatform;

  function makeTempDir(prefix = 'mao-upd-test-') {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
    tempDirs.push(dir);
    return dir;
  }

  beforeEach(() => {
    ipcHandlers = new Map();
    fakeAutoUpdater = Object.assign(new EventEmitter(), {
      autoDownload: true,
      autoInstallOnAppQuit: true,
      fullChangelog: false,
      setFeedURL: vi.fn(),
      downloadUpdate: vi.fn(),
      quitAndInstall: vi.fn(),
      checkForUpdates: vi.fn().mockResolvedValue(null),
    });

    const tmpRoot = makeTempDir('mao-upd-tmp-');
    fakeApp = {
      isPackaged: true,
      getVersion: vi.fn(() => '1.0.59'),
      getPath: vi.fn(() => tmpRoot),
      quit: vi.fn(),
    };
    fakeShell = {
      openPath: vi.fn().mockResolvedValue(''),
    };
    fakeWindow = {
      isDestroyed: vi.fn(() => false),
      webContents: { send: vi.fn() },
    };

    nodeRequire.cache[electronPath] = {
      id: electronPath,
      filename: electronPath,
      loaded: true,
      exports: {
        app: fakeApp,
        ipcMain: {
          handle: vi.fn((ch, fn) => ipcHandlers.set(ch, fn)),
        },
        shell: fakeShell,
      },
    };

    nodeRequire.cache[electronUpdaterPath] = {
      id: electronUpdaterPath,
      filename: electronUpdaterPath,
      loaded: true,
      exports: { autoUpdater: fakeAutoUpdater },
    };

    delete nodeRequire.cache[updateManagerPath];
    mod = nodeRequire(updateManagerPath);

    origExecFile = childProcess.execFile;
    origSpawn = childProcess.spawn;
    origHttpsGet = https.get;
    origPlatform = process.platform;
  });

  afterEach(() => {
    childProcess.execFile = origExecFile;
    childProcess.spawn = origSpawn;
    https.get = origHttpsGet;
    Object.defineProperty(process, 'platform', { value: origPlatform, configurable: true });
    delete nodeRequire.cache[updateManagerPath];
    delete nodeRequire.cache[electronPath];
    delete nodeRequire.cache[electronUpdaterPath];
    vi.restoreAllMocks();
    for (const dir of tempDirs.splice(0)) {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('shellQuote escapes spaces and single quotes safely', () => {
    expect(mod.shellQuote("/Applications/MAO's Chat.app")).toBe("'/Applications/MAO'\\''s Chat.app'");
  });

  it('findAppBundleInDir prefers MAO Chat.app and falls back to first .app directory', () => {
    const dirA = makeTempDir();
    fs.mkdirSync(path.join(dirA, 'Other.app'));
    fs.mkdirSync(path.join(dirA, 'MAO Chat.app'));
    expect(mod.findAppBundleInDir(dirA)).toBe(path.join(dirA, 'MAO Chat.app'));

    const dirB = makeTempDir();
    fs.mkdirSync(path.join(dirB, 'Custom.app'));
    expect(mod.findAppBundleInDir(dirB)).toBe(path.join(dirB, 'Custom.app'));
  });

  it('buildMacSwapScript swaps staging into target, relaunches via open -n -a, and executes cleanly', () => {
    const sandbox = makeTempDir('mao-swap-');
    const targetApp = path.join(sandbox, 'MAO Chat.app');
    const stagingApp = path.join(sandbox, '.MAO Chat.app.staging.1');
    const backupApp = path.join(sandbox, '.MAO Chat.app.backup.1');
    const dmgPath = path.join(sandbox, 'update.dmg');
    const logPath = path.join(sandbox, 'updater.log');
    const fakeBin = path.join(sandbox, 'bin');
    const openMarker = path.join(sandbox, 'opened.txt');

    fs.mkdirSync(path.join(targetApp, 'Contents'), { recursive: true });
    fs.writeFileSync(path.join(targetApp, 'Contents', 'version.txt'), '1.0.58');
    fs.mkdirSync(path.join(stagingApp, 'Contents'), { recursive: true });
    fs.writeFileSync(path.join(stagingApp, 'Contents', 'version.txt'), '1.0.60');
    fs.writeFileSync(dmgPath, 'dummy dmg');
    fs.mkdirSync(fakeBin);
    fs.writeFileSync(
      path.join(fakeBin, 'open'),
      `#!/bin/bash\nprintf '%s\\n' "$*" > ${mod.shellQuote(openMarker)}\n`,
      { mode: 0o755 },
    );

    const script = mod.buildMacSwapScript({
      currentPid: 999999,
      targetAppPath: targetApp,
      stagingAppPath: stagingApp,
      backupAppPath: backupApp,
      dmgPath,
      logPath,
    });
    const scriptPath = path.join(sandbox, 'swap.sh');
    fs.writeFileSync(scriptPath, script, { mode: 0o755 });

    const { execFileSync } = origExecFile ? { execFileSync: nodeRequire('child_process').execFileSync } : {};
    execFileSync('/bin/bash', [scriptPath], {
      env: { ...process.env, PATH: `${fakeBin}:${process.env.PATH}` },
    });

    expect(fs.readFileSync(path.join(targetApp, 'Contents', 'version.txt'), 'utf8')).toBe('1.0.60');
    expect(fs.existsSync(stagingApp)).toBe(false);
    expect(fs.existsSync(backupApp)).toBe(false);
    expect(fs.existsSync(dmgPath)).toBe(false);
    expect(fs.existsSync(scriptPath)).toBe(false);
    expect(fs.readFileSync(openMarker, 'utf8').trim()).toBe(`-n -a ${targetApp}`);
  });

  it('_installMacUpdate pre-stages DMG with -noverify -private before app.quit()', async () => {
    Object.defineProperty(process, 'platform', { value: 'darwin', configurable: true });
    const appDir = makeTempDir('mao-apps-');
    const targetApp = path.join(appDir, 'MAO Chat.app');
    fs.mkdirSync(path.join(targetApp, 'Contents', 'MacOS'), { recursive: true });
    const fakeExec = path.join(targetApp, 'Contents', 'MacOS', 'MAO Chat');
    fs.writeFileSync(fakeExec, '');

    const origExecPath = process.execPath;
    Object.defineProperty(process, 'execPath', { value: fakeExec, configurable: true });

    const dmgPath = path.join(makeTempDir('mao-dmg-'), 'MAO-Chat-1.0.60-arm64.dmg');
    fs.writeFileSync(dmgPath, 'fake dmg');

    const calls = [];
    childProcess.execFile = vi.fn((cmd, args, opts, cb) => {
      const callback = typeof opts === 'function' ? opts : cb;
      calls.push({ cmd, args });
      if (cmd === 'hdiutil' && args[0] === 'attach') {
        const mntIdx = args.indexOf('-mountpoint');
        const mntDir = args[mntIdx + 1];
        fs.mkdirSync(path.join(mntDir, 'MAO Chat.app', 'Contents'), { recursive: true });
      }
      if (cmd === 'ditto') {
        fs.mkdirSync(path.join(args[1], 'Contents'), { recursive: true });
      }
      callback(null, '', '');
    });

    const spawnCalls = [];
    childProcess.spawn = vi.fn((cmd, args, opts) => {
      spawnCalls.push({ cmd, args, opts });
      return { unref: vi.fn() };
    });

    try {
      vi.useFakeTimers();
      const mgr = new mod.UpdateManager(fakeWindow);
      mgr.downloadPath = dmgPath;

      await mgr._installMacUpdate();

      expect(calls.map((c) => c.cmd)).toEqual(['hdiutil', 'ditto', 'xattr', 'hdiutil']);
      expect(calls[0].args).toContain('-noverify');
      expect(calls[0].args).toContain('-private');
      expect(calls[3].args[0]).toBe('detach');

      expect(spawnCalls).toHaveLength(1);
      expect(spawnCalls[0].cmd).toBe('/bin/bash');
      expect(spawnCalls[0].opts).toEqual({ detached: true, stdio: 'ignore' });

      const writtenScript = fs.readFileSync(spawnCalls[0].args[0], 'utf8');
      expect(writtenScript).toContain("trap '' HUP");
      expect(writtenScript).toContain('.MAO Chat.app.staging.');
      expect(writtenScript).toContain('open -n -a "$TARGET_APP"');

      expect(fakeApp.quit).not.toHaveBeenCalled();
      vi.advanceTimersByTime(100);
      expect(fakeApp.quit).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
      Object.defineProperty(process, 'execPath', { value: origExecPath, configurable: true });
    }
  });

  it('_installMacUpdate falls back to shell.openPath when hdiutil attach fails', async () => {
    Object.defineProperty(process, 'platform', { value: 'darwin', configurable: true });
    const appDir = makeTempDir('mao-apps-fail-');
    const targetApp = path.join(appDir, 'MAO Chat.app');
    fs.mkdirSync(path.join(targetApp, 'Contents', 'MacOS'), { recursive: true });
    const fakeExec = path.join(targetApp, 'Contents', 'MacOS', 'MAO Chat');
    fs.writeFileSync(fakeExec, '');

    const origExecPath = process.execPath;
    Object.defineProperty(process, 'execPath', { value: fakeExec, configurable: true });

    const dmgPath = path.join(makeTempDir('mao-dmg-fail-'), 'MAO-Chat-1.0.60-arm64.dmg');
    fs.writeFileSync(dmgPath, 'corrupt dmg');

    childProcess.execFile = vi.fn((cmd, args, opts, cb) => {
      const callback = typeof opts === 'function' ? opts : cb;
      callback(new Error('attach failed'), '', 'corrupt image');
    });

    try {
      const mgr = new mod.UpdateManager(fakeWindow);
      mgr.downloadPath = dmgPath;
      mgr._isInstalling = true;

      await mgr._installMacUpdate();

      expect(fakeShell.openPath).toHaveBeenCalledWith(dmgPath);
      expect(mgr._isInstalling).toBe(false);
    } finally {
      Object.defineProperty(process, 'execPath', { value: origExecPath, configurable: true });
    }
  });

  it('_downloadUpdate rejects and removes DMG when sha256 does not match', async () => {
    const payload = Buffer.from('dmg-content-for-hash-test');
    https.get = vi.fn((_url, cb) => {
      const res = new EventEmitter();
      res.statusCode = 200;
      res.headers = { 'content-length': String(payload.length) };
      res.pipe = (dest) => {
        res.on('data', (chunk) => dest.write(chunk));
        res.on('end', () => dest.end());
      };
      res.resume = vi.fn();
      process.nextTick(() => {
        cb(res);
        res.emit('data', payload);
        res.emit('end');
      });
      return { on: vi.fn(), setTimeout: vi.fn() };
    });

    const mgr = new mod.UpdateManager(fakeWindow);
    mgr._updateInfo = {
      version: '1.0.60',
      url: 'https://software.asg.li/mao-chat/MAO-Chat-1.0.60-arm64.dmg',
      sha256: '0'.repeat(64),
    };

    await expect(mgr._downloadUpdate()).rejects.toThrow('SHA-256');
    expect(mgr.downloadPath).toBeNull();
  });

  it('_downloadUpdate succeeds when sha256 matches', async () => {
    Object.defineProperty(process, 'platform', { value: 'linux', configurable: true });
    const payload = Buffer.from('valid-dmg-binary-bytes');
    const expectedHash = crypto.createHash('sha256').update(payload).digest('hex');

    https.get = vi.fn((_url, cb) => {
      const res = new EventEmitter();
      res.statusCode = 200;
      res.headers = { 'content-length': String(payload.length) };
      res.pipe = (dest) => {
        res.on('data', (chunk) => dest.write(chunk));
        res.on('end', () => dest.end());
      };
      res.resume = vi.fn();
      process.nextTick(() => {
        cb(res);
        res.emit('data', payload);
        res.emit('end');
      });
      return { on: vi.fn(), setTimeout: vi.fn() };
    });

    const mgr = new mod.UpdateManager(fakeWindow);
    mgr._updateInfo = {
      version: '1.0.60',
      url: 'https://software.asg.li/mao-chat/MAO-Chat-1.0.60-arm64.dmg',
      sha256: expectedHash,
    };

    await expect(mgr._downloadUpdate()).resolves.toBeUndefined();
    expect(mgr.downloadPath).toBeTruthy();
    expect(fs.existsSync(mgr.downloadPath)).toBe(true);
  });

  it('cleanupStaleUpdateArtifacts removes leftover staging/backup bundles and updater scripts', () => {
    const dir = makeTempDir('mao-clean-');
    const tempDir = makeTempDir('mao-clean-tmp-');
    const targetApp = path.join(dir, 'MAO Chat.app');
    const staleStaging = path.join(dir, '.MAO Chat.app.staging.123');
    const staleBackup = path.join(dir, '.MAO Chat.app.backup.123');
    const staleScript = path.join(tempDir, 'mao_updater_123.sh');
    const unrelated = path.join(dir, 'Other.app');

    fs.mkdirSync(targetApp);
    fs.mkdirSync(staleStaging);
    fs.mkdirSync(staleBackup);
    fs.mkdirSync(unrelated);
    fs.writeFileSync(staleScript, '#!/bin/bash');

    mod.cleanupStaleUpdateArtifacts(targetApp, tempDir);

    expect(fs.existsSync(targetApp)).toBe(true);
    expect(fs.existsSync(unrelated)).toBe(true);
    expect(fs.existsSync(staleStaging)).toBe(false);
    expect(fs.existsSync(staleBackup)).toBe(false);
    expect(fs.existsSync(staleScript)).toBe(false);
  });
});
