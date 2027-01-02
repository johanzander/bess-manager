import { fireEvent, render, screen } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { BatteryFormSection } from '../BatteryFormSection';
import type { BatteryForm } from '../BatteryFormSection';

const BASE_FORM: BatteryForm = {
  totalCapacity: 30,
  minSoc: 10,
  maxSoc: 100,
  maxChargeDischargePowerKw: 15,
  cycleCostPerKwh: 0.4,
  efficiencyCharge: 0.97,
  efficiencyDischarge: 0.95,
  temperatureDeratingEnabled: false,
  inverterMaxAcPowerKw: 0,
  inverterAcPowerMargin: 0.05,
  inverterRatedPowerKw: 0,
  exportCurtailmentEnabled: false,
  exportCurtailmentPriceFloor: 0,
};

function renderAdvanced(form: BatteryForm = BASE_FORM) {
  const onChange = vi.fn<(f: BatteryForm) => void>();
  render(<BatteryFormSection form={form} onChange={onChange} />);
  fireEvent.click(screen.getByRole('button', { name: /Advanced settings/i }));
  return {
    onChange,
    charge: screen.getByLabelText<HTMLInputElement>('Charge Efficiency (%)'),
    discharge: screen.getByLabelText<HTMLInputElement>('Discharge Efficiency (%)'),
  };
}

describe('BatteryFormSection efficiency (#1010)', () => {
  it('shows the stored fraction as a percentage', () => {
    const { charge, discharge } = renderAdvanced();
    expect(charge).toHaveValue(97);
    expect(discharge).toHaveValue(95);
    expect(charge).toBeValid();
  });

  it('hands a typed percentage back as a fraction', () => {
    const { onChange, charge, discharge } = renderAdvanced();
    fireEvent.change(charge, { target: { value: '96.5' } });
    expect(onChange).toHaveBeenLastCalledWith({ ...BASE_FORM, efficiencyCharge: 0.965 });
    fireEvent.change(discharge, { target: { value: '94' } });
    expect(onChange).toHaveBeenLastCalledWith({ ...BASE_FORM, efficiencyDischarge: 0.94 });
  });

  it('shows percentages without floating-point noise', () => {
    // 0.57 * 100 and 0.945 * 100 are not exact in binary.
    const { charge, discharge } = renderAdvanced({ ...BASE_FORM, efficiencyCharge: 0.57, efficiencyDischarge: 0.945 });
    expect(charge).toHaveValue(57);
    expect(discharge).toHaveValue(94.5);
  });
});
