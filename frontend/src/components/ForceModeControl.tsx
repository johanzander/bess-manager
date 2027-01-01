import { useState } from 'react';
import { intentLabel } from '../utils/intent';
import { useForceMode } from './ForceModeContext';

const BUTTON = 'px-3 py-2 rounded-md border text-sm font-medium shadow-sm transition-colors';
const BUTTON_NEUTRAL =
  'bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-500 text-gray-700 dark:text-gray-200 hover:bg-gray-100 dark:hover:bg-gray-600';

export default function ForceModeControl() {
  const { state, setMode, clear } = useForceMode();
  const [pendingMode, setPendingMode] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);

  const apply = async (action: () => Promise<void>, failure: string) => {
    setSending(true);
    try {
      await action();
      setError(null);
    } catch (err) {
      console.error(failure, err);
      setError(failure);
    } finally {
      setSending(false);
      setPendingMode(null);
    }
  };

  if (!state) return null;

  return (
    <div className="bg-white dark:bg-gray-800 p-4 rounded-lg shadow space-y-3">
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-gray-900 dark:text-white">Force mode</h3>
          <p className="text-xs text-gray-500 dark:text-gray-400">
            Override the optimizer plan until you return to automatic
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {state.supportedModes.map((mode) => {
            const forced = state.active && state.mode === mode;
            return (
              <button
                key={mode}
                onClick={() => setPendingMode(mode)}
                aria-pressed={forced}
                className={`${BUTTON} ${
                  forced
                    ? 'bg-amber-600 border-amber-600 text-white hover:bg-amber-500'
                    : BUTTON_NEUTRAL
                }`}
              >
                {intentLabel(mode)}
              </button>
            );
          })}
          {state.active && (
            <button
              onClick={() => apply(clear, 'Failed to return to automatic')}
              disabled={sending}
              className={`disabled:opacity-50 ${BUTTON} ${BUTTON_NEUTRAL}`}
            >
              Return to automatic
            </button>
          )}
        </div>
      </div>
      {pendingMode && (
        <div className="bg-yellow-50 dark:bg-yellow-900/20 border border-yellow-300 dark:border-yellow-700 rounded-lg p-4">
          <p className="text-sm text-yellow-800 dark:text-yellow-300 font-medium">
            Force {intentLabel(pendingMode)}?
          </p>
          <p className="text-xs text-gray-600 dark:text-gray-400 mt-1">
            The optimizer plan is overridden until you return to automatic. Selling to Grid and
            Charging from Grid run at up to maximum power until cleared. Fuse protection applies
            only as far as your inverter supports it.
          </p>
          <div className="flex gap-2 mt-3">
            <button
              onClick={() => setPendingMode(null)}
              className="px-3 py-1.5 text-xs text-gray-600 dark:text-gray-400 bg-gray-200 dark:bg-gray-700 rounded hover:bg-gray-300 dark:hover:bg-gray-600"
            >
              Cancel
            </button>
            <button
              onClick={() => apply(() => setMode(pendingMode), 'Failed to set force mode')}
              disabled={sending}
              className="disabled:opacity-50 px-3 py-1.5 text-xs text-white bg-amber-600 rounded hover:bg-amber-500"
            >
              Force {intentLabel(pendingMode)}
            </button>
          </div>
        </div>
      )}
      {error && <p className="text-xs text-red-600 dark:text-red-400">{error}</p>}
    </div>
  );
}
