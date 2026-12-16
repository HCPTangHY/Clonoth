// This entry file is added by the React Vite skeleton to mount the Clonoth web app.
// It imports the global Duties theme once and renders App inside React StrictMode for development checks.
// The purpose is to keep startup minimal while the real Supervisor connection is deferred.
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import App from './App';
import { android } from './api/android';
import { restoreMobileLogin } from './api/connection';
import { useSettingsStore } from './store/settingsStore';
import './styles/index.css';

async function start() {
  if (android) {
    if (!window.ClonothAndroid) {
      document.getElementById('root')!.textContent = '请更新 Android 系统 WebView 后重新打开 Clonoth。';
      return;
    }
    try { useSettingsStore.setState({ adminToken: await restoreMobileLogin() }); }
    catch { window.alert('无法读取已保存的登录凭据，请重新登录。'); }
  }
  createRoot(document.getElementById('root')!).render(<StrictMode><App /></StrictMode>);
}
void start();
