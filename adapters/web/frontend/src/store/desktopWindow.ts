import { desktopHost } from '../api/connection';
import { composerDrafts } from './composerModes';
import { useSettingsStore } from './settingsStore';

let previous: { workspace: string; dirty: boolean } | undefined;

// The host needs a close guard even when the composer is hidden by Settings.
// Only the workspace and the presence of a draft cross the desktop bridge.
export function reportWindowContext() {
  if (!desktopHost?.setContext) return;
  const { isAuthenticated, sessionWorkspaceName } = useSettingsStore.getState();
  const workspace = isAuthenticated ? sessionWorkspaceName : '';
  let dirty = false;
  if (isAuthenticated) {
    for (const draft of composerDrafts.values()) {
      if (draft.text.length || draft.attachments.length) { dirty = true; break; }
    }
  }
  if (previous?.workspace === workspace && previous.dirty === dirty) return;
  previous = { workspace, dirty };
  desktopHost.setContext(workspace, dirty);
}
