import { useEffect, useId, useRef, useState } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import type { PriceAdjustmentWindow, PriceAdjustmentWindowOperator } from '../../types';
import { PRICING_MONTHS } from '../../utils/priceCalculation';

interface Props {
  direction: 'import' | 'export';
  windows: PriceAdjustmentWindow[];
  currency: string;
  onChange: (windows: PriceAdjustmentWindow[]) => void;
}

const EMPTY_WINDOW: PriceAdjustmentWindow = {
  start: '00:00',
  end: '00:00',
  spotFactor: 0,
  amount: 0,
  op: 'any',
  threshold: 0,
};

function WindowNumberField({
  label,
  ariaLabel,
  value,
  onChange,
  unit,
  hideLabel = false,
}: {
  label: string;
  ariaLabel: string;
  value: number;
  onChange: (value: number) => void;
  unit?: string;
  hideLabel?: boolean;
}) {
  const errorId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const [draft, setDraft] = useState(String(value));
  const [error, setError] = useState('');

  useEffect(() => {
    setDraft(String(value));
    setError('');
  }, [value]);

  useEffect(() => {
    inputRef.current?.setCustomValidity(error);
  }, [error]);

  const update = (raw: string) => {
    setDraft(raw);
    if (raw.trim() === '' || !Number.isFinite(Number(raw))) {
      setError('Enter a number.');
      return;
    }

    setError('');
    onChange(Number(raw));
  };

  return (
    <label className="block min-w-0">
      <span className={hideLabel ? 'sr-only' : 'text-xs font-medium text-gray-700 dark:text-gray-300'}>
        {label}
        {unit && <span className="text-[10px] text-gray-500 dark:text-gray-400"> ({unit})</span>}
      </span>
      <input
        ref={inputRef}
        type="text"
        inputMode="decimal"
        value={draft}
        aria-label={ariaLabel}
        aria-invalid={Boolean(error)}
        aria-describedby={error ? errorId : undefined}
        onChange={event => update(event.target.value)}
        className={`mt-1 block w-full rounded-lg border px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 ${
          error
            ? 'border-red-500 bg-white dark:bg-gray-700 text-gray-900 dark:text-white'
            : 'border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-900 dark:text-white'
        }`}
      />
      {error && (
        <span
          id={errorId}
          role="alert"
          className="mt-1 block text-xs text-red-600 dark:text-red-400"
        >
          {error}
        </span>
      )}
    </label>
  );
}

