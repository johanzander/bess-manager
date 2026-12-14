import React from 'react';
import { numField, txtInput, radioGroup, toggle, SectionCard } from './FormHelpers';
import { PriceCalculationCard } from './PriceCalculationCard';
import type { ElectricitySettings } from '../../types';

export interface PricingForm {
  currency: string;
  provider: string;
  nordpoolConfigEntryId: string;
  nordpoolEntity: string;
  octopusImportTodayEntity: string;
  octopusImportTomorrowEntity: string;
  octopusExportTodayEntity: string;
  octopusExportTomorrowEntity: string;
  octopusFreeImportPrice: number;
  octopusPowerUpCalendarEntity: string;
  octopusPowerDownEnabled: boolean;
  octopusPowerDownCalendarEntity: string;
  octopusPowerDownExportKw: number;
  octopusPowerDownExportMinutes: number;
  octopusPowerDownEventsEntity: string;
  entsoeEntity: string;
  area: string;
  markupRate: number;
  vatMultiplier: number;
  additionalCosts: number;
  taxReduction: number;
  spotMultiplier: number;
  exportSpotMultiplier: number;
  /** 24 hourly grid fees (VAT-incl.) added to the buy price; [] = off (#861). */
  gridTariffHourly: number[];
  /** 24 hourly fees used Apr–Sep instead of gridTariffHourly; [] = unused. */
  gridTariffSummerHourly: number[];
  exportVatMultiplier?: number;
  exportAdditionalCosts?: number;
  exportTimeWindows?: ElectricitySettings['exportTimeWindows'];
  importTimeWindows?: ElectricitySettings['importTimeWindows'];
}

const TARIFF_HOURS = Array.from({ length: 24 }, (_, h) => h);

function tariffGrid(
  label: string,
  values: number[],
  onChange: (_: number[]) => void,
) {
  return (
    <div className="space-y-1">
      <span className="text-sm font-medium text-gray-700 dark:text-gray-300">{label}</span>
      <div className="grid grid-cols-4 sm:grid-cols-6 gap-2">
        {TARIFF_HOURS.map(h => {
          const hh = String(h).padStart(2, '0');
          return (
            <label key={h} className="block">
              <span className="text-[11px] text-gray-500 dark:text-gray-400">{hh}:00</span>
              <input
                type="number"
                min={0}
                step="any"
                aria-label={`${label} ${hh}:00`}
                value={values[h]}
                onChange={e => {
                  const n = parseFloat(e.target.value);
                  if (Number.isNaN(n)) return;
                  const next = [...values];
                  next[h] = n;
                  onChange(next);
                }}
                className="block w-full rounded-md border px-2 py-1 text-sm bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600 text-gray-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </label>
          );
        })}
      </div>
    </div>
  );
}

interface Props {
  form: PricingForm;
  onChange: (f: PricingForm) => void;
  calculationFormRef?: React.Ref<HTMLFormElement>;
  /** Set when HA has the Power Down calendar entity disabled — same shape as
   * the setup wizard's powerUpCalendarDisabledBy notice. */
  powerDownCalendarDisabledBy?: string;
}

