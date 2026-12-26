// 预加载脚本：只把"取会话 token / 选文件"这几件小事暴露给页面，
// 页面拿不到 Node，也就动不了系统。
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktop', {
  // 会话 token 不再经页面 URL 传递；主进程只对应用自身 origin 的页面返回
  getToken: () => ipcRenderer.invoke('app-token'),
  pickModelFile: () => ipcRenderer.invoke('pick-model-file'),
  pickConfigFile: () => ipcRenderer.invoke('pick-config-file'),
  pickModelDirectory: () => ipcRenderer.invoke('pick-model-directory'),
  windowControl: (action) => ipcRenderer.invoke('window-control', action),
  onWindowState: (callback) => {
    if (typeof callback !== 'function') return;
    ipcRenderer.on('window-maximized', (_event, maximized) => callback(!!maximized));
  },
  exportText: (payload) => ipcRenderer.invoke('export-text', payload),
  isDesktop: true,
});
