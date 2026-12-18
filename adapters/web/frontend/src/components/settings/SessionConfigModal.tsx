// [2026-06-01] Modal wrapper for session configuration.
// [2026-06-04] Refactored to use the shared Modal shell.
import { useState } from 'react';
import { SessionConfigPanel } from './SessionConfigPanel';
import { Modal } from '../common';

interface SessionConfigModalProps {
  sessionId: string;
  focus: 'node' | 'model' | 'workspace';
  child?: boolean;
  onClose: () => void;
}

const labels = { node: '节点', model: '模型', workspace: '工作区', workers: '设备' } as const;
type Section = keyof typeof labels;

export const SessionConfigModal = ({ sessionId, focus, child, onClose }: SessionConfigModalProps) => {
  const [section, setSection] = useState<Section>(focus);
  const [visitedDevices, setVisitedDevices] = useState(false);
  const existing = Boolean(sessionId && sessionId !== 'no-session');
  const sections: Section[] = ['node', 'model'];
  if (existing || focus === 'workspace') sections.push('workspace');
  if (existing && !child) sections.push('workers');
  return (
    <Modal onClose={onClose} open={true} title="会话配置">
      <div role="group" aria-label="配置分类" className="sticky top-0 z-10 flex border-b border-[var(--duties-border)] bg-[var(--duties-panel)] px-3">
        {sections.map(id => (
          <button key={id} type="button" aria-pressed={section === id}
            className={`h-11 flex-1 border-b-2 text-sm transition-colors duration-150 hover:text-[var(--duties-text)] focus-visible:ring-2 active:scale-[0.98] ${section === id
              ? 'border-[var(--duties-accent)] font-semibold text-[var(--duties-text)]'
              : 'border-transparent text-[var(--duties-tertiary)]'}`}
            onClick={() => {
              if (id === 'workers') setVisitedDevices(true);
              setSection(id);
            }}>
            {labels[id]}
          </button>
        ))}
      </div>
      <SessionConfigPanel inModal focus={section} sessionId={sessionId} keepWorkersMounted={visitedDevices && existing && !child} />
    </Modal>
  );
};
