'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('api', {
  getNetworkInfo: () => ipcRenderer.invoke('get-network-info'),
  scanGateway: (args) => ipcRenderer.invoke('scan-gateway', args),
  testConnection: (args) => ipcRenderer.invoke('test-connection', args),
  inboxFetch: (args) => ipcRenderer.invoke('inbox-fetch', args),
  cloudInboxStart: () => ipcRenderer.invoke('cloud-inbox-start'),
  cloudInboxStatus: () => ipcRenderer.invoke('cloud-inbox-status'),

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

  startBackend: (args) => ipcRenderer.invoke('start-backend', args),
  stopBackend: () => ipcRenderer.invoke('stop-backend'),
  backendRunning: () => ipcRenderer.invoke('backend-running'),

  waStart: () => ipcRenderer.invoke('wa-start'),
  waStatus: () => ipcRenderer.invoke('wa-status'),
  waPending: () => ipcRenderer.invoke('wa-pending'),
  waApprove: (mobiles) => ipcRenderer.invoke('wa-approve', mobiles),
  waReject: (mobiles) => ipcRenderer.invoke('wa-reject', mobiles),

  onLog: (cb) => ipcRenderer.on('backend-log', (_e, payload) => cb(payload)),
  onBackendState: (cb) => ipcRenderer.on('backend-state', (_e, payload) => cb(payload)),
  onWaStatusChanged: (cb) => ipcRenderer.on('wa-status-changed', () => cb()),
  onWaPendingChanged: (cb) => ipcRenderer.on('wa-pending-changed', () => cb()),
  onInboxChanged: (cb) => ipcRenderer.on('inbox-changed', () => cb()),
});