export function PricingFormSection({ form, onChange, calculationFormRef, powerDownCalendarDisabledBy }: Props) {
  const isOctopus = form.provider === 'octopus';
  const currency = isOctopus ? 'GBP' : form.currency;

  const tariffEnabled = form.gridTariffHourly.length > 0;
  const seasonal = form.gridTariffSummerHourly.length > 0;

  return (
    <div className="space-y-3">
      <SectionCard
        title="Price Source"
        description="Configure where to fetch your electricity prices from. Choose your provider and the relevant Home Assistant entities."
      >
        {radioGroup(
          'Provider',
          [
            { value: 'nordpool_official', label: 'Nord Pool (official HA integration)' },
            { value: 'nordpool_hacs', label: 'Nord Pool (HACS custom sensor)' },
            { value: 'octopus', label: 'Octopus Energy' },
            { value: 'entsoe', label: 'ENTSO-e / Belpex (Transparency Platform)' },
          ],
          form.provider,
          v => onChange({ ...form, provider: v }),
        )}

        {form.provider === 'nordpool_official' && (
          <div className="space-y-3">
            {txtInput('Config Entry ID', form.nordpoolConfigEntryId,
              v => onChange({ ...form, nordpoolConfigEntryId: v }), 'Auto-detected…')}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              {txtInput('Price Area', form.area, () => {}, 'Auto-detected…', { readOnly: true })}
              {txtInput('Currency', form.currency,
                v => onChange({ ...form, currency: v }), 'Auto-detected…',
                { readOnly: !!(form.area && form.area.length <= 5 && form.currency) })}
            </div>
          </div>
        )}

        {form.provider === 'nordpool_hacs' && (
          <div className="space-y-3">
            {txtInput('Sensor', form.nordpoolEntity,
              v => onChange({ ...form, nordpoolEntity: v }), 'sensor.nordpool_…')}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              {txtInput('Price Area', form.area, () => {}, 'Auto-detected…', { readOnly: true })}
              {txtInput('Currency', form.currency,
                v => onChange({ ...form, currency: v }), 'Auto-detected…',
                { readOnly: !!(form.area && form.area.length <= 5 && form.currency) })}
            </div>
          </div>
        )}

        {isOctopus && (
          <div className="space-y-3">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              {txtInput('Import today', form.octopusImportTodayEntity,
                v => onChange({ ...form, octopusImportTodayEntity: v }))}
              {txtInput('Import tomorrow', form.octopusImportTomorrowEntity,
                v => onChange({ ...form, octopusImportTomorrowEntity: v }))}
              {txtInput('Export today', form.octopusExportTodayEntity,
                v => onChange({ ...form, octopusExportTodayEntity: v }))}
              {txtInput('Export tomorrow', form.octopusExportTomorrowEntity,
                v => onChange({ ...form, octopusExportTomorrowEntity: v }))}
            </div>
            <div className="pt-2 border-t border-gray-200 dark:border-gray-700 space-y-3">
              <p className="text-sm font-medium text-gray-700 dark:text-gray-200">
                Octoplus free power windows
              </p>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                {txtInput('Free power calendar', form.octopusPowerUpCalendarEntity,
                  v => onChange({ ...form, octopusPowerUpCalendarEntity: v }),
                  'calendar.octopus_energy_…_octoplus_power_up')}
                {numField('Price during free windows', form.octopusFreeImportPrice,
                  v => onChange({ ...form, octopusFreeImportPrice: v }),
                  { unit: 'GBP/kWh', min: 0, step: 0.001 })}
              </div>
              <p className="text-xs text-gray-500 dark:text-gray-400">
                The Octopus Energy integration's Octoplus power-up calendar, disabled
                by default in Home Assistant — enable it there first. Leave empty to
                disable. Octopus doesn't distinguish Power Up sessions from Weekend
                Happy Hours in the calendar, so set a small non-zero price to stay
                conservative.
              </p>
            </div>
            <div className="pt-2 border-t border-gray-200 dark:border-gray-700 space-y-3">
              <p className="text-sm font-medium text-gray-700 dark:text-gray-200">
                Octoplus Power Down sessions
              </p>
              {toggle('Export during Power Down sessions', form.octopusPowerDownEnabled,
                v => onChange({ ...form, octopusPowerDownEnabled: v }))}
              {powerDownCalendarDisabledBy && (
                <div
                  data-testid="power-down-calendar-disabled-warning"
                  className="p-3 bg-orange-50 dark:bg-orange-900/20 border border-orange-200 dark:border-orange-800 rounded-lg text-sm text-orange-700 dark:text-orange-300"
                >
                  Enable the Octoplus power-down calendar entity (
                  <span className="font-mono text-xs">{form.octopusPowerDownCalendarEntity}</span>
                  ) in Home Assistant to use Power Down sessions.
                </div>
              )}
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                {txtInput('Power Down calendar', form.octopusPowerDownCalendarEntity,
                  v => onChange({ ...form, octopusPowerDownCalendarEntity: v }),
                  'calendar.octopus_energy_…_octoplus_power_down')}
                {txtInput('Octoplus Power Down events entity (for session rewards)',
                  form.octopusPowerDownEventsEntity,
                  v => onChange({ ...form, octopusPowerDownEventsEntity: v }),
                  'event.octopus_energy_…_octoplus_power_down_events')}
                {numField('Export power', form.octopusPowerDownExportKw,
                  v => onChange({ ...form, octopusPowerDownExportKw: v }),
                  { unit: 'kW', min: 0.1, step: 0.1 })}
                <label className="block">
                  <span className="text-sm font-medium text-gray-700 dark:text-gray-300">Export duration</span>
                  <select
                    value={form.octopusPowerDownExportMinutes}
                    onChange={e => onChange({ ...form, octopusPowerDownExportMinutes: Number(e.target.value) })}
                    className="mt-1 block w-full rounded-lg border bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600 text-gray-900 dark:text-white px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                  >
                    <option value={15}>15 minutes</option>
                    <option value={30}>30 minutes</option>
                    <option value={45}>45 minutes</option>
                    <option value={60}>60 minutes</option>
                  </select>
                </label>
                <div className="flex items-end">
                  <p className="text-sm text-gray-600 dark:text-gray-400 pb-2">
                    ≈ {(form.octopusPowerDownExportKw * form.octopusPowerDownExportMinutes / 60).toFixed(2)} kWh per session
                  </p>
                </div>
              </div>
              <p className="text-xs text-gray-500 dark:text-gray-400">
                During each joined Octoplus Power Down session, BESS exports at least
                the chosen power for the chosen duration at the start of the session,
                and plans no grid import for the rest of the session, so your meter
                reads net export. Your grid connection must allow exporting. Export
                power is also the safety margin if the house uses more than forecast.
                Whether exporting improves session scoring is unproven, which is why
                this is off by default.
              </p>
            </div>
          </div>
        )}

        {form.provider === 'entsoe' && (
          <div className="space-y-3">
            {txtInput('Sensor', form.entsoeEntity,
              v => onChange({ ...form, entsoeEntity: v }), 'sensor.…_average_electricity_price')}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              {txtInput('Currency', form.currency, () => {}, 'Auto-detected…', { readOnly: true })}
            </div>
          </div>
        )}
      </SectionCard>

      {!isOctopus ? (
        <form ref={calculationFormRef} onSubmit={event => event.preventDefault()}>
          <PriceCalculationCard
            settings={{
              area: form.area,
              spotMultiplier: form.spotMultiplier,
              markupRate: form.markupRate,
              vatMultiplier: form.vatMultiplier,
              additionalCosts: form.additionalCosts,
              taxReduction: form.taxReduction,
              exportSpotMultiplier: form.exportSpotMultiplier,
              exportVatMultiplier: form.exportVatMultiplier ?? 1,
              exportAdditionalCosts: form.exportAdditionalCosts ?? 0,
              exportTimeWindows: form.exportTimeWindows ?? [],
              importTimeWindows: form.importTimeWindows ?? [],
            }}
            currency={currency}
            hasHourlyGridTariff={tariffEnabled}
            onChange={updates => onChange({ ...form, ...updates })}
          />
        </form>
      ) : (
        <SectionCard
          title="Price Calculation"
          description="Octopus prices are already final (VAT-inclusive, GBP/kWh). Only tax reduction applies."
        >
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {numField('Tax Reduction', form.taxReduction,
              v => onChange({ ...form, taxReduction: v }),
              { unit: 'GBP/kWh credit on sold energy', min: 0, step: 0.001 })}
          </div>
        </SectionCard>
      )}

      {!isOctopus && (
        <SectionCard
          title="Time-of-Day Grid Tariff"
          description="For grid operators whose transport fee varies by hour (e.g. Danish DSOs such as Radius). Each hour's fee is added to the buy price on top of Additional Costs."
        >
          {toggle('Hourly grid tariff', tariffEnabled, on => onChange({
            ...form,
            gridTariffHourly: on ? TARIFF_HOURS.map(() => 0) : [],
            gridTariffSummerHourly: [],
          }))}
          {tariffEnabled && (
            <>
              {toggle('Separate summer and winter tariffs', seasonal, on => onChange({
                ...form,
                gridTariffSummerHourly: on ? [...form.gridTariffHourly] : [],
              }))}
              {tariffGrid(
                seasonal ? `Winter, Oct–Mar (${currency}/kWh)` : `All year (${currency}/kWh)`,
                form.gridTariffHourly,
                v => onChange({ ...form, gridTariffHourly: v }),
              )}
              {seasonal && tariffGrid(
                `Summer, Apr–Sep (${currency}/kWh)`,
                form.gridTariffSummerHourly,
                v => onChange({ ...form, gridTariffSummerHourly: v }),
              )}
              <p className="text-xs text-gray-500 dark:text-gray-400">
                Enter fees including VAT, by local clock hour. Remove the grid fee from Additional Costs
                so it is not counted twice — keep only the fixed parts (e.g. electricity tax) there.
              </p>
            </>
          )}
        </SectionCard>
      )}
    </div>
  );
}
