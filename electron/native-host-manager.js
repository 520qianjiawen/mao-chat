const path = require('path');
const fs = require('fs');

// Handshake watchdog budget. Field-measured (first real bundle install): the
// handshake itself is trivially fast (~0.2s hot AND cold — the sidecar binds
// its port before any heavy import), but the boot that immediately follows a
// bundle install competes with the writeback of the freshly extracted ~5 GB
// tree — the disk is saturated flushing dirty pages and even that 0.2s of
// reads blew a 30s deadline on NVMe. 90s covers the writeback window on slower
// disks too. Genuine crashes don't wait for this: a pre-handshake child exit
// rejects immediately (see start()).
const HANDSHAKE_TIMEOUT_MS = 90000;

function resolvePython() {
  if (process.env.SOKUJI_SIDECAR_PYTHON) return process.env.SOKUJI_SIDECAR_PYTHON;
  const venv = path.join(__dirname, '..', 'sidecar', '.venv');
  return process.platform === 'win32'
    ? path.join(venv, 'Scripts', 'python.exe')
    : path.join(venv, 'bin', 'python');
}

// Launch order for the sidecar interpreter (spec D10):
//   1. SOKUJI_SIDECAR_PYTHON env override (developer / manual testing)
//   2. installed self-contained bundle under userData/sidecar/<sku>
//   3. dev venv fallback (repo checkout - current behavior)
// Pure + injectable (platform / existsSync) so it is unit-testable off-Electron.
function resolveSidecarLaunch({ platform, envOverride, embeddedRoot, bundleRoot, requiredVersion, readVersion, devVenvPython, devCwd, existsSync }) {
  if (envOverride) return { python: envOverride, cwd: devCwd, source: 'env' };
  if (embeddedRoot) {
    const embeddedPython = path.posix.join(embeddedRoot, 'python', 'bin', 'python3');
    if (existsSync(embeddedPython)) {
      return { python: embeddedPython, cwd: path.posix.join(embeddedRoot, 'app'), source: 'embedded' };
    }
  }
  if (bundleRoot) {
    const platformPath = platform === 'win32' ? path.win32 : path.posix;
    const bundlePython = platform === 'win32'
      ? platformPath.join(bundleRoot, 'python', 'python.exe')
      : platformPath.join(bundleRoot, 'python', 'bin', 'python3');
    if (existsSync(bundlePython)) {
      // Strict matching (spec S2): an installed bundle is only usable when its
      // version equals the app's sidecarVersion. A stale bundle falls through to
      // the venv path — which does not exist in packaged apps, so the start
      // fails and the UI shows "engine update required" instead of silently
      // running an untested app x sidecar combination.
      const installed = readVersion ? readVersion(bundleRoot) : null;
      if (!requiredVersion || installed === requiredVersion) {
        return { python: bundlePython, cwd: platformPath.join(bundleRoot, 'app'), source: 'bundle' };
      }
    }
  }
  return { python: devVenvPython, cwd: devCwd, source: 'venv' };
}

function parseHandshake(line) {
  try {
    const obj = JSON.parse(line);
    return typeof obj.port === 'number' ? obj.port : null;
  } catch {
    return null;
  }
}

const MODEL_DIR_CONFIG_FILE = 'native-host-config.json';
const RUNTIME_DISCOVERY_FILE = 'runtime.json';
const DEFAULT_HF_ENDPOINT = 'https://huggingface.co';
const HF_MIRROR_ENDPOINT = 'https://hf-mirror.com';

function writeRuntimeDiscovery(userDataDir, info) {
  if (!userDataDir || !info || typeof info.port !== 'number') return;
  try {
    const filePath = path.join(userDataDir, RUNTIME_DISCOVERY_FILE);
    const payload = {
      port: info.port,
      pid: info.pid ?? null,
      source: info.source ?? null,
      updatedAt: new Date().toISOString(),
    };
    fs.mkdirSync(userDataDir, { recursive: true });
    fs.writeFileSync(filePath, JSON.stringify(payload, null, 2), 'utf8');
  } catch {
    // Best-effort discovery file — never block sidecar startup.
  }
}

