import { useState } from 'react';
import { render, screen, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { PricingFormSection } from '../PricingFormSection';
import type { PricingForm } from '../PricingFormSection';
import type { PriceAdjustmentWindow } from '../../../types';

type ExtendedPricingForm = PricingForm & {
  exportVatMultiplier: number;
  exportAdditionalCosts: number;
  exportTimeWindows: PriceAdjustmentWindow[];
};

const BASE_FORM: ExtendedPricingForm = {
  currency: 'SEK',
  provider: 'nordpool_official',
  nordpoolConfigEntryId: '',
  nordpoolEntity: '',
  octopusImportTodayEntity: '',
  octopusImportTomorrowEntity: '',
  octopusExportTodayEntity: '',
  octopusExportTomorrowEntity: '',
  octopusFreeImportPrice: 0,
  octopusPowerUpCalendarEntity: '',
  octopusPowerDownEnabled: false,
  octopusPowerDownCalendarEntity: '',
  octopusPowerDownExportKw: 1.0,
  octopusPowerDownExportMinutes: 15,
  octopusPowerDownEventsEntity: '',
  entsoeEntity: '',
  area: '',
  markupRate: 0,
  vatMultiplier: 1.25,
  additionalCosts: 0,
  taxReduction: 0,
  spotMultiplier: 1.0,
  exportSpotMultiplier: 1.0,
  gridTariffHourly: [],
  gridTariffSummerHourly: [],
  exportVatMultiplier: 1.0,
  exportAdditionalCosts: 0,
  exportTimeWindows: [],
};

function StatefulPricingForm({ initialForm = BASE_FORM }: { initialForm?: ExtendedPricingForm }) {
  const [form, setForm] = useState<PricingForm>(initialForm);
  return <PricingFormSection form={form} onChange={setForm} />;
}

describe('PricingFormSection', () => {
  it('orders the pricing controls by calculation step and edits the matching setting', () => {
    const onChange = vi.fn();
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          currency: 'EUR',
          markupRate: 0.0181,
          taxReduction: -0.01,
          exportSpotMultiplier: 1.4,
        }}
        onChange={onChange}
      />,
    );

    const buySection = screen.getByRole('heading', { name: 'Buy price' }).closest('section')!;
    const sellSection = screen.getByRole('heading', { name: 'Sell price' }).closest('section')!;
    expect(within(buySection).getAllByRole('textbox').map(input => input.getAttribute('aria-label'))).toEqual([
      'Supplier markup',
      'Buy energy tax & per-kWh grid fees',
      'Import VAT',
      'Buy spot multiplier',
    ]);
    expect(within(sellSection).getAllByRole('textbox').map(input => input.getAttribute('aria-label'))).toEqual([
      'Export fee / compensation',
      'Sell energy tax & per-kWh grid fees',
      'Export VAT',
      'Sell spot multiplier',
    ]);

    const exportFee = within(sellSection).getByLabelText('Export fee / compensation');
    expect(exportFee).toHaveValue('-0.01');
    fireEvent.change(exportFee, { target: { value: '-0.025' } });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({
      taxReduction: -0.025,
      exportSpotMultiplier: 1.4,
    }));
    expect(within(sellSection).getByText(/EUR\/kWh, excl\. VAT/)).toBeInTheDocument();
  });

  it('shows compact time-window controls with editable spot conditions', () => {
    render(
      <StatefulPricingForm
        initialForm={{
          ...BASE_FORM,
          exportTimeWindows: [{
            start: '06:00',
            end: '22:00',
            spotFactor: 0.5,
            amount: 0,
            op: 'gt',
            threshold: 0,
          }],
        }}
      />,
    );

    const editor = screen.getByTestId('export-price-adjustment-windows-editor');
    expect(within(editor).getByRole('heading', { name: 'Time window adjustments' })).toBeInTheDocument();
    const window = within(editor).getByRole('group', { name: 'Export window 1' });
    expect(within(window).getByLabelText('From (window 1)')).toHaveValue('06:00');
    expect(within(window).getByLabelText('Until (window 1)')).toHaveValue('22:00');
    expect(within(window).getByLabelText('+ Spot factor (window 1)')).toHaveValue('0.5');
    expect(within(window).getByLabelText('+ Amount (window 1)')).toHaveValue('0');
    const condition = within(window).getByLabelText('Only when spot is (window 1)');
    expect(condition).toHaveValue('gt');
    expect(within(window).getByLabelText('Spot price threshold (window 1)')).toHaveValue('0');
    fireEvent.change(condition, { target: { value: 'any' } });
    expect(within(window).queryByLabelText('Spot price threshold (window 1)')).not.toBeInTheDocument();
    expect(within(editor).getByRole('button', { name: 'Add time window' })).toBeInTheDocument();
  });

  it('shows up to four decimal places in pricing formulas and previews', () => {
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          currency: 'EUR',
          markupRate: 0.0181,
          vatMultiplier: 1.21,
          additionalCosts: 0.1065,
          taxReduction: -0.01,
          importTimeWindows: [
            { start: '08:00', end: '10:00', spotFactor: 0.2, amount: 0.01, op: 'eq', threshold: 0.05 },
          ],
          exportTimeWindows: [
            { start: '06:00', end: '22:00', spotFactor: 0.5, amount: 0, op: 'gt', threshold: 0 },
            { start: '00:00', end: '06:00', spotFactor: 0, amount: 0, op: 'any', threshold: 0 },
          ],
        }}
        onChange={vi.fn()}
      />,
    );

    const buySection = screen.getByRole('heading', { name: 'Buy price' }).closest('section')!;
    expect(within(buySection).getByRole('heading', { name: 'Time window adjustments' })).toBeInTheDocument();
    expect(within(screen.getByTestId('buy-formulas')).getByText('08:00 – 10:00')).toBeInTheDocument();
    expect(within(buySection).getByText(/spot = 0\.05:.*1 \+ 0\.2.*0\.0181.*0\.01\).*0\.1065/)).toBeInTheDocument();
    const sellFormulas = screen.getByTestId('sell-formulas');
    expect(within(sellFormulas).getByText('Sell', { exact: true })).toBeInTheDocument();
    expect(sellFormulas).toHaveTextContent('- 0.01');

    const buyPreview = within(buySection).getByRole('table', { name: /buy price preview/i });
    const sellSection = screen.getByRole('heading', { name: 'Sell price' }).closest('section')!;
    const sellPreview = within(sellSection).getByRole('table', { name: /sell price preview/i });
    expect(within(buyPreview).getAllByRole('columnheader').map(header => header.textContent)).toEqual([
      'Spot', 'Base', '00:00 – 08:00', '08:00 – 10:00', '10:00 – 24:00',
    ]);
    expect(within(sellPreview).getAllByRole('columnheader').map(header => header.textContent)).toEqual([
      'Spot', 'Base', '00:00 – 06:00', '06:00 – 22:00', '22:00 – 24:00',
    ]);
    const pricesAt = (table: HTMLElement, spot: string) => within(
      within(table).getByRole('row', { name: new RegExp(`^${spot.replace('.', '\\.')} `) }),
    ).getAllByRole('cell').map(cell => cell.textContent);
    expect(pricesAt(buyPreview, '0.05')).toEqual([
      '0.05', '0.1889', '0.1889', '0.2131', '0.1889',
    ]);
    expect(pricesAt(buyPreview, '0.1')).toEqual([
      '0.1', '0.2494', '0.2494', '0.2494', '0.2494',
    ]);
    expect(pricesAt(sellPreview, '0.05')).toEqual([
      '0.05', '0.04', '0.04', '0.065', '0.04',
    ]);
  });

  it.each([
    { price: 'Buy', windowLabel: 'Import', windowsKey: 'importTimeWindows', base: '0.125', adjusted: '0.625' },
    { price: 'Sell', windowLabel: 'Export', windowsKey: 'exportTimeWindows', base: '0.1', adjusted: '0.5' },
  ] as const)('previews a $price window only in its selected months', ({ price, windowLabel, windowsKey, base, adjusted }) => {
    render(
      <StatefulPricingForm initialForm={{
        ...BASE_FORM,
        [windowsKey]: [{
          start: '17:00', end: '21:00', spotFactor: 0, amount: 0.4, op: 'any', threshold: 0,
        }],
      }} />,
    );

    const window = screen.getByRole('group', { name: `${windowLabel} window 1` });
    const preview = within(screen.getByRole('region', { name: `${price} price preview` }));
    const table = preview.getByRole('table');
    const spotRow = () => within(within(table).getByRole('row', { name: /^0\.1 / }));
    expect(spotRow().getByRole('cell', { name: adjusted })).toBeInTheDocument();
    expect(preview.queryByRole('group', { name: 'Preview month' })).not.toBeInTheDocument();

    fireEvent.click(within(window).getByText('Months: All year'));
    const october = within(window).getByRole('checkbox', { name: 'October' });
    fireEvent.click(october);
    const previewMonth = within(preview.getByRole('group', { name: 'Preview month' }));
    const currentMonth = new Intl.DateTimeFormat('en', { month: 'long' }).format(new Date());
    expect(previewMonth.getByRole('button', { pressed: true })).toHaveAccessibleName(currentMonth);

    const octoberButton = previewMonth.getByRole('button', { name: 'October' });
    fireEvent.click(octoberButton);
    expect(spotRow().getByRole('cell', { name: adjusted })).toBeInTheDocument();
    const aprilButton = previewMonth.getByRole('button', { name: 'April' });
    fireEvent.click(aprilButton);
    expect(aprilButton).toHaveAttribute('aria-pressed', 'true');
    expect(octoberButton).toHaveAttribute('aria-pressed', 'false');
    expect(spotRow().queryByRole('cell', { name: adjusted })).not.toBeInTheDocument();
    expect(spotRow().getAllByRole('cell').map(cell => cell.textContent)).toEqual(['0.1', base, base]);
    expect(within(table).queryByText('17:00 – 21:00')).not.toBeInTheDocument();

    fireEvent.click(october);
    expect(spotRow().getByRole('cell', { name: adjusted })).toBeInTheDocument();
  });

  it('flags off-quarter window drafts and previews them only after correction', () => {
    render(
      <StatefulPricingForm initialForm={{
        ...BASE_FORM,
        importTimeWindows: [{
          start: '07:05', end: '07:10', spotFactor: 0, amount: 1, op: 'any', threshold: 0,
        }],
      }} />,
    );

    const window = within(screen.getByRole('group', { name: 'Import window 1' }));
    const from = window.getByLabelText('From (window 1)');
    const until = window.getByLabelText('Until (window 1)');
    const preview = within(screen.getByRole('region', { name: 'Buy price preview' }));
    const timeHeaders = () => preview.getAllByRole('columnheader').slice(2).map(header => header.textContent);
    expect(from).toBeInvalid();
    expect(until).toBeInvalid();
    expect(window.getAllByRole('alert').map(alert => alert.textContent)).toEqual([
      'Start time must be on a quarter hour.',
      'End time must be on a quarter hour.',
    ]);
    expect(timeHeaders()).toEqual(['00:00 – 24:00']);

    fireEvent.change(from, { target: { value: '07:00' } });
    expect(timeHeaders()).toEqual(['00:00 – 24:00']);
    fireEvent.change(until, { target: { value: '07:15' } });
    expect(from).toBeValid();
    expect(until).toBeValid();
    expect(preview.getByRole('columnheader', { name: '07:00 – 07:15' })).toBeInTheDocument();
  });

  it.each([
    { price: 'Buy', windowLabel: 'Import', formulasId: 'buy-formulas', windowsKey: 'importTimeWindows' },
    { price: 'Sell', windowLabel: 'Export', formulasId: 'sell-formulas', windowsKey: 'exportTimeWindows' },
  ] as const)('shows the same year-round $price preview with all months checked as with none', ({ price, windowLabel, formulasId, windowsKey }) => {
    render(
      <StatefulPricingForm initialForm={{
        ...BASE_FORM,
        [windowsKey]: [{
          start: '17:00', end: '21:00', spotFactor: 0, amount: 0.4, op: 'any', threshold: 0, months: [],
        }],
      }} />,
    );

    const preview = within(screen.getByRole('region', { name: `${price} price preview` }));
    const tableText = preview.getByRole('table').textContent;
    const formulaText = screen.getByTestId(formulasId).textContent;
    const window = within(screen.getByRole('group', { name: `${windowLabel} window 1` }));
    fireEvent.click(window.getByText('Months: All year'));
    for (const month of window.getAllByRole('checkbox')) {
      fireEvent.click(month);
    }

    expect.soft(preview.queryByRole('group', { name: 'Preview month' })).not.toBeInTheDocument();
    expect.soft(screen.getByTestId(formulasId).textContent).toBe(formulaText);
    expect(preview.getByRole('table').textContent).toBe(tableText);

    fireEvent.click(window.getByRole('checkbox', { name: 'October', checked: true }));
    expect(preview.getByRole('group', { name: 'Preview month' })).toBeInTheDocument();
  });

  it.each([
    { price: 'Buy', formulasId: 'buy-formulas', windowsKey: 'importTimeWindows' },
    { price: 'Sell', formulasId: 'sell-formulas', windowsKey: 'exportTimeWindows' },
  ] as const)('shows all $price formula month groups independently of the preview month', ({ price, formulasId, windowsKey }) => {
    const allDay = { start: '00:00', end: '00:00', spotFactor: 0, op: 'any', threshold: 0 } as const;
    render(
      <StatefulPricingForm initialForm={{
        ...BASE_FORM,
        [windowsKey]: [{ ...allDay, amount: 0.4, months: [10, 11, 12, 1, 2, 3] }],
      }} />,
    );

    const formulas = screen.getByTestId(formulasId);
    const winter = within(formulas).getByText('Oct–Mar');
    expect(winter.previousElementSibling).toHaveTextContent('00:00 – 24:00');
    expect(within(formulas).getByText('Apr–Sep')).toBeInTheDocument();
    const preview = screen.getByRole('region', { name: `${price} price preview` });
    const selector = within(preview).getByRole('group', { name: 'Preview month' });
    fireEvent.click(within(selector).getByRole('button', { name: 'October' }));
    const before = formulas.textContent;
    fireEvent.click(within(selector).getByRole('button', { name: 'April' }));
    expect(formulas.textContent).toBe(before);
  });

  it('shows overlapping buy adjustments together only in the months they both apply', () => {
    const allDay = { start: '00:00', end: '00:00', spotFactor: 0, op: 'any', threshold: 0 } as const;
    render(
      <StatefulPricingForm initialForm={{
        ...BASE_FORM,
        importTimeWindows: [
          { ...allDay, amount: 0.4, months: [10, 11, 12, 1, 2, 3] },
          { ...allDay, amount: 0.2, months: [12] },
        ],
      }} />,
    );

    const formulas = within(screen.getByTestId('buy-formulas'));
    expect(formulas.getAllByText('00:00 – 24:00')).toHaveLength(3);
    const winter = formulas.getByText('Jan–Mar, Oct–Nov').parentElement?.parentElement;
    const december = formulas.getByText('Dec').parentElement?.parentElement;
    expect(winter).toHaveTextContent('+ 0.4');
    expect(winter).not.toHaveTextContent('+ 0.2');
    expect(december).toHaveTextContent('+ 0.4 + 0.2');
  });

  it('shows only the base formulas when no time windows exist', () => {
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          additionalCosts: 1.03,
          exportSpotMultiplier: 2,
          taxReduction: -0.02,
          exportVatMultiplier: 1.25,
          exportAdditionalCosts: 0.01,
        }}
        onChange={vi.fn()}
      />,
    );

    const sellSection = screen.getByRole('heading', { name: 'Sell price' }).closest('section')!;
    expect(within(sellSection).queryByText('Calculation')).not.toBeInTheDocument();
    expect(within(sellSection).queryByTestId('sell-formulas')).not.toBeInTheDocument();
    expect(within(sellSection).getByTestId('sell-formula')).toHaveTextContent(
      /^\(spot × 2 - 0\.02\) × 1\.25 \+ 0\.01$/,
    );
    const buyPreview = within(screen.getByRole('table', { name: /buy price preview/i }));
    expect(screen.getByTestId('buy-formula')).toHaveTextContent(
      /^\(spot × 1 \+ 0\) × 1\.25 \+ 1\.03$/,
    );
    expect(buyPreview.getByRole('row', { name: /^0 1\.03 1\.03$/ })).toBeInTheDocument();
  });

  it('shows the hourly grid tariff in buy formulas and notes that the preview excludes it', () => {
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          gridTariffHourly: Array(24).fill(0.15),
        }}
        onChange={vi.fn()}
      />,
    );

    expect(screen.getByTestId('buy-formula')).toHaveTextContent(
      /^\(spot × 1 \+ 0\) × 1\.25 \+ 0 \+ hourly grid tariff$/,
    );
    expect(screen.getByText(/Preview excludes the hourly grid tariff/)).toBeInTheDocument();
  });

  it('includes the hourly grid tariff in buy formulas with time-window adjustments', () => {
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          gridTariffHourly: Array(24).fill(0.15),
          importTimeWindows: [
            { start: '14:15', end: '16:15', spotFactor: 0, amount: 5, op: 'any', threshold: 0 },
          ],
        }}
        onChange={vi.fn()}
      />,
    );

    expect(screen.getByTestId('buy-formulas')).toHaveTextContent('+ 5');
    expect(screen.getByTestId('buy-formulas')).toHaveTextContent('hourly grid tariff');
    expect(screen.getByText(/Preview excludes the hourly grid tariff/)).toBeInTheDocument();
  });

  it('shows time-block sell formulas as bare time ranges with only the adjusted calculation', () => {
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          exportTimeWindows: [
            { start: '06:00', end: '22:00', spotFactor: 0.5, amount: 0, op: 'any', threshold: 0 },
          ],
        }}
        onChange={vi.fn()}
      />,
    );

    const sellFormulas = screen.getByTestId('sell-formulas');
    expect(within(sellFormulas).getByText('06:00 – 22:00')).toBeInTheDocument();
    expect(sellFormulas).not.toHaveTextContent('=');
  });

  it.each(['nordpool_official', 'nordpool_hacs', 'entsoe'])(
    'shows the same buy and sell pricing fields for %s',
    provider => {
      render(<PricingFormSection form={{ ...BASE_FORM, provider }} onChange={vi.fn()} />);

      [
        'Buy spot multiplier',
        'Supplier markup',
        'Import VAT',
        'Buy energy tax & per-kWh grid fees',
        'Sell spot multiplier',
        'Export fee / compensation',
        'Export VAT',
        'Sell energy tax & per-kWh grid fees',
      ].forEach(label => expect(screen.getByLabelText(label)).toBeInTheDocument());
    },
  );

  it('displays VAT as percentages and converts only the edited field back to a multiplier', () => {
    const onChange = vi.fn();
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          vatMultiplier: 1.25,
          exportVatMultiplier: 1.21,
        }}
        onChange={onChange}
      />,
    );

    const importVat = screen.getByLabelText('Import VAT');
    const exportVat = screen.getByLabelText('Export VAT');
    expect(importVat).toHaveValue('25');
    expect(exportVat).toHaveValue('21');
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.change(exportVat, { target: { value: '19.5' } });
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ vatMultiplier: 1.25, exportVatMultiplier: 1.195 }),
    );
    fireEvent.change(importVat, { target: { value: '24' } });
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ vatMultiplier: 1.24, exportVatMultiplier: 1.21 }),
    );
  });

  it('explains pricing signs and VAT treatment and keeps the calculation and preview colors neutral', () => {
    render(<PricingFormSection form={BASE_FORM} onChange={vi.fn()} />);

    expect(screen.getByText('Supplier markup is per kWh and excludes VAT.')).toBeInTheDocument();
    expect(screen.getAllByText('(SEK/kWh, incl. VAT)')).toHaveLength(2);
    expect(screen.getAllByText('(SEK/kWh, excl. VAT)')).toHaveLength(2);
    expect(screen.getByText('Negative = deducted by supplier. Positive = paid on top.')).toBeInTheDocument();
    expect(screen.getAllByText('Shown as a percentage; enter 25 for 25% VAT.')).toHaveLength(2);
    expect(screen.getAllByText('(factor)')).toHaveLength(2);

    expect(screen.getByRole('heading', { name: 'Buy price' })).toHaveClass('text-blue-700', 'dark:text-blue-300');
    expect(screen.getByRole('heading', { name: 'Sell price' })).toHaveClass('text-green-700', 'dark:text-green-300');
    for (const side of ['Buy', 'Sell']) {
      expect(screen.getByText(side, { exact: true })).toHaveClass('text-gray-900', 'dark:text-white');
      const preview = within(screen.getByRole('table', { name: new RegExp(`${side} price preview`) }));
      expect(preview.getByRole('columnheader', { name: 'Base' })).toHaveClass('text-gray-900', 'dark:text-white');
      const row = preview.getByRole('row', { name: /^0\.25 / });
      expect(within(row).getAllByRole('cell')[1].className).not.toMatch(/text-(blue|green)-/);
    }
  });

  it('allows negative export fees and a zero sell spot multiplier', () => {
    const onChange = vi.fn();
    render(<PricingFormSection form={BASE_FORM} onChange={onChange} />);

    const exportFees = screen.getByLabelText('Sell energy tax & per-kWh grid fees');
    const sellMultiplier = screen.getByLabelText('Sell spot multiplier');
    expect(exportFees).not.toHaveAttribute('min', '0');
    expect(sellMultiplier).not.toHaveAttribute('min');

    fireEvent.change(exportFees, { target: { value: '-0.04' } });
    fireEvent.change(sellMultiplier, { target: { value: '0' } });

    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ exportAdditionalCosts: -0.04 }),
    );
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ exportSpotMultiplier: 0 }),
    );
  });

  it('keeps an invalid numeric edit visible and reports it without coercing to zero', () => {
    const onChange = vi.fn();
    render(<PricingFormSection form={BASE_FORM} onChange={onChange} />);

    const multiplier = screen.getByLabelText('Buy spot multiplier');
    fireEvent.change(multiplier, { target: { value: '' } });

    expect(multiplier).toHaveValue('');
    expect(screen.getByRole('alert')).toHaveTextContent(/enter a number/i);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('accepts a comma as the decimal separator, as comma-decimal locales type it', () => {
    const onChange = vi.fn();
    render(<PricingFormSection form={BASE_FORM} onChange={onChange} />);

    fireEvent.change(screen.getByLabelText('Supplier markup'), { target: { value: '0,08' } });

    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ markupRate: 0.08 }));
  });

  it('adds, edits, and removes export time windows without enabling adjustments', () => {
    render(<StatefulPricingForm />);
    const editor = within(screen.getByTestId('export-price-adjustment-windows-editor'));

    fireEvent.click(editor.getByRole('button', { name: /add time window/i }));
    expect(screen.getByLabelText('+ Spot factor (window 1)')).toHaveValue('0');
    expect(screen.getByLabelText('+ Amount (window 1)')).toHaveValue('0');
    expect(editor.getByText(/crosses midnight.*all day/i)).toBeInTheDocument();
    expect(editor.getByText(/negative amount adjustments reduce the sell price/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('From (window 1)'), {
      target: { value: '22:00' },
    });
    fireEvent.change(screen.getByLabelText('Until (window 1)'), {
      target: { value: '06:00' },
    });
    expect(screen.getByLabelText('From (window 1)')).toHaveValue('22:00');
    expect(screen.getByLabelText('Until (window 1)')).toHaveValue('06:00');

    fireEvent.click(editor.getByRole('button', { name: /add time window/i }));
    const secondRowId = screen.getByTestId('export-time-window-row-1').getAttribute('data-testid');
    fireEvent.click(screen.getByRole('button', { name: /remove export window 1/i }));
    expect(screen.getByTestId(secondRowId!)).toBeInTheDocument();
    expect(screen.getByLabelText('From (window 1)')).toHaveValue('00:00');
  });

  it('shows a threshold only when an export window uses a price comparison', () => {
    render(<StatefulPricingForm />);
    const editor = within(screen.getByTestId('export-price-adjustment-windows-editor'));
    fireEvent.click(editor.getByRole('button', { name: /add time window/i }));

    expect(screen.queryByLabelText('Spot price threshold (window 1)')).not.toBeInTheDocument();
    ['gt', 'ge', 'eq', 'lt', 'le'].forEach(operator => {
      fireEvent.change(screen.getByLabelText('Only when spot is (window 1)'), {
        target: { value: operator },
      });
      expect(screen.getByLabelText('Spot price threshold (window 1)')).toBeInTheDocument();
    });
    fireEvent.change(screen.getByLabelText('Only when spot is (window 1)'), {
      target: { value: 'any' },
    });
    expect(screen.queryByLabelText('Spot price threshold (window 1)')).not.toBeInTheDocument();
  });

  it('updates formula and preview values when price settings change', () => {
    render(<StatefulPricingForm />);

    expect(screen.getByTestId('buy-formula')).toHaveTextContent('(spot ×');
    expect(screen.getByTestId('buy-formula')).toHaveClass('break-words');
    const previewTable = screen.getByRole('table', { name: /sell price preview/i });
    const spotRow = within(previewTable).getByRole('row', { name: /^0\.25 / });
    expect(within(spotRow).getAllByRole('cell').map(cell => cell.textContent)).toEqual([
      '0.25', '0.25', '0.25',
    ]);

    const sellFormulas = screen.getByTestId('sell-formula');
    const initialFormula = sellFormulas.textContent;
    fireEvent.change(screen.getByLabelText('Export fee / compensation'), {
      target: { value: '-0.05' },
    });
    expect(sellFormulas.textContent).not.toBe(initialFormula);
    expect(sellFormulas).toHaveTextContent('- 0.05');
    expect(within(spotRow).getAllByRole('cell').map(cell => cell.textContent)).toEqual([
      '0.25', '0.2', '0.2',
    ]);
  });

  it('updates the buy calculation and time-window preview without changing sell or the buy base', () => {
    render(
      <StatefulPricingForm />,
    );

    const buyEditor = within(screen.getByTestId('import-price-adjustment-windows-editor'));
    const sellFormulas = screen.getByTestId('sell-formula');
    const initialSellCalculation = sellFormulas.textContent;
    const sellPreview = screen.getByRole('table', { name: /sell price preview/i });
    const initialSellPreview = sellPreview.textContent;
    const buyPreview = screen.getByRole('table', { name: /buy price preview/i });
    const buyRow = within(buyPreview).getByRole('row', { name: /^0\.25 / });
    fireEvent.click(buyEditor.getByRole('button', { name: 'Add time window' }));
    fireEvent.change(buyEditor.getByLabelText('+ Amount (window 1)'), { target: { value: '-0.03' } });
    expect(screen.getByTestId('buy-formulas')).toHaveTextContent('- 0.03');
    expect(sellFormulas.textContent).toBe(initialSellCalculation);
    expect(sellPreview.textContent).toBe(initialSellPreview);
    expect(within(buyRow).getAllByRole('cell').map(cell => cell.textContent)).toEqual([
      '0.25', '0.3125', '0.275',
    ]);
    fireEvent.click(buyEditor.getByRole('button', { name: 'Remove import window 1' }));
    expect(screen.queryByTestId('buy-formulas')).not.toBeInTheDocument();
    expect(within(buyRow).getAllByRole('cell').map(cell => cell.textContent)).toEqual([
      '0.25', '0.3125', '0.3125',
    ]);
  });

  it('keeps the Octopus pricing controls and provider configuration', () => {
    render(
      <PricingFormSection
        form={{ ...BASE_FORM, provider: 'octopus' }}
        onChange={vi.fn()}
      />,
    );

    expect(screen.getByLabelText('Import today')).toBeInTheDocument();
    expect(screen.getByLabelText('Import tomorrow')).toBeInTheDocument();
    expect(screen.getByLabelText('Export today')).toBeInTheDocument();
    expect(screen.getByLabelText('Export tomorrow')).toBeInTheDocument();
    expect(screen.getByLabelText('Free power calendar')).toBeInTheDocument();
    expect(screen.getByLabelText(/^Price during free windows/)).toBeInTheDocument();
    expect(screen.getByLabelText('Export during Power Down sessions')).toBeInTheDocument();
    expect(screen.getByLabelText('Power Down calendar')).toBeInTheDocument();
    expect(screen.getByLabelText(/Octoplus Power Down events entity/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Export power/)).toBeInTheDocument();
    expect(screen.getByLabelText('Export duration')).toBeInTheDocument();
    expect(screen.getByLabelText(/Tax Reduction/i)).toBeInTheDocument();
    expect(screen.queryByLabelText('Buy spot multiplier')).not.toBeInTheDocument();
  });

  it('allows a negative Export Compensation value (nätnytta can be a cost, not just a credit)', () => {
    const onChange = vi.fn();
    render(<PricingFormSection form={BASE_FORM} onChange={onChange} />);

    const input = screen.getByLabelText('Export fee / compensation');
    expect(input).not.toHaveAttribute('min', '0');

    fireEvent.change(input, { target: { value: '-0.05' } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ taxReduction: -0.05 }));
  });

  it('reflects a negative Export Compensation in the sell price preview', () => {
    render(<PricingFormSection form={{ ...BASE_FORM, taxReduction: -0.05 }} onChange={vi.fn()} />);

    const preview = within(screen.getByRole('table', { name: /sell price preview/i }));
    const row = preview.getByRole('row', { name: /^0\.25 / });
    expect(within(row).getAllByRole('cell')[2]).toHaveTextContent(/^0\.2$/);
  });

  it('hides Power Down sessions for a non-Octopus provider', () => {
    render(<PricingFormSection form={BASE_FORM} onChange={vi.fn()} />);
    expect(screen.queryByText(/Octoplus Power Down sessions/i)).not.toBeInTheDocument();
  });

  it('shows Power Down sessions for the Octopus provider', () => {
    render(
      <PricingFormSection form={{ ...BASE_FORM, provider: 'octopus' }} onChange={vi.fn()} />,
    );
    expect(screen.getByText(/Octoplus Power Down sessions/i)).toBeInTheDocument();
  });

  it('derives the per-session kWh from export power and duration', () => {
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          provider: 'octopus',
          octopusPowerDownExportKw: 2,
          octopusPowerDownExportMinutes: 30,
        }}
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByText(/1\.00 kWh per session/)).toBeInTheDocument();
  });

  it('sends the Power Down fields to onChange when edited', () => {
    const onChange = vi.fn();
    render(
      <PricingFormSection form={{ ...BASE_FORM, provider: 'octopus' }} onChange={onChange} />,
    );

    fireEvent.click(screen.getByLabelText(/Export during Power Down sessions/i));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ octopusPowerDownEnabled: true }),
    );

    fireEvent.change(screen.getByLabelText(/Export power/i), { target: { value: '1.5' } });
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ octopusPowerDownExportKw: 1.5 }),
    );

    fireEvent.change(screen.getByLabelText(/Export duration/i), { target: { value: '30' } });
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ octopusPowerDownExportMinutes: 30 }),
    );

    fireEvent.change(screen.getByLabelText(/Power Down events entity/i), {
      target: { value: 'event.octopus_energy_a_982b3d40_octoplus_power_down_events' },
    });
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        octopusPowerDownEventsEntity: 'event.octopus_energy_a_982b3d40_octoplus_power_down_events',
      }),
    );
  });

  it('does not show the disabled-calendar notice when not disabled', () => {
    render(
      <PricingFormSection form={{ ...BASE_FORM, provider: 'octopus' }} onChange={vi.fn()} />,
    );
    expect(screen.queryByTestId('power-down-calendar-disabled-warning')).not.toBeInTheDocument();
  });

  it('shows the disabled-calendar notice when HA has the entity disabled', () => {
    render(
      <PricingFormSection
        form={{
          ...BASE_FORM,
          provider: 'octopus',
          octopusPowerDownCalendarEntity: 'calendar.octopus_energy_a_982b3d40_octoplus_power_down',
        }}
        onChange={vi.fn()}
        powerDownCalendarDisabledBy="integration"
      />,
    );
    const notice = screen.getByTestId('power-down-calendar-disabled-warning');
    expect(notice).toBeInTheDocument();
    expect(notice).toHaveTextContent('calendar.octopus_energy_a_982b3d40_octoplus_power_down');
  });

  describe('time-of-day grid tariff (#861)', () => {
    it('is off by default and enabling it creates a 24-hour zero profile', () => {
      const onChange = vi.fn();
      render(<PricingFormSection form={BASE_FORM} onChange={onChange} />);

      expect(screen.queryByLabelText(/All year .* 17:00/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('switch', { name: 'Hourly grid tariff' }));

      expect(onChange).toHaveBeenCalledWith(expect.objectContaining({
        gridTariffHourly: Array(24).fill(0),
        gridTariffSummerHourly: [],
      }));
    });

    it('edits the fee of a single hour', () => {
      const onChange = vi.fn();
      const form = { ...BASE_FORM, gridTariffHourly: Array(24).fill(0.15) };
      render(<PricingFormSection form={form} onChange={onChange} />);

      fireEvent.change(screen.getByLabelText(/All year .* 17:00/), { target: { value: '1.35' } });

      const expected = Array(24).fill(0.15);
      expected[17] = 1.35;
      expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ gridTariffHourly: expected }));
    });

    it('splitting into seasons seeds the summer profile from the year-round one', () => {
      const onChange = vi.fn();
      const profile = Array.from({ length: 24 }, (_, h) => h / 10);
      render(<PricingFormSection form={{ ...BASE_FORM, gridTariffHourly: profile }} onChange={onChange} />);

      fireEvent.click(screen.getByRole('switch', { name: 'Separate summer and winter tariffs' }));

      expect(onChange).toHaveBeenCalledWith(expect.objectContaining({
        gridTariffHourly: profile,
        gridTariffSummerHourly: profile,
      }));
    });

    it('labels the two profiles by season when split', () => {
      const form = {
        ...BASE_FORM,
        gridTariffHourly: Array(24).fill(0.45),
        gridTariffSummerHourly: Array(24).fill(0.23),
      };
      render(<PricingFormSection form={form} onChange={vi.fn()} />);

      expect(screen.getByLabelText(/Winter, Oct–Mar .* 17:00/)).toHaveValue(0.45);
      expect(screen.getByLabelText(/Summer, Apr–Sep .* 17:00/)).toHaveValue(0.23);
      expect(screen.queryByLabelText(/All year/)).not.toBeInTheDocument();
    });

    it('disabling clears both profiles', () => {
      const onChange = vi.fn();
      const form = {
        ...BASE_FORM,
        gridTariffHourly: Array(24).fill(0.45),
        gridTariffSummerHourly: Array(24).fill(0.23),
      };
      render(<PricingFormSection form={form} onChange={onChange} />);

      fireEvent.click(screen.getByRole('switch', { name: 'Hourly grid tariff' }));

      expect(onChange).toHaveBeenCalledWith(expect.objectContaining({
        gridTariffHourly: [],
        gridTariffSummerHourly: [],
      }));
    });

    it('is hidden for Octopus, whose prices are already final', () => {
      render(<PricingFormSection form={{ ...BASE_FORM, provider: 'octopus' }} onChange={vi.fn()} />);
      expect(screen.queryByText('Time-of-Day Grid Tariff')).not.toBeInTheDocument();
    });
  });
});
