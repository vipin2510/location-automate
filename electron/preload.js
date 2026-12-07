'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('api', {
  getNetworkInfo: () => ipcRenderer.invoke('get-network-info'),
  scanGateway: (args) => ipcRenderer.invoke('scan-gateway', args),
  testConnection: (args) => ipcRenderer.invoke('test-connection', args),

  loadConfig: () => ipcRenderer.invoke('load-config'),
  saveConfig: (args) => ipcRenderer.invoke('save-config', args),

  loadCsv: () => ipcRenderer.invoke('load-csv'),
  saveCsv: (rows) => ipcRenderer.invoke('save-csv', rows),
  resetRows: (indices) => ipcRenderer.invoke('reset-rows', indices),
  loadOperators: () => ipcRenderer.invoke('load-operators'),
  saveOperators: (rows) => ipcRenderer.invoke('save-operators', rows),
  lookupOperator: (number) => ipcRenderer.invoke('lookup-operator', number),
  exportCsv: (rows) => ipcRenderer.invoke('export-csv', rows),
  copyText: (text) => ipcRenderer.invoke('copy-text', text),
  openExternal: (url) => ipcRenderer.invoke('open-external', url),
  openWorkflowDashboard: () => ipcRenderer.invoke('open-workflow-dashboard'),

  startBackend: (args) => ipcRenderer.invoke('start-backend', args),
  stopBackend: () => ipcRenderer.invoke('stop-backend'),
  backendRunning: () => ipcRenderer.invoke('backend-running'),

  onLog: (cb) => ipcRenderer.on('backend-log', (_e, payload) => cb(payload)),
  onBackendState: (cb) => ipcRenderer.on('backend-state', (_e, payload) => cb(payload)),
});