function readRuntimeDiscovery(userDataDir) {
  if (!userDataDir) return null;
  try {
    const filePath = path.join(userDataDir, RUNTIME_DISCOVERY_FILE);
    const parsed = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    if (parsed && typeof parsed.port === 'number' && parsed.port > 0) {
      return parsed;
    }
  } catch {
    // Missing or invalid discovery file.
  }
  return null;
}

function clearRuntimeDiscovery(userDataDir, expectedPid) {
  if (!userDataDir) return;
  try {
    const filePath = path.join(userDataDir, RUNTIME_DISCOVERY_FILE);
    if (expectedPid != null) {
      const current = readRuntimeDiscovery(userDataDir);
      if (current && current.pid != null && current.pid !== expectedPid) return;
    }
    fs.rmSync(filePath, { force: true });
  } catch {
    // Best-effort cleanup.
  }
}

function readNativeHostConfig(userDataDir) {
  if (!userDataDir) return {};
  try {
    const cfgPath = path.join(userDataDir, MODEL_DIR_CONFIG_FILE);
    const parsed = JSON.parse(fs.readFileSync(cfgPath, 'utf8'));
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
  } catch {
    // Missing or malformed config falls back to defaults.
  }
  return {};
}

function writeNativeHostConfig(userDataDir, mutator) {
  const cfgPath = path.join(userDataDir, MODEL_DIR_CONFIG_FILE);
  const existing = readNativeHostConfig(userDataDir);
  mutator(existing);
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(cfgPath, JSON.stringify(existing, null, 2), 'utf8');
}

function readCustomModelDir(userDataDir) {
  const raw = readNativeHostConfig(userDataDir);
  if (typeof raw.modelCacheDir === 'string') {
    const trimmed = raw.modelCacheDir.trim();
    return trimmed || null;
  }
  return null;
}

function writeCustomModelDir(userDataDir, dirPath) {
  const trimmed = typeof dirPath === 'string' ? dirPath.trim() : '';
  writeNativeHostConfig(userDataDir, (existing) => {
    if (trimmed) {
      existing.modelCacheDir = trimmed;
    } else {
      delete existing.modelCacheDir;
    }
  });
}

function normalizeHfEndpoint(raw) {
  if (raw == null) return '';
  const trimmed = String(raw).trim().replace(/\/+$/, '');
  if (!trimmed) return '';
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error('Invalid mirror URL (must start with http:// or https://)');
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('Invalid mirror URL (must start with http:// or https://)');
  }
  const normalized = trimmed;
  if (normalized.toLowerCase() === DEFAULT_HF_ENDPOINT) return '';
  return normalized;
}

function readCustomHfEndpoint(userDataDir) {
  const raw = readNativeHostConfig(userDataDir);
  if (typeof raw.hfEndpoint === 'string') {
    try {
      return normalizeHfEndpoint(raw.hfEndpoint) || null;
    } catch {
      return null;
    }
  }
  return null;
}

function writeCustomHfEndpoint(userDataDir, endpoint) {
  const normalized = normalizeHfEndpoint(endpoint);
  writeNativeHostConfig(userDataDir, (existing) => {
    if (normalized) {
      existing.hfEndpoint = normalized;
    } else {
      delete existing.hfEndpoint;
    }
  });
  return normalized;
}

function classifyHfEndpointPreset(endpoint) {
  const lower = (endpoint || '').trim().replace(/\/+$/, '').toLowerCase();
  if (!lower || lower === DEFAULT_HF_ENDPOINT) return 'official';
  if (lower === HF_MIRROR_ENDPOINT) return 'hf-mirror';
  return 'custom';
}

function resolveHfEndpoint({ envHfEndpoint, customEndpoint }) {
  const envTrimmed = typeof envHfEndpoint === 'string' ? envHfEndpoint.trim().replace(/\/+$/, '') : '';
  if (envTrimmed) {
    return {
      endpoint: envTrimmed,
      preset: classifyHfEndpointPreset(envTrimmed),
      isCustom: false,
      envOverride: true,
    };
  }
  const customTrimmed = typeof customEndpoint === 'string' ? customEndpoint.trim().replace(/\/+$/, '') : '';
  if (customTrimmed && customTrimmed.toLowerCase() !== DEFAULT_HF_ENDPOINT) {
    return {
      endpoint: customTrimmed,
      preset: classifyHfEndpointPreset(customTrimmed),
      isCustom: true,
      envOverride: false,
    };
  }
  return {
    endpoint: DEFAULT_HF_ENDPOINT,
    preset: 'official',
    isCustom: false,
    envOverride: false,
  };
}

