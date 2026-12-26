// Electron 主进程：负责拉起 Python 后端，然后把窗口指向它。
// 自带 Chromium，不依赖系统里的 Edge / Chrome。
//
// 安全约定（对应安全审计报告 H-1 / N-1 / N-2 / N-3 / N-5 / N-6 / M-7 / M-9）：
//   * 会话 token 不再拼进页面 URL；页面经 preload 的 `app-token` IPC 取 token，
//     主进程只对应用自身 origin 的 senderFrame 返回 token；
//   * 导航只允许应用自身 origin，外部 http(s) 交给系统浏览器，其余一律拒绝；
//   * 默认 session 的权限请求/权限检查全部拒绝；DevTools 与 webview 关闭；
//   * 日志写盘前脱敏，超过 2MB 轮转；stderr 限速记录，stdout/stderr 缓冲有上限；
//   * I2P_PYTHON / I2P_SHOT 等测试钩子只在显式设置 I2P_DEV=1 时生效。

const { app, BrowserWindow, Menu, dialog, session, shell, ipcMain, nativeTheme } = require('electron');
const path = require('node:path');
const fs = require('node:fs');
const { spawn } = require('node:child_process');

const TITLE = '看图反推提示词';
// Packaged portable build: app code lives in resources/app, while runtime assets
// (app/, ui/, adapters/, runtime/, assets/) sit next to the .exe.
const PACKAGED = app.isPackaged;
const ROOT = PACKAGED ? path.dirname(process.execPath) : path.join(__dirname, '..');
const DEV = process.env.I2P_DEV === '1'; // 显式开发开关：测试钩子必须打开它才生效
// Packaged zip ships a self-contained Python runtime in runtime/ (no dependency on a
// machine-installed Python). Dev checkout keeps using the shared .venv-qwen environment.
const runtimePython = path.join(ROOT, 'runtime', 'python.exe');
const mlPython = path.join(ROOT, '.venv-qwen', 'Scripts', 'python.exe');
const PYTHON = (DEV && process.env.I2P_PYTHON) || (fs.existsSync(runtimePython) ? runtimePython : fs.existsSync(mlPython) ? mlPython : path.join(ROOT, '.venv', 'Scripts', 'python.exe'));
const BACKEND = path.join(ROOT, 'app', 'main.py');
const ICON = path.join(ROOT, 'assets', 'icon.ico');
const LOG = path.join(ROOT, 'img2prompt.log');
const LOG_ROTATE_BYTES = 2 * 1024 * 1024; // img2prompt.log 超过 2MB 轮转为 img2prompt.log.1
const CAPTURE_BYTES = 64 * 1024;          // stdout / stderr 最多保留末尾 64KB
const STDERR_LOG_MIN_MS = 1000;           // stderr 日志最多约每秒 1 条
const STDERR_SNIPPET_MAX = 300;           // 单条 stderr 日志最多 300 字符
const READY_TIMEOUT_MS = 25000;
const PORT_MIN = 1;
const PORT_MAX = 65535;

let mainWindow = null;
let backend = null;
let backendReady = false;
let backendToken = '';
let appOrigin = '';
let lastStderrLogAt = 0;
let suppressedStderrLogs = 0;

// 去掉 URL 里 ? 之后的内容：token 曾通过 ?t= 出现在 URL 中，日志/弹窗一律不带 query
function stripQuery(url) {
  const text = String(url == null ? '' : url);
  const cut = text.indexOf('?');
  return cut >= 0 ? text.slice(0, cut) : text;
}

