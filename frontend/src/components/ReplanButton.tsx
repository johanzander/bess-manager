import { useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { replanNow } from '../api/scheduleApi';

interface ReplanButtonProps {
  onReplanned: () => void;
}

type ReplanStatus = 'idle' | 'running' | 'done' | 'failed';

export default function ReplanButton({ onReplanned }: ReplanButtonProps) {
  const [status, setStatus] = useState<ReplanStatus>('idle');
  const running = status === 'running';

  const handleClick = async () => {
    setStatus('running');
    try {
      await replanNow();
    } catch (err) {
      console.error('Replan failed:', err);
      setStatus('failed');
      return;
    }
    setStatus('done');
    onReplanned();
  };

  return (
    <div className="flex flex-wrap items-center gap-3 mt-3">
      <button
        onClick={handleClick}
        disabled={running}
        title="Rebuild the plan from current prices, forecasts and battery level"
        className="inline-flex items-center gap-2 px-3 py-2 rounded-md text-sm font-medium text-gray-700 dark:text-gray-200 bg-gray-100 dark:bg-gray-700 hover:bg-gray-200 dark:hover:bg-gray-600 disabled:opacity-50 transition-colors"
      >
        <RefreshCw className={`h-4 w-4 ${running ? 'animate-spin' : ''}`} aria-hidden="true" />
        {running ? 'Replanning…' : 'Replan now'}
      </button>
      <span role="status" className="text-sm">
        {status === 'done' && (
          <span className="text-green-600 dark:text-green-400">Plan updated</span>
        )}
        {status === 'failed' && (
          <span className="text-red-600 dark:text-red-400">
            Replan failed. Check the add-on log.
          </span>
        )}
      </span>
    </div>
  );
}