function resolveModelCacheDir({ envHfHome, userDataDir, customDir }) {
  const defaultDir = userDataDir ? path.join(userDataDir, 'hf-cache') : '';
  const envTrimmed = typeof envHfHome === 'string' ? envHfHome.trim() : '';
  if (envTrimmed) {
    return { dir: envTrimmed, defaultDir, isCustom: false, envOverride: true };
  }
  const customTrimmed = typeof customDir === 'string' ? customDir.trim() : '';
  if (customTrimmed) {
    return { dir: customTrimmed, defaultDir, isCustom: true, envOverride: false };
  }
  return { dir: defaultDir, defaultDir, isCustom: false, envOverride: false };
}

class NativeHostManager {
  constructor() {
    this.proc = null;
    this.port = null;
    this._starting = null;
  }

  start() {
    if (this.port) return Promise.resolve({ port: this.port });
    if (this._starting) return this._starting;
    this._starting = new Promise((resolve, reject) => {
      const { spawn } = require('child_process');
      const readline = require('readline');
      const { app } = require('electron');
      // Respect a pre-set HF_HOME (e.g. populated by sidecar/setup.sh) so manual
      // testing reuses the same model cache; otherwise honor a user-configured
      // custom model directory (e.g. external drive) or fall back to userData.
      const userDataDir = process.env.SOKUJI_USERDATA || (app ? app.getPath('userData') : '');
      let hfHome = process.env.HF_HOME;
      if (!hfHome) {
        hfHome = resolveModelCacheDir({
          envHfHome: process.env.HF_HOME,
          userDataDir,
          customDir: readCustomModelDir(userDataDir),
        }).dir;
      }
      try { fs.mkdirSync(hfHome, { recursive: true }); } catch (_) {}
      const hfMirrorInfo = resolveHfEndpoint({
        envHfEndpoint: process.env.HF_ENDPOINT,
        customEndpoint: readCustomHfEndpoint(userDataDir),
      });
      // Large optional runtimes (Japanese UniDic / pyopenjtalk) download here —
      // never into the read-only app bundle site-packages.
      const extrasDir = process.env.SOKUJI_EXTRAS_DIR
        || (app ? path.join(app.getPath('userData'), 'sidecar-extras') : '');
      const envOverride = process.env.SOKUJI_SIDECAR_PYTHON;
      // Skip SKU detection / userData resolution entirely when an explicit
      // override is set: resolveSidecarLaunch ignores bundleRoot in that case
      // anyway, and this keeps start() usable without a live Electron `app`
      // (dev/manual testing, unit tests) - mirrors the HF_HOME short-circuit above.
      let bundleRoot = null;
      let embeddedRoot = null;
      if (!envOverride) {
        const { detectSku, probeNvidia, bundleRootFor } = require('./sidecar-sku');
        const sku = detectSku(process.platform, { hasNvidia: probeNvidia(), arch: process.arch });
        // sku is null on unsupported hardware (e.g. Intel mac) — no bundle to
        // resolve; fall through to the dev-venv launch path below.
        if (sku !== null) {
          const userData = process.env.SOKUJI_USERDATA || app.getPath('userData');
          bundleRoot = bundleRootFor(userData, sku);
        }
        if (app.isPackaged && process.platform === 'darwin') {
          embeddedRoot = path.join(process.resourcesPath, 'sidecar-runtime');
        }
      }
      let requiredVersion = null;
      if (!envOverride) {
        try { requiredVersion = require('./sidecar-bundle').requiredSidecarVersion(); }
        catch { /* tree without the field — no version gate */ }
      }
      const launch = resolveSidecarLaunch({
        platform: process.platform,
        envOverride,
        embeddedRoot,
        bundleRoot,
        requiredVersion,
        readVersion: (root) => {
          try { return JSON.parse(fs.readFileSync(path.join(root, 'bundle.json'), 'utf8')).version ?? null; }
          catch { return null; }
        },
        devVenvPython: resolvePython(),
        devCwd: path.join(__dirname, '..', 'sidecar'),
        existsSync: fs.existsSync,
      });
      // No CUDA/cuDNN LD_LIBRARY_PATH surgery: the sidecar pins them in-process
      // via onnxruntime.preload_dlls() at startup (spec D8).
      const env = { ...process.env, HF_HOME: hfHome, SOKUJI_EXTRAS_DIR: extrasDir };
      if (hfMirrorInfo.endpoint && hfMirrorInfo.endpoint !== DEFAULT_HF_ENDPOINT) {
        env.HF_ENDPOINT = hfMirrorInfo.endpoint;
        // Mirrors proxy standard HF HTTP/LFS endpoints rather than Xet CAS; disable
        // Xet on non-official mirrors unless the user explicitly configured it.
        if (!env.HF_HUB_DISABLE_XET) env.HF_HUB_DISABLE_XET = '1';
      } else if (!process.env.HF_ENDPOINT) {
        delete env.HF_ENDPOINT;
      }
      if (launch.source === 'embedded') env.MAO_CHAT_LIVE_CAPTIONS_RUNTIME = '1';

      // If packaged sidecar code exists in app resources, prioritize it so catalog & fixes update with app releases
      const packagedSidecar = process.resourcesPath ? path.join(process.resourcesPath, 'sidecar') : null;
      if (packagedSidecar && fs.existsSync(packagedSidecar)) {
        env.PYTHONPATH = packagedSidecar + (env.PYTHONPATH ? path.delimiter + env.PYTHONPATH : '');
        try {
          const srcPkg = path.join(packagedSidecar, 'sokuji_sidecar');
          const destPkg = path.join(launch.cwd, 'sokuji_sidecar');
          if (fs.existsSync(srcPkg) && fs.existsSync(launch.cwd) && srcPkg !== destPkg) {
            fs.cpSync(srcPkg, destPkg, { recursive: true });
          }
        } catch (_) {}
      }
      const spawnedAt = Date.now();
      const sidecarModule = launch.source === 'embedded'
        ? 'sokuji_sidecar.live_caption_main'
        : 'sokuji_sidecar';
      const child = spawn(launch.python, ['-m', sidecarModule], {
        cwd: launch.cwd, env,
      });
      this.proc = child;
      this._userDataDir = userDataDir;
      const rl = readline.createInterface({ input: child.stdout });
      const onLine = (line) => {
        const port = parseHandshake(line);
        if (port) {
          // Duration in the log = the field observability for "engine starts
          // slowly" reports (normal ~0.2s; post-install writeback can stretch it).
          console.log(`[MAO Chat] [native-host] handshake in ${Date.now() - spawnedAt} ms (source: ${launch.source}, port ${port})`);
          this.port = port;
          writeRuntimeDiscovery(userDataDir, { port, pid: child.pid, source: launch.source });
          rl.off('line', onLine);
          resolve({ port });
        }
      };
      rl.on('line', onLine);
      child.stderr.on('data', (d) => console.error('[MAO Chat] [native-host]', d.toString().trim()));
      child.on('exit', (code) => {
        console.warn('[MAO Chat] [native-host] exited', code);
        clearRuntimeDiscovery(userDataDir, child.pid);
        const preHandshake = !this.port;
        this.proc = null; this.port = null; this._starting = null;
        // A crash before the handshake must fail fast — without this the
        // start() promise would sit pending until the watchdog below fires.
        if (preHandshake) reject(new Error(`native-host exited before handshake (code ${code})`));
      });
      child.on('error', (err) => { this._starting = null; reject(err); });
      setTimeout(() => {
        if (!this.port) {
          try { child.kill(); } catch (_) {}
          this.proc = null;
          this.port = null;
          this._starting = null;
          reject(new Error('native-host handshake timeout'));
        }
      }, HANDSHAKE_TIMEOUT_MS);
    });
    return this._starting;
  }