// 把文本里 http(s) URL 的 query 去掉（showFatal 等展示给用户的地址不携带 query）
function stripUrlQueries(text) {
  return String(text == null ? '' : text).replace(/(https?:\/\/[^\s?<>"']+)\?[^\s<>"']*/gi, '$1');
}

// 日志脱敏：URL 里的 t=、READY JSON 里的 token、sk- 密钥、Bearer 头等
function redact(text) {
  return String(text == null ? '' : text)
    .replace(/([?&])t=[^\s&"'<>]*/gi, '$1t=***')
    .replace(/("token"\s*:\s*")[^"]*(")/gi, '$1***$2')
    .replace(/sk-[A-Za-z0-9_-]{8,}/g, 'sk-***')
    .replace(/(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}/gi, '$1***')
    .replace(/((?:api[_-]?key|access[_-]?token)["']?\s*[:=]\s*["']?)[A-Za-z0-9._~+/=-]{8,}/gi, '$1***');
}

// 日志文件超过上限时轮转：img2prompt.log -> img2prompt.log.1（覆盖旧的 .1）
function rotateLogIfNeeded() {
  let size = 0;
  try {
    size = fs.statSync(LOG).size;
  } catch (_) {
    return; // 文件还不存在或读不到，没必要轮转
  }
  if (size <= LOG_ROTATE_BYTES) return;
  try {
    fs.renameSync(LOG, LOG + '.1');
  } catch (_) {
    // Windows 上若目标已存在且无法直接覆盖，先删旧的再重命名
    try { fs.unlinkSync(LOG + '.1'); } catch (_) { /* ignore */ }
    try { fs.renameSync(LOG, LOG + '.1'); } catch (_) { /* ignore */ }
  }
}

function log(line) {
  try {
    rotateLogIfNeeded();
    fs.appendFileSync(LOG, `[${new Date().toLocaleString('zh-CN')}] [界面] ${redact(line)}\n`);
  } catch (_) { /* 日志写不了就算了 */ }
}

// 第一行日志：只要这行出现，说明主进程的 JS 真的跑起来了
log(`主进程启动 pid=${process.pid} cwd=${process.cwd()} argv=${JSON.stringify(process.argv.slice(1))}`);

function showFatal(msg) {
  const safe = redact(stripUrlQueries(String(msg == null ? '' : msg)));
  log('FATAL ' + safe);
  try {
    dialog.showErrorBox(TITLE, safe);
  } catch (_) { /* 对话框不可用时就算了 */ }
}

// ---------------------------------------------------------------------------
// 后端 stdout/stderr 缓冲：有上限，只保留末尾
// ---------------------------------------------------------------------------
function appendBounded(buf, chunk, limit) {
  const next = buf + chunk;
  return next.length > limit ? next.slice(-limit) : next;
}

// stderr 日志限速：最多约每秒 1 条、每条截断，避免 traceback 洪泛同步写盘
function logStderrSnippet(text) {
  const now = Date.now();
  if (now - lastStderrLogAt < STDERR_LOG_MIN_MS) {
    suppressedStderrLogs += 1;
    return;
  }
  lastStderrLogAt = now;
  const note = suppressedStderrLogs > 0 ? `（另有 ${suppressedStderrLogs} 条被限速丢弃）` : '';
  suppressedStderrLogs = 0;
  const snippet = String(text == null ? '' : text).replace(/\s+/g, ' ').trim().slice(0, STDERR_SNIPPET_MAX);
  log('stderr: ' + snippet + note);
}

// ---------------------------------------------------------------------------
// 启动后端，等它把端口和口令报回来
// ---------------------------------------------------------------------------
function startBackend() {
  return new Promise((resolve, reject) => {
    if (!fs.existsSync(PYTHON)) {
      reject(new Error('找不到运行环境：\n' + PYTHON +
        '\n\n请把整个 img2prompt 文件夹复制完整。'));
      return;
    }
    if (!fs.existsSync(BACKEND)) {
      reject(new Error('找不到后端程序：\n' + BACKEND));
      return;
    }

    // Make ROOT importable for backend/app modules and external adapters.
    const pythonPath = ROOT + (process.env.PYTHONPATH ? path.delimiter + process.env.PYTHONPATH : '');
    backend = spawn(PYTHON, [BACKEND, '--serve'], {
      cwd: ROOT,
      env: Object.assign({}, process.env, { PYTHONPATH: pythonPath, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }),
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe'],
    });

    let out = '';
    let err = '';
    let done = false;
    let timer = null;
    const finish = (fn, arg) => {
      if (done) return;
      done = true;
      backendReady = true;
      if (timer) clearTimeout(timer);
      fn(arg);
    };

    backend.stdout.on('data', (chunk) => {
      if (done) return;
      out = appendBounded(out, String(chunk), CAPTURE_BYTES);
      const m = out.match(/READY (\{[^\n]*\})/);
      if (m) {
        try {
          finish(resolve, JSON.parse(m[1]));
        } catch (e) {
          finish(reject, new Error('后端返回的地址读不出来：' + redact(m[1])));
        }
        return;
      }
      const bad = out.match(/ERROR ([^\n]*)/);
      if (bad) finish(reject, new Error('后端启动失败：\n' + bad[1]));
    });

    backend.stderr.on('data', (chunk) => {
      const text = String(chunk);
      err = appendBounded(err, text, CAPTURE_BYTES);
      logStderrSnippet(text);
    });

    backend.on('exit', (code, signal) => {
      backendReady = false;
      if (!done) {
        finish(reject, new Error('后端进程退出了（代码 ' + code + '）\n\n' +
          (err.trim().slice(-800) || out.trim().slice(-800) || '没有更多信息')));
      } else if (!app.isQuitting) {
        // 运行中挂了：告诉用户，别让窗口白着
        showFatal('后端进程意外退出（代码 ' + code + '）。\n请重新打开程序。');
        app.quit();
      }
    });

    backend.on('error', (e) => {
      if (!done) finish(reject, new Error('启动后端失败：' + e.message));
    });

    timer = setTimeout(() => {
      if (!done) finish(reject, new Error('后端启动超时（' + (READY_TIMEOUT_MS / 1000) + ' 秒）。\n\n' +
        (err.trim().slice(-800) || '没有更多信息')));
    }, READY_TIMEOUT_MS);
  });
}

// ---------------------------------------------------------------------------
// 来源校验：IPC 调用必须来自应用自身 origin 下的页面
// ---------------------------------------------------------------------------
function isAppUrl(targetUrl) {
  if (!appOrigin) return false;
  const target = String(targetUrl == null ? '' : targetUrl);
  return target === appOrigin || target.startsWith(appOrigin + '/');
}

function isTrustedSender(event) {
  try {
    const frame = event && event.senderFrame;
    if (!frame) return false;
    return isAppUrl(frame.url);
  } catch (_) {
    return false;
  }
}

// 默认 session：权限请求与权限检查全部拒绝（相机/麦克风/定位/通知/剪贴板/屏幕捕获等）
function configureDefaultSession() {
  try {
    const ses = session.defaultSession;
    ses.setPermissionRequestHandler((_webContents, _permission, callback) => callback(false));
    ses.setPermissionCheckHandler(() => false);
  } catch (_) { /* ignore */ }
}

// ---------------------------------------------------------------------------
function createWindow(info) {
  const port = Number(info && info.port);
  if (!Number.isInteger(port) || port < PORT_MIN || port > PORT_MAX) {
    throw new Error('后端返回的端口无效');
  }
  backendToken = typeof info.token === 'string' ? info.token : (info.token == null ? '' : String(info.token));
  appOrigin = `http://127.0.0.1:${port}`;

  const baseUrl = appOrigin + '/';
  // token 不再进 URL；调试用 ?open=... 仍可追加
  let url = baseUrl;
  if (process.env.I2P_OPEN) url += '?open=' + encodeURIComponent(process.env.I2P_OPEN);

  configureDefaultSession();

  mainWindow = new BrowserWindow({
    width: 1200,
    height: 820,
    minWidth: 960,
    minHeight: 640,
    useContentSize: true,
    frame: false,
    show: false,
    // Match the Codex-inspired shell so the first paint never flashes a mismatched colour.
    backgroundColor: nativeTheme.shouldUseDarkColors ? '#181818' : '#f6f6f6',
    title: TITLE,
    icon: fs.existsSync(ICON) ? ICON : undefined,
    autoHideMenuBar: true,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      nodeIntegrationInSubFrames: false,
      sandbox: true,
      spellcheck: false,
      devTools: false,
      webviewTag: false,
      preload: path.join(__dirname, 'preload.js'),
    },
  });

  Menu.setApplicationMenu(null);
  mainWindow.setMenuBarVisibility(false);
  const zoomLimits = mainWindow.webContents.setVisualZoomLevelLimits(1, 1);
  if (zoomLimits && typeof zoomLimits.catch === 'function') {
    zoomLimits.catch(() => { /* 渲染帧尚未就绪时忽略 */ });
  }

  // 导航：只允许应用自身 origin；外部 http(s) 丢给系统浏览器，非 http(s) 直接拒绝
  const openExternalQuietly = (target) => {
    try {
      const p = shell.openExternal(target);
      if (p && typeof p.catch === 'function') p.catch(() => { /* ignore */ });
    } catch (_) { /* ignore */ }
  };
  const guardNavigation = (event, targetUrl) => {
    const target = String(targetUrl == null ? '' : targetUrl);
    if (isAppUrl(target)) return;
    event.preventDefault();
    if (/^https?:\/\//i.test(target)) openExternalQuietly(target);
  };
  mainWindow.webContents.on('will-navigate', guardNavigation);
  mainWindow.webContents.on('will-redirect', guardNavigation);

  // 页面里的外链一律丢给系统浏览器，不在窗口里开
  mainWindow.webContents.setWindowOpenHandler(({ url: u }) => {
    if (/^https?:\/\//i.test(String(u || ''))) openExternalQuietly(u);
    return { action: 'deny' };
  });

  mainWindow.webContents.on('did-fail-load', (e, code, desc, failedUrl) => {
    const safeUrl = stripQuery(failedUrl);
    log(`页面加载失败 ${code} ${desc} ${safeUrl}`);
    if (code !== -3) {
      showFatal('界面加载失败（' + code + ' ' + desc + '）\n地址：' + safeUrl);
    }
  });

  mainWindow.once('ready-to-show', () => mainWindow.show());
  mainWindow.on('closed', () => { mainWindow = null; });
  const emitWindowMaximized = () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    try { mainWindow.webContents.send('window-maximized', mainWindow.isMaximized()); } catch (_) { /* ignore */ }
  };
  mainWindow.on('maximize', emitWindowMaximized);
  mainWindow.on('unmaximize', emitWindowMaximized);
  mainWindow.webContents.on('did-finish-load', emitWindowMaximized);

  mainWindow.loadURL(url).catch((e) => {
    log('页面加载失败 ' + redact(e && e.message));
  });
  log('窗口已打开 ' + stripQuery(url));

  // 测试用：仅在显式开发模式（I2P_DEV=1）下，设了截图路径就自动截一张图然后退出
  if (DEV && process.env.I2P_SHOT) {
    mainWindow.webContents.once('did-finish-load', () => {
      const delay = Math.max(0, Number(process.env.I2P_SHOT_DELAY) || 4000);
      setTimeout(async () => {
        try {
          const image = await mainWindow.webContents.capturePage();
          fs.writeFileSync(process.env.I2P_SHOT, image.toPNG());
          log('已截图 ' + process.env.I2P_SHOT);
        } catch (e) {
          log('截图失败 ' + e.message);
        }
        app.quit();
      }, delay);
    });
  }
}

// ---------------------------------------------------------------------------
// 页面经 preload 取会话 token：只对应用自身 origin 的页面返回
// ---------------------------------------------------------------------------
ipcMain.handle('app-token', (event) => (isTrustedSender(event) ? backendToken : ''));

// ---------------------------------------------------------------------------
// 页面里点"导入模型 / 导入配置"时，弹系统文件选择框（页面自己拿不到路径）
// ---------------------------------------------------------------------------
ipcMain.handle('pick-model-file', async (event) => {
  if (!isTrustedSender(event)) return '';
  const win = BrowserWindow.getFocusedWindow() || mainWindow;
  const res = await dialog.showOpenDialog(win, {
    title: '选择要配置的本机视觉模型',
    properties: ['openFile'],
    filters: [
      { name: 'GGUF 模型文件', extensions: ['gguf'] },
      { name: '所有文件', extensions: ['*'] },
    ],
  });
  return res.canceled || !res.filePaths.length ? '' : res.filePaths[0];
});

ipcMain.handle('pick-config-file', async (event) => {
  if (!isTrustedSender(event)) return '';
  const win = BrowserWindow.getFocusedWindow() || mainWindow;
  const res = await dialog.showOpenDialog(win, {
    title: '选择配置文件',
    properties: ['openFile'],
    filters: [{ name: '配置文件', extensions: ['json', 'txt'] }, { name: '所有文件', extensions: ['*'] }],
  });
  return res.canceled || !res.filePaths.length ? '' : res.filePaths[0];
});

// 页面里点"选择模型目录…"时为外挂适配器挑一个模型目录（只把路径交回页面，不读文件）
ipcMain.handle('pick-model-directory', async (event) => {
  if (!isTrustedSender(event)) return '';
  const win = BrowserWindow.getFocusedWindow() || mainWindow;
  const res = await dialog.showOpenDialog(win, {
    title: '选择外挂适配器模型目录',
    properties: ['openDirectory'],
  });
  return res.canceled || !res.filePaths.length ? '' : res.filePaths[0];
});

// ---------------------------------------------------------------------------
// 自定义标题栏窗口控制、提示词导出：仅接受应用自身页面的调用
// ---------------------------------------------------------------------------
ipcMain.handle('window-control', (event, action) => {
  if (!isTrustedSender(event) || !mainWindow || mainWindow.isDestroyed()) return { ok: false };
  if (action === 'minimize') {
    mainWindow.minimize();
  } else if (action === 'toggle-maximize') {
    if (mainWindow.isMaximized()) mainWindow.unmaximize();
    else mainWindow.maximize();
  } else if (action === 'close') {
    mainWindow.close();
    return { ok: true };
  } else {
    return { ok: false };
  }
  return { ok: true, maximized: mainWindow.isMaximized() };
});

const EXPORT_MAX_CHARS = 512 * 1024;
ipcMain.handle('export-text', async (event, payload) => {
  if (!isTrustedSender(event)) return { ok: false, error: '当前页面无权导出。' };
  if (!payload || typeof payload !== 'object') return { ok: false, error: '导出内容格式不对。' };
  const content = typeof payload.content === 'string' ? payload.content : '';
  if (!content.trim()) return { ok: false, error: '没有可导出的内容。' };
  if (content.length > EXPORT_MAX_CHARS) return { ok: false, error: '导出内容过大。' };
  let name = typeof payload.suggestedName === 'string' ? path.basename(payload.suggestedName) : 'prompt.txt';
  name = name.replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').replace(/^\.+/, '').trim().slice(0, 120) || 'prompt.txt';
  try {
    const win = BrowserWindow.getFocusedWindow() || mainWindow;
    const res = await dialog.showSaveDialog(win, {
      title: '导出提示词',
      defaultPath: path.join(app.getPath('documents'), name),
      filters: [{ name: '文本文件', extensions: ['txt'] }],
    });
    if (res.canceled || !res.filePath) return { ok: true, canceled: true };
    let filePath = res.filePath;
    if (!path.extname(filePath)) filePath += '.txt';
    fs.writeFileSync(filePath, content, 'utf8');
    return { ok: true, path: filePath };
  } catch (e) {
    log('导出提示词失败 ' + redact(e && e.message));
    return { ok: false, error: '文件保存失败，请检查目标位置后重试。' };
  }
});

// ---------------------------------------------------------------------------
const gotLock = app.requestSingleInstanceLock();
log('单实例锁: ' + gotLock);
if (!gotLock) {
  log('已有实例在运行，本次退出');
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.setAppUserModelId('com.mutao.img2prompt');

  app.whenReady().then(async () => {
    try {
      const info = await startBackend();
      createWindow(info);
    } catch (e) {
      showFatal(e.message || String(e));
      app.quit();
    }
  });

  app.on('window-all-closed', () => app.quit());

  app.on('will-quit', () => {
    app.isQuitting = true;
    log('窗口关闭，程序正常退出');
    if (backend && !backend.killed) {
      try { backend.kill(); } catch (_) { /* ignore */ }
    }
  });

  app.on('before-quit', () => { app.isQuitting = true; });
}
