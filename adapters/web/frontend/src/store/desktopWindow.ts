import { desktopHost } from '../api/connection';
import { composerDrafts } from './composerModes';
import { useSettingsStore } from './settingsStore';
import { useChatStore } from './chatStore';
import { getActiveConversation } from './chatTypes';

let previous: { workspace: string; dirty: boolean; session: string | null } | undefined;

// The host needs a close guard even when the composer is hidden by Settings.
// The session ID is used only in memory to choose the window to alert.
export function reportWindowContext() {
  if (!desktopHost?.setContext) return;
  const { isAuthenticated, sessionWorkspaceName } = useSettingsStore.getState();
  const workspace = isAuthenticated ? sessionWorkspaceName : '';
  const session = isAuthenticated ? getActiveConversation(useChatStore.getState())?.sessionId || null : null;
  let dirty = false;
  if (isAuthenticated) {
    for (const draft of composerDrafts.values()) {
      if (draft.text.length || draft.attachments.length) { dirty = true; break; }
    }
  }
  if (previous?.workspace === workspace && previous.dirty === dirty && previous.session === session) return;
  previous = { workspace, dirty, session };
  desktopHost.setContext(workspace, dirty, session);
}