  stop() {
    const pid = this.proc ? this.proc.pid : null;
    if (this.proc) { try { this.proc.kill(); } catch (_) {} }
    if (this._userDataDir) clearRuntimeDiscovery(this._userDataDir, pid);
    this.proc = null; this.port = null; this._starting = null;
  }

  status() { return { running: !!this.proc, port: this.port }; }

  _getModelDirInfo() {
    const { app } = require('electron');
    const userDataDir = process.env.SOKUJI_USERDATA || app.getPath('userData');
    return resolveModelCacheDir({
      envHfHome: process.env.HF_HOME,
      userDataDir,
      customDir: readCustomModelDir(userDataDir),
    });
  }

  _getModelMirrorInfo() {
    const { app } = require('electron');
    const userDataDir = process.env.SOKUJI_USERDATA || app.getPath('userData');
    return resolveHfEndpoint({
      envHfEndpoint: process.env.HF_ENDPOINT,
      customEndpoint: readCustomHfEndpoint(userDataDir),
    });
  }

  registerIpc(ipcMain, getMainWindow) {
    ipcMain.handle('native-host:start', async () => {
      try { return { ok: true, ...(await this.start()) }; }
      catch (e) { return { ok: false, error: e.message }; }
    });
    ipcMain.handle('native-host:stop', () => { this.stop(); return { ok: true }; });
    ipcMain.handle('native-host:status', () => ({ ok: true, ...this.status() }));
    ipcMain.handle('native-host:get-model-dir', () => {
      try { return { ok: true, ...this._getModelDirInfo() }; }
      catch (e) { return { ok: false, error: e.message }; }
    });
    ipcMain.handle('native-host:select-model-dir', async () => {
      try {
        const { app, dialog } = require('electron');
        const current = this._getModelDirInfo();
        if (current.envOverride) {
          return { ok: false, error: 'HF_HOME environment variable is overriding the model directory' };
        }
        const parentWin = typeof getMainWindow === 'function' ? getMainWindow() : undefined;
        const res = await dialog.showOpenDialog(parentWin && !parentWin.isDestroyed() ? parentWin : undefined, {
          title: '选择模型存放文件夹',
          defaultPath: current.dir || undefined,
          properties: ['openDirectory', 'createDirectory'],
        });
        if (res.canceled || !res.filePaths || res.filePaths.length === 0) {
          return { ok: false, canceled: true };
        }
        const selected = res.filePaths[0];
        const userDataDir = process.env.SOKUJI_USERDATA || app.getPath('userData');
        writeCustomModelDir(userDataDir, selected);
        this.stop();
        return { ok: true, ...this._getModelDirInfo() };
      } catch (e) {
        return { ok: false, error: e.message };
      }
    });
    ipcMain.handle('native-host:reset-model-dir', () => {
      try {
        const { app } = require('electron');
        const userDataDir = process.env.SOKUJI_USERDATA || app.getPath('userData');
        writeCustomModelDir(userDataDir, null);
        this.stop();
        return { ok: true, ...this._getModelDirInfo() };
      } catch (e) {
        return { ok: false, error: e.message };
      }
    });
    ipcMain.handle('native-host:get-model-mirror', () => {
      try { return { ok: true, ...this._getModelMirrorInfo() }; }
      catch (e) { return { ok: false, error: e.message }; }
    });
    ipcMain.handle('native-host:set-model-mirror', (_event, payload) => {
      try {
        const { app } = require('electron');
        const current = this._getModelMirrorInfo();
        if (current.envOverride) {
          return { ok: false, error: 'HF_ENDPOINT environment variable is overriding the model download mirror' };
        }
        const rawEndpoint = typeof payload === 'string' ? payload : payload?.endpoint;
        const userDataDir = process.env.SOKUJI_USERDATA || app.getPath('userData');
        writeCustomHfEndpoint(userDataDir, rawEndpoint);
        this.stop();
        return { ok: true, ...this._getModelMirrorInfo() };
      } catch (e) {
        return { ok: false, error: e.message };
      }
    });
  }
}

module.exports = {
  resolvePython,
  resolveSidecarLaunch,
  parseHandshake,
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
  NativeHostManager,
  HANDSHAKE_TIMEOUT_MS,
};
