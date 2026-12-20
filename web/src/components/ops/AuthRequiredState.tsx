import { KeyRound } from 'lucide-react';
import { useConnection } from '../../state/connection';

export interface AuthRequiredStateProps {
  title: string;
  description: string;
}

export function AuthRequiredState({ title, description }: AuthRequiredStateProps) {
  const { setAuthModalOpen } = useConnection();

  return (
    <div className="panel">
      <div className="empty-state">
        <KeyRound size={18} strokeWidth={1.5} className="text-muted" aria-hidden="true" />
        <p className="empty-state-title">{title}</p>
        <p className="empty-state-body">{description}</p>
        <button
          type="button"
          className="btn btn-primary btn-sm"
          onClick={() => setAuthModalOpen(true)}
        >
          Configure bearer token
        </button>
      </div>
    </div>
  );
}
