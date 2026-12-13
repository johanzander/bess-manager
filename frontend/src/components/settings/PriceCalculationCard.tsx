import { useEffect, useId, useRef, useState } from 'react';
import { SectionCard } from './FormHelpers';
import { PriceAdjustmentWindowsEditor } from './PriceAdjustmentWindowsEditor';
import type { ElectricitySettings } from '../../types';
import {
  PRICING_DISPLAY_PRECISION,
  PRICING_MONTHS,
  buildPricePreview,
  formatPriceForDisplay,
  generateBuyFormula,
  generateBuyFormulas,
  generateSellFormula,
  generateSellFormulas,
  hasSeasonalWindows,
  isWindowInMonth,
  vatMultiplierToPercent,
  vatPercentToMultiplier,
} from '../../utils/priceCalculation';
import type { BasePriceFormula, PriceFormulaBlock } from '../../utils/priceCalculation';

type EditablePriceSettings = Pick<
  ElectricitySettings,
  | 'area'
  | 'spotMultiplier'
  | 'markupRate'
  | 'vatMultiplier'
  | 'additionalCosts'
  | 'taxReduction'
  | 'exportSpotMultiplier'
  | 'exportVatMultiplier'
  | 'exportAdditionalCosts'
  | 'exportTimeWindows'
  | 'importTimeWindows'
>;

interface Props {
  settings: EditablePriceSettings;
  currency: string;
  onChange: (updates: Partial<EditablePriceSettings>) => void;
}

interface PriceNumberFieldProps {
  label: string;
  ariaLabel?: string;
  value: number;
  onChange: (value: number) => void;
  helperText?: string;
  unit?: string;
  min?: number;
  max?: number;
  displayValue?: number;
}

export function PriceNumberField({
  label,
  ariaLabel,
  value,
  onChange,
  helperText,
  unit,
  min,
  max,
  displayValue,
}: PriceNumberFieldProps) {
  const errorId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const currentValue = displayValue ?? value;
  const [draft, setDraft] = useState(String(currentValue));
  const [error, setError] = useState('');

  useEffect(() => {
    setDraft(String(currentValue));
    setError('');
  }, [currentValue]);

  useEffect(() => {
    inputRef.current?.setCustomValidity(error);
  }, [error]);

  const handleChange = (raw: string) => {
    setDraft(raw);
    if (raw.trim() === '' || !Number.isFinite(Number(raw))) {
      setError('Enter a number.');
      return;
    }

    const parsed = Number(raw);
    if (min !== undefined && parsed < min) {
      setError(`Enter a value of at least ${min}.`);
      return;
    }
    if (max !== undefined && parsed > max) {
      setError(`Enter a value no greater than ${max}.`);
      return;
    }

    setError('');
    onChange(parsed);
  };

  return (
    <label className="block">
      <span className="block text-xs font-medium text-gray-700 dark:text-gray-300 sm:min-h-8 md:min-h-0">
        {label}
        {unit && <span className="text-gray-500 dark:text-gray-400"> ({unit})</span>}
      </span>
      <input
        ref={inputRef}
        type="text"
        inputMode="decimal"
        value={draft}
        aria-label={ariaLabel ?? label}
        aria-invalid={Boolean(error)}
        aria-describedby={error ? errorId : undefined}
        onChange={event => handleChange(event.target.value)}
        className={`mt-1 block w-full rounded-lg border px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 ${
          error
            ? 'border-red-500 bg-white dark:bg-gray-700 text-gray-900 dark:text-white'
            : 'border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-900 dark:text-white'
        }`}
      />
      {helperText && (
        <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{helperText}</p>
      )}
      {error && (
        <span id={errorId} role="alert" className="mt-1 block text-xs text-red-600 dark:text-red-400">
          {error}
        </span>
      )}
    </label>
  );
}

function PriceFormulaLabel({ side }: { side: 'buy' | 'sell' }) {
  return (
    <span className="w-20 sm:w-28 shrink-0 font-semibold text-gray-900 dark:text-white">
      {side === 'buy' ? 'Buy' : 'Sell'}
    </span>
  );
}

function CompactPriceFormula({ side, formula }: {
  side: 'buy' | 'sell';
  formula: BasePriceFormula;
}) {
  return (
    <div className="flex gap-4 rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-900/70 px-3 py-2 text-xs">
      <PriceFormulaLabel side={side} />
      <p
        data-testid={`${side}-formula`}
        className="min-w-0 font-mono text-gray-700 dark:text-gray-300 break-words [overflow-wrap:anywhere]"
      >
        {formula.calculation}
      </p>
    </div>
  );
}

