import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { PricingFormSection } from '../PricingFormSection';
import type { PricingForm } from '../PricingFormSection';

const BASE_FORM: PricingForm = {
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
  priceForecastEntity: '',
  area: '',
  markupRate: 0,
  vatMultiplier: 1.25,
  additionalCosts: 0,
  taxReduction: 0,
  spotMultiplier: 1.0,
  exportSpotMultiplier: 1.0,
  gridTariffHourly: [],
  gridTariffSummerHourly: [],
};

describe('PricingFormSection', () => {
  it('allows a negative Export Compensation value (nätnytta can be a cost, not just a credit)', () => {
    const onChange = vi.fn();
    render(<PricingFormSection form={BASE_FORM} onChange={onChange} />);

    const input = screen.getByLabelText(/Export Compensation/i);
    expect(input).not.toHaveAttribute('min', '0');

    fireEvent.change(input, { target: { value: '-0.05' } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ taxReduction: -0.05 }));
  });

  it('reflects a negative Export Compensation in the sell price preview', () => {
    render(<PricingFormSection form={{ ...BASE_FORM, taxReduction: -0.05 }} onChange={vi.fn()} />);

    expect(screen.getByText('0.95 SEK/kWh')).toBeInTheDocument();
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

describe('PricingFormSection price forecast sensor', () => {
  it('lets the user change or clear the sensor', () => {
    const onChange = vi.fn();
    render(
      <PricingFormSection
        form={{ ...BASE_FORM, provider: 'nordpool_official', priceForecastEntity: 'sensor.found' }}
        onChange={onChange}
      />,
    );
    const field = screen.getByLabelText(/Price forecast sensor/i);
    expect(field).toHaveValue('sensor.found');
    fireEvent.change(field, { target: { value: '' } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ priceForecastEntity: '' }));
  });

  it('is not offered for Octopus, whose prices are not spot-based', () => {
    render(<PricingFormSection form={{ ...BASE_FORM, provider: 'octopus' }} onChange={vi.fn()} />);
    expect(screen.queryByLabelText(/Price forecast sensor/i)).not.toBeInTheDocument();
  });
});
