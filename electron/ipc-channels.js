// Single source of truth for renderer → main IPC channels reachable through the
// generic `window.electron.invoke(channel, data)` bridge.
//
// preload.js derives its invoke allowlist from INVOKE_CHANNELS instead of a
// hand-maintained copy, and ipc-channels.test.js guards both directions against
// drift: every allowlist entry must resolve to a real `ipcMain.handle(...)`
// (catching dead placeholders like the old 'invoke-channel'), and every handler
// must be reachable (allowlisted, externally registered, or a dedicated bridge).
//
// Adding an IPC channel the renderer invokes = add its name here. That's it —
// the allowlist and the guard follow automatically.

// Channels whose handlers are registered by a third-party library, not by our
// own `ipcMain.handle` — allowlisted so the renderer can call them, but they
// have no handler in electron/*.js for the guard to find.
export const EXTERNAL_INVOKE_CHANNELS = [
  // electron-audio-loopback registers these in its initMain().
  'enable-loopback-audio',
  'disable-loopback-audio',
];

// Channels that HAVE an `ipcMain.handle` but are intentionally NOT on the
// generic renderer invoke allowlist — the reverse guard exempts them so an
// unallowlisted handler here isn't flagged as accidentally dropped. The Better
// Auth cookieAPI bridge exposes get/getAll/set (which use the allowlisted
// get-cookies/set-cookie); 'clear-cookies' has a handler but no renderer path
// today (no cookieAPI.clear, no invoke('clear-cookies')) — dead until wired,
// and kept off the generic allowlist meanwhile.
export const BRIDGE_ONLY_CHANNELS = [
  'clear-cookies',
];

export const INVOKE_CHANNELS = [
  // Audio system / virtual devices
  'check-audio-system',
  'open-directory',
  'open-external',
  'create-virtual-speaker',
  'get-cookies',
  'set-cookie',
  'check-vbcable',
  'install-vbcable',
  'check-sokuji-audio',
  'check-mao-audio',
  // Virtual microphone speech output & test
  'speak-to-virtual-mic',
  'play-file-to-virtual-mic',
  'test-virtual-mic',
  'list-system-voices',
  // Local system speaker audio playback
  'speak-local-audio',
  'stop-local-audio',
  // System audio capture
  'supports-system-audio-capture',
  'list-system-audio-sources',
  'connect-system-audio-source',
  'disconnect-system-audio-source',
  // Per-application capture helper (Windows/macOS)
  'start-app-audio-capture',
  'stop-app-audio-capture',
  // macOS privacy panes for capture-permission warnings
  'open-privacy-settings',
  'get-tcc-display-name',
  // Screen recording permission (macOS)
  'check-screen-recording-permission',
  // Linux: fix PipeWire monitor source volume after loopback capture starts
  'fix-monitor-volume',
  // WebSocket header injection (renderer → main)
  'ws-headers-set',
  'ws-headers-clear',
  // DeepL REST proxy (no CORS headers from api.deepl.com / api-free.deepl.com)
  'deepl-fetch',
  // Ollama local API proxy (reliable local endpoint bridge)
  'ollama-fetch',
  // Native local-inference sidecar lifecycle
  'native-host:start',
  'native-host:stop',
  'native-host:status',
  'native-host:get-model-dir',
  'native-host:select-model-dir',
  'native-host:reset-model-dir',
  'native-host:get-model-mirror',
  'native-host:set-model-mirror',
  // Self-contained sidecar bundle install/status
  'sidecar-bundle:status',
  'sidecar-bundle:install',
  'sidecar-bundle:cancel',
  'sidecar-bundle:manifest',
  'sidecar-bundle:remove',
  // Auto-update
  'update-check',
  'update-download',
  'update-install',
  'get-app-version',
  'get-audio-status',
  // Window controls (custom title bar)
  'window:minimize',
  'window:maximize-toggle',
  'window:close',
  // Subtitle mode
  'subtitle:enter',
  'subtitle:exit',
  'subtitle:set-always-on-top',
  'subtitle:set-locked',
  'subtitle:set-fullscreen',
  'subtitle:get-screen-bounds',
  'subtitle:set-ignore-mouse-events',
  'subtitle:set-bounds',
  'subtitle:reset-position',
  // Quick translation & Screenshot OCR
  'quick-translate:ocr-screenshot',
  'quick-translate:capture-selection',
  'quick-translate:get-payload',
  'quick-translate:set-pinned',
  'quick-translate:close',
  'quick-translate:open-main',
  'quick-translate:apple-translate',
  'quick-translate:cloud-fetch',
  'quick-translate:install-apple-shortcut',
  // Meeting notes auto-save folder export
  'notes:select-export-folder',
  'notes:write-markdown',
  // Externally-registered (electron-audio-loopback)
  ...EXTERNAL_INVOKE_CHANNELS,
];