function PriceFormulaBreakdown({ side, formulas }: {
  side: 'buy' | 'sell';
  formulas: PriceFormulaBlock[];
}) {
  return (
    <div
      data-testid={`${side}-formulas`}
      className="rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-900/70 px-3 py-2 text-xs"
    >
      <div className="flex gap-4">
        <PriceFormulaLabel side={side} />
        <span className="font-semibold text-gray-900 dark:text-white">Calculation</span>
      </div>
      {formulas.map(block => (
        <div
          key={`${block.start}-${block.end}-${block.monthLabel ?? ''}`}
          className="mt-2 flex gap-4 border-t border-gray-200 dark:border-gray-700 pt-2"
        >
          <div className="w-20 sm:w-28 shrink-0">
            <span className="block font-semibold text-gray-900 dark:text-white">
              {block.start} – {block.end}
            </span>
            {block.monthLabel && (
              <span className="mt-0.5 block text-[10px] text-gray-500 dark:text-gray-400">
                {block.monthLabel}
              </span>
            )}
          </div>
          <div className="min-w-0 space-y-1 font-mono text-gray-700 dark:text-gray-300">
            {block.ranges.map(range => (
              <p key={range.condition} className="break-words [overflow-wrap:anywhere]">
                {range.condition !== 'all spot prices' && `${range.condition}: `}
                {range.calculation}
              </p>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

function PricePreviewTable({ settings, currency, side }: {
  settings: EditablePriceSettings;
  currency: string;
  side: 'buy' | 'sell';
}) {
  const [previewMonth, setPreviewMonth] = useState(() => new Date().getMonth() + 1);
  const previewMonthLabelId = useId();
  const windowsKey = side === 'buy' ? 'importTimeWindows' : 'exportTimeWindows';
  const windows = settings[windowsKey];
  const showPreviewMonth = hasSeasonalWindows(windows);
  const previewSettings = showPreviewMonth
    ? { ...settings, [windowsKey]: windows.filter(window => isWindowInMonth(window, previewMonth)) }
    : settings;
  const { timeBlocks, rows } = buildPricePreview(previewSettings, side);
  const label = side === 'buy' ? 'Buy' : 'Sell';
  return (
    <section className="space-y-2" aria-label={`${label} price preview`}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h5 className="text-sm font-semibold text-gray-900 dark:text-white">Preview</h5>
        <p className="text-xs text-gray-500 dark:text-gray-400">{currency}/kWh</p>
      </div>
      {showPreviewMonth && (
        <div role="group" aria-labelledby={previewMonthLabelId}>
          <p id={previewMonthLabelId} className="mb-1.5 text-xs font-medium text-gray-700 dark:text-gray-300">
            Preview month
          </p>
          <div className="grid grid-cols-4 gap-1.5 sm:grid-cols-6 lg:grid-cols-12">
            {PRICING_MONTHS.map((name, index) => {
              const month = index + 1;
              const selected = previewMonth === month;
              return (
                <button
                  key={name}
                  type="button"
                  aria-label={name}
                  aria-pressed={selected}
                  onClick={() => setPreviewMonth(month)}
                  className={`rounded-md border py-2 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 ${
                    selected
                      ? 'border-blue-700 bg-blue-700 text-white dark:border-blue-800 dark:bg-blue-800'
                      : 'border-gray-200 bg-gray-50 text-gray-700 hover:bg-gray-100 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700'
                  }`}
                >
                  {name.slice(0, 3)}
                </button>
              );
            })}
          </div>
        </div>
      )}
      <div className="overflow-x-auto rounded-lg border border-gray-200 dark:border-gray-700">
        <table aria-label={`${label} price preview in ${currency} per kWh`} className="min-w-max w-full text-xs">
          <thead className="bg-gray-50 dark:bg-gray-900/70">
            <tr>
              <th scope="col" className="px-3 py-2 text-left font-medium text-gray-500 dark:text-gray-400">Spot</th>
              <th scope="col" className="px-3 py-2 text-right font-medium text-gray-900 dark:text-white">Base</th>
              {timeBlocks.map(({ start, end }) => (
                <th scope="col" key={start} className="px-3 py-2 text-right font-medium text-gray-900 dark:text-white">
                  {start} – {end}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100 dark:divide-gray-700 font-mono">
            {rows.map(row => (
              <tr key={row.spot} className="text-gray-700 dark:text-gray-300">
                <td className="px-3 py-2 whitespace-nowrap">
                  {formatPriceForDisplay(row.spot, PRICING_DISPLAY_PRECISION)}
                </td>
                <td className="px-3 py-2 whitespace-nowrap text-right">
                  {formatPriceForDisplay(row.basePrice, PRICING_DISPLAY_PRECISION)}
                </td>
                {row.pricesByTimeBlock.map((price, index) => (
                  <td key={timeBlocks[index].start} className="px-3 py-2 whitespace-nowrap text-right">
                    {formatPriceForDisplay(price, PRICING_DISPLAY_PRECISION)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function PriceCalculationCard({ settings, currency, onChange }: Props) {
  const previewSettings = {
    ...settings,
    importTimeWindows: settings.importTimeWindows.filter(window => window.start && window.end),
    exportTimeWindows: settings.exportTimeWindows.filter(window => window.start && window.end),
  };
  return (
    <SectionCard
      title="Price Calculation"
      description="Calculate your actual electricity costs from spot prices, fees and taxes."
    >
      <div className="space-y-5">
        <section className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h4 className="text-sm font-semibold text-blue-700 dark:text-blue-300">Buy price</h4>
            <p className="text-xs text-gray-500 dark:text-gray-400">What you pay per kWh imported</p>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <PriceNumberField
              label="Supplier markup"
              value={settings.markupRate}
              onChange={markupRate => onChange({ markupRate })}
              unit={`${currency}/kWh, excl. VAT`}
              helperText="Supplier markup is per kWh and excludes VAT."
            />
            <PriceNumberField
              label="Energy tax & per-kWh grid fees"
              ariaLabel="Buy energy tax & per-kWh grid fees"
              value={settings.additionalCosts}
              onChange={additionalCosts => onChange({ additionalCosts })}
              unit={`${currency}/kWh, incl. VAT`}
            />
            <PriceNumberField
              label="VAT"
              ariaLabel="Import VAT"
              value={settings.vatMultiplier}
              displayValue={Number(vatMultiplierToPercent(settings.vatMultiplier).toFixed(4))}
              onChange={percent => onChange({ vatMultiplier: vatPercentToMultiplier(percent) })}
              unit="%"
              min={0}
              helperText="Shown as a percentage; enter 25 for 25% VAT."
            />
            <PriceNumberField
              label="Spot multiplier"
              ariaLabel="Buy spot multiplier"
              value={settings.spotMultiplier}
              onChange={spotMultiplier => onChange({ spotMultiplier })}
              unit="factor"
            />
          </div>
          <PriceAdjustmentWindowsEditor
            direction="import"
            windows={settings.importTimeWindows}
            currency={currency}
            onChange={importTimeWindows => onChange({ importTimeWindows })}
          />
          {previewSettings.importTimeWindows.length > 0 ? (
            <PriceFormulaBreakdown side="buy" formulas={generateBuyFormulas(previewSettings)} />
          ) : (
            <CompactPriceFormula side="buy" formula={generateBuyFormula(settings)} />
          )}
          <PricePreviewTable settings={previewSettings} currency={currency} side="buy" />
        </section>

        <section className="space-y-3 border-t border-gray-200 dark:border-gray-700 pt-5">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h4 className="text-sm font-semibold text-green-700 dark:text-green-300">Sell price</h4>
            <p className="text-xs text-gray-500 dark:text-gray-400">What you receive per kWh exported</p>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <PriceNumberField
              label="Export fee / compensation"
              value={settings.taxReduction}
              onChange={taxReduction => onChange({ taxReduction })}
              unit={`${currency}/kWh, excl. VAT`}
              helperText="Negative = deducted by supplier. Positive = paid on top."
            />
            <PriceNumberField
              label="Energy tax & per-kWh grid fees"
              ariaLabel="Sell energy tax & per-kWh grid fees"
              value={settings.exportAdditionalCosts}
              onChange={exportAdditionalCosts => onChange({ exportAdditionalCosts })}
              unit={`${currency}/kWh, incl. VAT`}
            />
            <PriceNumberField
              label="VAT"
              ariaLabel="Export VAT"
              value={settings.exportVatMultiplier}
              displayValue={Number(vatMultiplierToPercent(settings.exportVatMultiplier).toFixed(4))}
              onChange={percent => onChange({ exportVatMultiplier: vatPercentToMultiplier(percent) })}
              unit="%"
              min={0}
              helperText="Shown as a percentage; enter 25 for 25% VAT."
            />
            <PriceNumberField
              label="Spot multiplier"
              ariaLabel="Sell spot multiplier"
              value={settings.exportSpotMultiplier}
              onChange={exportSpotMultiplier => onChange({ exportSpotMultiplier })}
              unit="factor"
            />
          </div>
          <PriceAdjustmentWindowsEditor
            direction="export"
            windows={settings.exportTimeWindows}
            currency={currency}
            onChange={exportTimeWindows => onChange({ exportTimeWindows })}
          />
          {previewSettings.exportTimeWindows.length > 0 ? (
            <PriceFormulaBreakdown side="sell" formulas={generateSellFormulas(previewSettings)} />
          ) : (
            <CompactPriceFormula side="sell" formula={generateSellFormula(settings)} />
          )}
          <PricePreviewTable settings={previewSettings} currency={currency} side="sell" />
        </section>
      </div>
    </SectionCard>
  );
}
