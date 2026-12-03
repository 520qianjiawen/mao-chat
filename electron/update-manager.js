const { autoUpdater } = require('electron-updater');
const { app, ipcMain, shell } = require('electron');
const https = require('https');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const childProcess = require('child_process');

const R2_UPDATE_MANIFEST_URL = process.env.MAO_CHAT_UPDATE_URL || 'https://software.asg.li/mao-chat/latest-mac.json';

function shellQuote(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`;
}

function execFileAsync(cmd, args, options = {}) {
  return new Promise((resolve, reject) => {
    childProcess.execFile(cmd, args, options, (err, stdout, stderr) => {
      if (err) {
        const detail = (stderr || stdout || err.message || '').toString().trim();
        reject(new Error(detail ? `${cmd} failed: ${detail}` : `${cmd} failed`));
        return;
      }
      resolve({ stdout: stdout?.toString() || '', stderr: stderr?.toString() || '' });
    });
  });
}

function findAppBundleInDir(dir) {
  const preferred = path.join(dir, 'MAO Chat.app');
  if (fs.existsSync(preferred)) return preferred;
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  const appEntry = entries.find((e) => e.isDirectory() && e.name.endsWith('.app'));
  return appEntry ? path.join(dir, appEntry.name) : null;
}

function buildMacSwapScript({
  currentPid,
  targetAppPath,
  stagingAppPath,
  backupAppPath,
  dmgPath,
  logPath = '/tmp/mao_auto_updater.log',
}) {
  return `#!/bin/bash
exec > ${shellQuote(logPath)} 2>&1
trap '' HUP
echo "=== MAO Chat Auto-Update Swap started at $(date) ==="
TARGET_APP=${shellQuote(targetAppPath)}
STAGING_APP=${shellQuote(stagingAppPath)}
BACKUP_APP=${shellQuote(backupAppPath)}
echo "Target app: $TARGET_APP"
echo "Staging app: $STAGING_APP"

COUNT=0
while kill -0 ${Number(currentPid)} 2>/dev/null; do
    sleep 0.05
    COUNT=$((COUNT+1))
    if [ $COUNT -gt 100 ]; then
        kill -9 ${Number(currentPid)} 2>/dev/null
        break
    fi
done
echo "Old process exited after $COUNT checks."

rm -rf "$BACKUP_APP"
if [ -e "$TARGET_APP" ]; then
    mv "$TARGET_APP" "$BACKUP_APP"
fi

if mv "$STAGING_APP" "$TARGET_APP"; then
    echo "Swapped staging app into place. Relaunching..."
    open -n -a "$TARGET_APP"
    rm -rf "$BACKUP_APP"
    ${dmgPath ? `rm -f ${shellQuote(dmgPath)}` : ''}
    echo "Update succeeded!"
    rm -f "$0"
    exit 0
fi

echo "Atomic swap failed! Rolling back backup..."
if [ -e "$BACKUP_APP" ] && [ ! -e "$TARGET_APP" ]; then
    mv "$BACKUP_APP" "$TARGET_APP"
fi
rm -rf "$STAGING_APP"
if [ -d "$TARGET_APP" ]; then
    open -n -a "$TARGET_APP"
fi
rm -f "$0"
exit 1
`;
}

function resolveMacTargetAppPath(execPath = process.execPath) {
  const match = String(execPath || '').match(/^(.+?\.app)\/Contents\/MacOS\//);
  if (match && fs.existsSync(match[1])) {
    return match[1];
  }
  return '/Applications/MAO Chat.app';
}

function cleanupStaleUpdateArtifacts(targetAppPath, tempDir = os.tmpdir()) {
  try {
    const parentDir = path.dirname(targetAppPath);
    const appBase = path.basename(targetAppPath);
    if (fs.existsSync(parentDir)) {
      for (const name of fs.readdirSync(parentDir)) {
        if (name.startsWith(`.${appBase}.staging.`) || name.startsWith(`.${appBase}.backup.`)) {
          fs.rmSync(path.join(parentDir, name), { recursive: true, force: true });
        }
      }
    }
  } catch (_) {}
  try {
    if (fs.existsSync(tempDir)) {
      for (const name of fs.readdirSync(tempDir)) {
        if (name.startsWith('mao_updater_') && name.endsWith('.sh')) {
          fs.rmSync(path.join(tempDir, name), { force: true });
        }
      }
    }
  } catch (_) {}
}

function semverGt(v1, v2) {
  const p1 = (v1 || '').replace(/^v/, '').split('.').map(n => parseInt(n, 10) || 0);
  const p2 = (v2 || '').replace(/^v/, '').split('.').map(n => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(p1.length, p2.length); i++) {
    const a = p1[i] || 0;
    const b = p2[i] || 0;
    if (a > b) return true;
    if (a < b) return false;
  }
  return false;
}

function fetchJson(url, redirectsLeft = 5) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { headers: { 'Cache-Control': 'no-cache', Pragma: 'no-cache' } }, (res) => {
      if ((res.statusCode === 301 || res.statusCode === 302 || res.statusCode === 303 || res.statusCode === 307 || res.statusCode === 308) && res.headers.location) {
        res.resume();
        if (redirectsLeft <= 0) return reject(new Error('Too many redirects'));
        const nextUrl = new URL(res.headers.location, url).toString();
        return fetchJson(nextUrl, redirectsLeft - 1).then(resolve, reject);
      }
      if (res.statusCode !== 200) {
        res.resume();
        return reject(new Error(`HTTP ${res.statusCode}`));
      }
      let raw = '';
      res.setEncoding('utf8');
      res.on('data', chunk => { raw += chunk; });
      res.on('end', () => {
        try {
          resolve(JSON.parse(raw));
        } catch (e) {
          reject(e);
        }
      });
    });
    req.on('error', reject);
    req.setTimeout(8000, () => {
      req.destroy();
      reject(new Error('检查更新超时，请检查网络连接'));
    });
  });
}

class UpdateManager {
  constructor(mainWindow) {
    this.mainWindow = mainWindow;
    this.downloadPath = null;
    this._updateInfo = null;
    this._downloadPromise = null;
    this.feedOwner = process.env.MAO_CHAT_UPDATE_OWNER || '';
    this.feedRepo = process.env.MAO_CHAT_UPDATE_REPO || '';
    this.updatesEnabled = !!(this.feedOwner && this.feedRepo);
    this.r2Enabled = true;

    // Disable auto-download — user must confirm
    autoUpdater.autoDownload = false;
    autoUpdater.autoInstallOnAppQuit = false;
    // Include release notes for all versions between current and latest
    autoUpdater.fullChangelog = true;

    this.isAppImage = process.platform === 'linux' && !!process.env.APPIMAGE;

    // Log once at startup for easier debugging
    if (process.platform === 'linux') {
      console.log(`[MAO Chat] [UpdateManager] Linux runtime: isAppImage=${this.isAppImage}, APPIMAGE=${process.env.APPIMAGE || '<unset>'}`);
    }

    // MAO Chat is a new product identity.  Never inherit the upstream Sokuji
    // release channel: a feed is enabled only when this product's own owner and
    // repository are explicitly supplied by the release build.
    if (this.updatesEnabled) {
      autoUpdater.setFeedURL({
        provider: 'github',
        owner: this.feedOwner,
        repo: this.feedRepo,
      });
    }

    this._setupAutoUpdaterEvents();
    this._setupIpcHandlers();
  }

  /**
   * Update the mainWindow reference (e.g. after macOS window recreation).
   */
  setMainWindow(mainWindow) {
    this.mainWindow = mainWindow;
  }

  _sendStatus(payload) {
    if (this.mainWindow && !this.mainWindow.isDestroyed()) {
      this.mainWindow.webContents.send('update-status', payload);
    }
  }

  _sendProgress(payload) {
    if (this.mainWindow && !this.mainWindow.isDestroyed()) {
      this.mainWindow.webContents.send('update-progress', payload);
    }
  }

  _setupAutoUpdaterEvents() {
    autoUpdater.on('checking-for-update', () => {
      // Clear stale state before each new check
      this._updateInfo = null;
      this.downloadPath = null;
      this._sendStatus({ status: 'checking' });
    });

    autoUpdater.on('update-available', (info) => {
      // With fullChangelog=true, releaseNotes is an array of {version, note} objects
      // where note is already HTML (rendered by GitHub). Sorted newest-first.
      let releaseNotes;
      if (Array.isArray(info.releaseNotes)) {
        releaseNotes = info.releaseNotes;
      } else if (typeof info.releaseNotes === 'string') {
        releaseNotes = info.releaseNotes;
      } else {
        releaseNotes = '';
      }

      const payload = {
        status: 'available',
        version: info.version,
        releaseNotes,
      };

      if (process.platform === 'linux') {
        const version = info.version;
        // electron-builder names AppImage artifacts with `x86_64` (not `x64`) for
        // x64 Linux builds, and `arm64` for arm64. Translate Node's process.arch.
        const appImageArch = process.arch === 'x64' ? 'x86_64' : 'arm64';
        const debArch = process.arch === 'x64' ? 'amd64' : 'arm64';
        const base = `https://github.com/${this.feedOwner}/${this.feedRepo}/releases/download/v${version}`;

        payload.supportsAutoUpdate = this.isAppImage;
        payload.appImageUrl = `${base}/MAO-Chat-${version}-${appImageArch}.AppImage`;
        payload.debUrl = `${base}/mao-chat_${version}_${debArch}.deb`;
        payload.releasePageUrl = `https://github.com/${this.feedOwner}/${this.feedRepo}/releases/tag/v${version}`;
        // Legacy field kept for Windows / backward compat callers of updateStore:
        if (!this.isAppImage) {
          payload.downloadUrl = payload.releasePageUrl;
        }
      } else if (process.platform === 'darwin') {
        // macOS builds are unsigned (no Apple Developer ID), so electron-updater
        // cannot apply the update — Squirrel.Mac requires the new bundle to share
        // a valid Developer ID signature with the running one. We surface the
        // notification, then send the user to the GitHub release to download
        // the PKG manually. See update-download handler below for the matching
        // refusal path.
        const version = info.version;
        const arch = process.arch === 'arm64' ? 'arm64' : 'x64';
        const base = `https://github.com/${this.feedOwner}/${this.feedRepo}/releases/download/v${version}`;

        payload.supportsAutoUpdate = false;
        payload.dmgUrl = `${base}/MAO-Chat-${version}-${arch}.dmg`;
        payload.releasePageUrl = `https://github.com/${this.feedOwner}/${this.feedRepo}/releases/tag/v${version}`;
        payload.downloadUrl = payload.dmgUrl;
      }

      this._updateInfo = info;
      this._sendStatus(payload);
    });

    autoUpdater.on('update-not-available', () => {
      // Clear stale update info so a previous check's data can't trigger a download
      this._updateInfo = null;
      this.downloadPath = null;
      this._sendStatus({ status: 'not-available' });
    });

    autoUpdater.on('error', (err) => {
      console.error('Auto-updater error:', err);
      this._sendStatus({ status: 'error', message: err.message || String(err) });
    });
  }

  /**
   * Check Cloudflare R2 for newer MAO Chat releases.
   */
  async checkR2Updates() {
    try {
      const manifestUrl = `${R2_UPDATE_MANIFEST_URL}${R2_UPDATE_MANIFEST_URL.includes('?') ? '&' : '?'}t=${Date.now()}`;
      const manifest = await fetchJson(manifestUrl);
      if (!manifest || !manifest.version) {
        return { error: '更新清单格式无效' };
      }
      const currentVersion = app.getVersion();
      if (!semverGt(manifest.version, currentVersion)) {
        return { available: false, version: manifest.version };
      }

      const platformKey = `${process.platform}-${process.arch}`;
      const fileInfo = manifest.files?.[platformKey]
        || manifest.files?.[process.platform]
        || manifest.files?.['darwin-arm64'];

      const downloadUrl = fileInfo?.url || `https://software.asg.li/mao-chat/MAO-Chat-${manifest.version}-${process.arch}.dmg`;

      return {
        available: true,
        version: manifest.version,
        releaseNotes: manifest.notes || `MAO Chat v${manifest.version}`,
        downloadUrl,
        size: fileInfo?.size || 0,
        sha256: fileInfo?.sha256 || null,
      };
    } catch (err) {
      console.warn('[UpdateManager] R2 update check failed:', err.message);
      return { error: err.message || '检查更新失败' };
    }
  }

  _setupIpcHandlers() {
    ipcMain.handle('update-check', async () => {
      return this.checkForUpdates();
    });

    ipcMain.handle('update-download', async () => {
      if (!this._updateInfo) {
        this._sendStatus({ status: 'error', message: 'No update available to download' });
        return { success: false, error: 'No update available' };
      }

      // Linux AppImage: use electron-updater's native AppImageUpdater flow
      if (process.platform === 'linux' && this.isAppImage) {
        if (this._downloadPromise) return this._downloadPromise;

        // Hook download-progress events from autoUpdater to IPC
        const onProgress = (p) => this._sendProgress({
          percent: p.percent || 0,
          bytesPerSecond: p.bytesPerSecond || 0,
          transferred: p.transferred || 0,
          total: p.total || 0,
        });
        const onDownloaded = () => this._sendStatus({ status: 'downloaded' });

        this._downloadPromise = (async () => {
          this._sendStatus({ status: 'downloading' });
          autoUpdater.on('download-progress', onProgress);
          autoUpdater.once('update-downloaded', onDownloaded);

          try {
            await autoUpdater.downloadUpdate();
            // `update-downloaded` event is what flips status to 'downloaded';
            // it also populates this.downloadPath implicitly via electron-updater.
            this.downloadPath = '__appimage__'; // sentinel so install handler proceeds
            return { success: true };
          } catch (err) {
            this._sendStatus({ status: 'error', message: err.message || String(err) });
            return { success: false, error: err.message };
          } finally {
            autoUpdater.removeListener('download-progress', onProgress);
            // removeListener on a `.once` registration is a no-op if it already fired
            autoUpdater.removeListener('update-downloaded', onDownloaded);
            this._downloadPromise = null;
          }
        })();
        return this._downloadPromise;
      }

      // Non-AppImage Linux: no auto-download; renderer opens links manually
      if (process.platform === 'linux' && !this.isAppImage) {
        return { success: false, error: 'auto-update-not-supported' };
      }

      // macOS and Windows: direct in-app download
      if (this._downloadPromise) return this._downloadPromise;
      this._downloadPromise = (async () => {
        try {
          await this._downloadUpdate();
          return { success: true };
        } catch (err) {
          console.error('Update download failed:', err);
          this._sendStatus({ status: 'error', message: err.message || String(err) });
          return { success: false, error: err.message };
        } finally {
          this._downloadPromise = null;
        }
      })();
      return this._downloadPromise;
    });

    ipcMain.handle('update-install', async () => {
      if (!this.downloadPath) {
        this._sendStatus({ status: 'error', message: 'No downloaded update to install' });
        return { success: false, error: 'No downloaded update' };
      }

      // Linux AppImage: native quitAndInstall replaces the AppImage in place
      if (process.platform === 'linux' && this.isAppImage) {
        try {
          autoUpdater.quitAndInstall();
          return { success: true };
        } catch (err) {
          this._sendStatus({ status: 'error', message: err.message || String(err) });
          return { success: false, error: err.message };
        }
      }

      // Windows (existing Squirrel launch path) — unchanged
      try {
        await this._installUpdate();
        return { success: true };
      } catch (err) {
        console.error('Update install failed:', err);
        this._sendStatus({ status: 'error', message: err.message || String(err) });
        return { success: false, error: err.message };
      }
    });
  }

  /**
   * Resolve the .exe download URL from update info.
   * #8: Dynamically resolve filename from info.files if available,
   * falling back to constructed name.
   */
  _resolveDownloadUrl() {
    if (this._updateInfo?.url) {
      try {
        const parsed = new URL(this._updateInfo.url);
        const fileName = path.basename(parsed.pathname) || `MAO-Chat-${this._updateInfo.version}.dmg`;
        return {
          fileName,
          url: this._updateInfo.url,
        };
      } catch {
        return {
          fileName: `MAO-Chat-${this._updateInfo.version}.dmg`,
          url: this._updateInfo.url,
        };
      }
    }

    const version = this._updateInfo.version;
    const files = this._updateInfo.files || [];

    // Try to find .exe from the update info files array
    const exeFile = files.find(f => f.url && f.url.endsWith('.exe'));
    if (exeFile) {
      return {
        fileName: exeFile.url,
        url: `https://github.com/${this.feedOwner}/${this.feedRepo}/releases/download/v${version}/${exeFile.url}`,
      };
    }

    // Fallback: matches Squirrel's naming with dots (spaces are replaced in CI)
    const exeFileName = `MAO-Chat-${version}.Setup.exe`;
    return {
      fileName: exeFileName,
      url: `https://github.com/${this.feedOwner}/${this.feedRepo}/releases/download/v${version}/${exeFileName}`,
    };
  }

  /**
   * Download the update installer manually (Squirrel-compatible).
   * electron-updater's autoDownload doesn't work with Forge's Squirrel output,
   * so we download the .exe Setup file directly from GitHub Release assets.
   */
  _downloadUpdate() {
    return new Promise((resolve, reject) => {
      const { fileName, url: downloadUrl } = this._resolveDownloadUrl();

      const tempDir = app.getPath('temp');
      const targetPath = path.join(tempDir, fileName);
      this.downloadPath = targetPath;

      this._sendStatus({ status: 'downloading' });

      const file = fs.createWriteStream(targetPath);
      const expectedSha256 = typeof this._updateInfo?.sha256 === 'string' && this._updateInfo.sha256
        ? this._updateInfo.sha256.trim().toLowerCase()
        : null;
      const hash = expectedSha256 ? crypto.createHash('sha256') : null;
      let settled = false;

      const fail = (err) => {
        if (settled) return;
        settled = true;
        file.destroy();
        this.downloadPath = null;
        fs.unlink(targetPath, () => {});
        reject(err);
      };

      // #5: Handle file stream errors
      file.on('error', (err) => {
        console.error('File write error:', err);
        fail(err);
      });

      // #3: Wait for file stream to fully flush before resolving
      file.on('finish', () => {
        if (settled) return;
        if (hash && expectedSha256) {
          const actualSha256 = hash.digest('hex').toLowerCase();
          if (actualSha256 !== expectedSha256) {
            fail(new Error('安装包校验失败（SHA-256 不匹配），请重试'));
            return;
          }
        }
        settled = true;
        this._sendStatus({ status: 'downloaded' });
        resolve();

        // 点击更新下载完成后自动启动安装器并退出当前应用
        if (process.platform === 'darwin' || process.platform === 'win32') {
          setTimeout(() => {
            this._installUpdate().catch((err) => {
              console.error('[UpdateManager] Auto launch installer failed:', err);
              this._sendStatus({ status: 'error', message: err.message || String(err) });
            });
          }, 600);
        }
      });

      let receivedBytes = 0;

      const doRequest = (url, redirectsLeft = 5) => {
        const req = https.get(url, (response) => {
          // Handle redirects (GitHub releases / R2 CDN)
          if ((response.statusCode === 301 || response.statusCode === 302 || response.statusCode === 303 || response.statusCode === 307 || response.statusCode === 308) && response.headers.location) {
            response.resume(); // Drain the redirect response to free the socket
            if (redirectsLeft <= 0) {
              fail(new Error('下载重定向次数过多'));
              return;
            }
            const nextUrl = new URL(response.headers.location, url).toString();
            doRequest(nextUrl, redirectsLeft - 1);
            return;
          }

          if (response.statusCode !== 200) {
            response.resume();
            fail(new Error(`下载失败 (HTTP ${response.statusCode})`));
            return;
          }

          const totalBytes = parseInt(response.headers['content-length'], 10) || 0;

          // #5: Use pipe for backpressure handling
          response.on('data', (chunk) => {
            receivedBytes += chunk.length;
            if (hash) {
              hash.update(chunk);
            }
            if (totalBytes > 0) {
              this._sendProgress({
                percent: Math.round((receivedBytes / totalBytes) * 100),
                bytesPerSecond: 0,
                transferred: receivedBytes,
                total: totalBytes,
              });
            }
          });

          response.pipe(file);

          response.on('error', (err) => fail(err));
        });

        req.on('error', (err) => fail(err));
        req.setTimeout(30_000, () => {
          req.destroy();
          fail(new Error('更新包下载超时，请检查网络后重试'));
        });
      };

      doRequest(downloadUrl);
    });
  }

  /**
   * Launch the downloaded installer and quit the app.
   * On macOS: silently mounts DMG, replaces the app bundle via ditto, relaunches, and quits.
   * On Windows: launches the installer executable and quits.
   */
  _installUpdate() {
    if (this._isInstalling) return Promise.resolve();
    this._isInstalling = true;

    if (process.platform === 'darwin') {
      return this._installMacUpdate();
    }

    return shell.openPath(this.downloadPath).then((errorMessage) => {
      if (errorMessage) {
        this._isInstalling = false;
        throw new Error(`Failed to launch installer: ${errorMessage}`);
      }
      setTimeout(() => app.quit(), 500);
    });
  }

  async _installMacUpdate() {
    const dmgPath = this.downloadPath;
    if (!dmgPath || !fs.existsSync(dmgPath)) {
      this._isInstalling = false;
      throw new Error('DMG 安装包不存在');
    }

    const targetAppPath = resolveMacTargetAppPath(process.execPath);
    const targetParent = path.dirname(targetAppPath);
    const targetBase = path.basename(targetAppPath);
    const stamp = `${Date.now()}-${process.pid}`;
    const stagingAppPath = path.join(targetParent, `.${targetBase}.staging.${stamp}`);
    const backupAppPath = path.join(targetParent, `.${targetBase}.backup.${stamp}`);

    let mountDir = null;
    try {
      // If the app directory is not writable (e.g. non-admin / read-only mount),
      // let Finder open the DMG so the user can drag-install with elevation.
      fs.accessSync(targetParent, fs.constants.W_OK);

      mountDir = fs.mkdtempSync(path.join(os.tmpdir(), 'mao_mount_'));
      // Mount with -noverify -private BEFORE quitting: SHA-256 is already
      // verified on download, -private keeps Spotlight/Finder off the image
      // (~0.17s attach, ~0.09s detach), and copying before app.quit() ensures
      // macOS loginwindow's ~1s post-exit coalition cleanup never aborts hdiutil/ditto.
      await execFileAsync('hdiutil', [
        'attach',
        dmgPath,
        '-nobrowse',
        '-readonly',
        '-noverify',
        '-private',
        '-mountpoint',
        mountDir,
        '-quiet',
      ]);

      const sourceApp = findAppBundleInDir(mountDir);
      if (!sourceApp) {
        throw new Error('DMG 中未找到应用包');
      }

      fs.rmSync(stagingAppPath, { recursive: true, force: true });
      await execFileAsync('ditto', [sourceApp, stagingAppPath]);
      try {
        await execFileAsync('xattr', ['-dr', 'com.apple.quarantine', stagingAppPath]);
      } catch (_) {}

      try {
        await execFileAsync('hdiutil', ['detach', mountDir, '-quiet', '-force']);
      } catch (_) {}
      try {
        fs.rmSync(mountDir, { recursive: true, force: true });
      } catch (_) {}
      mountDir = null;

      const scriptContent = buildMacSwapScript({
        currentPid: process.pid,
        targetAppPath,
        stagingAppPath,
        backupAppPath,
        dmgPath,
      });

      const scriptPath = path.join(app.getPath('temp'), `mao_updater_${Date.now()}.sh`);
      fs.writeFileSync(scriptPath, scriptContent, { mode: 0o755 });

      const child = childProcess.spawn('/bin/bash', [scriptPath], {
        detached: true,
        stdio: 'ignore',
      });
      child.unref();

      setTimeout(() => {
        app.quit();
      }, 80);
    } catch (err) {
      console.warn('[UpdateManager] Silent macOS pre-stage failed, fallback to openPath:', err);
      if (mountDir) {
        try { await execFileAsync('hdiutil', ['detach', mountDir, '-quiet', '-force']); } catch (_) {}
        try { fs.rmSync(mountDir, { recursive: true, force: true }); } catch (_) {}
      }
      try { fs.rmSync(stagingAppPath, { recursive: true, force: true }); } catch (_) {}
      this._isInstalling = false;
      const errMsg = await shell.openPath(dmgPath);
      if (errMsg) {
        throw new Error(errMsg);
      }
      setTimeout(() => app.quit(), 500);
    }
  }

  /**
   * Public method to check for updates (used by Help menu and Settings).
   */
  async checkForUpdates(options = {}) {
    const silent = Boolean(options?.silent);
    if (!silent) {
      this._sendStatus({ status: 'checking' });
    }

    // 1. Check Cloudflare R2 manifest first
    const r2Result = await this.checkR2Updates();
    if (r2Result && !r2Result.error) {
      if (r2Result.available) {
        this._updateInfo = {
          version: r2Result.version,
          releaseNotes: r2Result.releaseNotes,
          url: r2Result.downloadUrl,
          size: r2Result.size,
          sha256: r2Result.sha256 || null,
        };
        this._sendStatus({
          status: 'available',
          version: r2Result.version,
          releaseNotes: r2Result.releaseNotes,
          supportsAutoUpdate: true,
          downloadUrl: r2Result.downloadUrl,
        });
        return { success: true };
      } else {
        this._updateInfo = null;
        this.downloadPath = null;
        if (!silent) {
          this._sendStatus({ status: 'not-available' });
        }
        return { success: true };
      }
    }

    // 2. Fall back to GitHub autoUpdater if configured
    if (!this.updatesEnabled) {
      if (!silent) {
        this._sendStatus({ status: 'error', message: r2Result?.error || '检查更新失败，请稍后重试' });
      }
      return { success: false, error: r2Result?.error || 'Update check failed' };
    }
    return autoUpdater.checkForUpdates().catch((err) => {
      console.error('Update check failed:', err);
      if (!silent) {
        this._sendStatus({ status: 'error', message: err.message || String(err) });
      }
    });
  }

  /**
   * Check for updates with a delay (used at startup).
   */
  checkAfterDelay(delayMs = 5000) {
    if (process.platform === 'darwin' && app.isPackaged) {
      cleanupStaleUpdateArtifacts(resolveMacTargetAppPath(process.execPath), app.getPath('temp'));
    }
    setTimeout(() => {
      this.checkForUpdates({ silent: true }).catch((err) => {
        console.warn('Startup update check failed:', err);
      });
    }, delayMs);
  }
}

module.exports = {
  UpdateManager,
  semverGt,
  shellQuote,
  findAppBundleInDir,
  buildMacSwapScript,
  resolveMacTargetAppPath,
  cleanupStaleUpdateArtifacts,
};