export function PriceAdjustmentWindowsEditor({ direction, windows, currency, onChange }: Props) {
  const price = direction === 'import' ? 'buy' : 'sell';
  const windowLabel = direction === 'import' ? 'Import window' : 'Export window';
  const nextRowId = useRef(0);
  const [rowIds, setRowIds] = useState(() => windows.map(() => nextRowId.current++));

  useEffect(() => {
    setRowIds(current => {
      if (current.length === windows.length) return current;
      return windows.map((_, index) => current[index] ?? nextRowId.current++);
    });
  }, [windows.length]);

  const updateWindow = (index: number, patch: Partial<PriceAdjustmentWindow>) => {
    onChange(windows.map((window, windowIndex) =>
      windowIndex === index ? { ...window, ...patch } : window,
    ));
  };

  const addWindow = () => {
    setRowIds(current => [...current, nextRowId.current++]);
    onChange([...windows, { ...EMPTY_WINDOW }]);
  };

  const removeWindow = (index: number) => {
    setRowIds(current => current.filter((_, rowIndex) => rowIndex !== index));
    onChange(windows.filter((_, windowIndex) => windowIndex !== index));
  };

  return (
    <div
      data-testid={`${direction}-price-adjustment-windows-editor`}
      className="overflow-hidden rounded-lg border border-gray-200 dark:border-gray-600"
    >
      <div className="space-y-1 px-3 py-3">
        <h5 className="text-sm font-semibold text-gray-900 dark:text-white">Time window adjustments</h5>
        <p className="text-xs text-gray-500 dark:text-gray-400">
          Adjusts the base {price} price before VAT for a specified time window.
        </p>
        <p className="text-xs text-gray-500 dark:text-gray-400">
          A start time later than the end time crosses midnight. Matching start and end times means all day.
          The end time is exclusive. Negative amount adjustments reduce the {price} price.
        </p>
      </div>
      {windows.length === 0 && (
        <p className="border-t border-gray-200 dark:border-gray-700 px-3 py-3 text-xs text-gray-500 dark:text-gray-400">
          No {direction} windows configured.
        </p>
      )}
      {windows.map((window, index) => {
        const number = index + 1;
        const selectedMonths = window.months ?? [];
        const selectedMonthNames = PRICING_MONTHS.filter((_, i) => selectedMonths.includes(i + 1));
        const monthSummary = selectedMonthNames.length === 0 || selectedMonthNames.length === PRICING_MONTHS.length
          ? 'All year'
          : selectedMonthNames.map(month => month.slice(0, 3)).join(', ');
        return (
          <fieldset
            key={rowIds[index]}
            data-testid={`${direction}-time-window-row-${rowIds[index]}`}
            className="min-w-0 space-y-3 border-t border-gray-200 dark:border-gray-700 p-3"
          >
            <legend className="sr-only">{windowLabel} {number}</legend>
            <div className="grid grid-cols-1 sm:grid-cols-4 items-end gap-2">
              <label className="block min-w-0">
                <span className="text-xs font-medium text-gray-700 dark:text-gray-300">From</span>
                <input
                  type="time"
                  required
                  aria-label={`From (window ${number})`}
                  aria-invalid={!window.start}
                  value={window.start}
                  onChange={event => updateWindow(index, { start: event.target.value })}
                  className="mt-1 block w-full min-w-0 rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-900 dark:text-white px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
                {!window.start && <span role="alert" className="text-xs text-red-600 dark:text-red-400">Enter a start time.</span>}
              </label>
              <label className="block min-w-0">
                <span className="text-xs font-medium text-gray-700 dark:text-gray-300">Until</span>
                <input
                  type="time"
                  required
                  aria-label={`Until (window ${number})`}
                  aria-invalid={!window.end}
                  value={window.end}
                  onChange={event => updateWindow(index, { end: event.target.value })}
                  className="mt-1 block w-full min-w-0 rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-900 dark:text-white px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
                {!window.end && <span role="alert" className="text-xs text-red-600 dark:text-red-400">Enter an end time.</span>}
              </label>
              <WindowNumberField
                label="+ Spot factor"
                ariaLabel={`+ Spot factor (window ${number})`}
                value={window.spotFactor}
                onChange={spotFactor => updateWindow(index, { spotFactor })}
                unit="factor"
              />
              <WindowNumberField
                label="+ Amount"
                ariaLabel={`+ Amount (window ${number})`}
                value={window.amount}
                onChange={amount => updateWindow(index, { amount })}
                unit={`${currency}/kWh, excl. VAT`}
              />
            </div>
            <div className="flex items-end gap-2">
              <label className="block min-w-0 flex-1">
                <span className="text-xs font-medium text-gray-700 dark:text-gray-300">
                  Only when spot is
                  <span className="text-gray-500 dark:text-gray-400"> ({currency}/kWh, excl. VAT)</span>
                </span>
                <select
                  aria-label={`Only when spot is (window ${number})`}
                  value={window.op}
                  onChange={event =>
                    updateWindow(index, { op: event.target.value as PriceAdjustmentWindowOperator })
                  }
                  className="mt-1 block w-full min-w-0 rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-900 dark:text-white px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  <option value="any">Any price</option>
                  <option value="gt">&gt; (greater than)</option>
                  <option value="ge">≥ (greater than or equal to)</option>
                  <option value="eq">= (equal to)</option>
                  <option value="lt">&lt; (less than)</option>
                  <option value="le">≤ (less than or equal to)</option>
                </select>
              </label>
              {window.op !== 'any' && (
                <div className="w-24 shrink-0">
                  <WindowNumberField
                    label="Spot price threshold"
                    ariaLabel={`Spot price threshold (window ${number})`}
                    value={window.threshold}
                    onChange={threshold => updateWindow(index, { threshold })}
                    unit={`${currency}/kWh`}
                    hideLabel
                  />
                </div>
              )}
              <button
                type="button"
                onClick={() => removeWindow(index)}
                aria-label={`Remove ${direction} window ${number}`}
                className="shrink-0 rounded-lg border border-gray-300 dark:border-gray-600 p-2.5 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
              >
                <Trash2 size={16} aria-hidden="true" />
              </button>
            </div>
            <details className="text-xs text-gray-700 dark:text-gray-300">
              <summary className="cursor-pointer font-medium">
                {`Months: ${monthSummary}`}
              </summary>
              <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
                {PRICING_MONTHS.map((name, monthIndex) => {
                  const month = monthIndex + 1;
                  const checked = selectedMonths.includes(month);
                  return (
                    <label key={name} className="flex items-center gap-2">
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => updateWindow(index, {
                          months: checked
                            ? selectedMonths.filter(value => value !== month)
                            : [...selectedMonths, month].sort((a, b) => a - b),
                        })}
                        className="rounded border-gray-300 dark:border-gray-600 dark:bg-gray-700"
                      />
                      {name}
                    </label>
                  );
                })}
              </div>
              <p className="mt-2 text-gray-500 dark:text-gray-400">Selecting all months or none means all year.</p>
            </details>
          </fieldset>
        );
      })}
      <div className="border-t border-gray-200 dark:border-gray-700 p-3">
        <button
          type="button"
          onClick={addWindow}
          className="inline-flex items-center gap-2 rounded-lg border border-dashed border-gray-400 dark:border-gray-600 px-3 py-2 text-xs font-medium text-gray-900 dark:text-white hover:bg-gray-50 dark:hover:bg-gray-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
        >
          <Plus size={16} aria-hidden="true" />
          Add time window
        </button>
      </div>
    </div>
  );
}
