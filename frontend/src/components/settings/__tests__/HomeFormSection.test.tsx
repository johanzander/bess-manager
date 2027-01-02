import { fireEvent, render, screen } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { HomeFormSection } from '../HomeFormSection';
import type { HomeForm } from '../HomeFormSection';

const BASE_FORM: HomeForm = {
  consumption: 3.5,
  consumptionStrategy: 'fixed',
  maxFuseCurrent: 20,
  voltage: 230,
  safetyMarginFactor: 1.0,
  phaseCount: 3,
  powerMonitoringEnabled: true,
  fuseLimitsExport: false,
  managedLoadSensors: [],
  peakShavingEnabled: false,
  peakShavingStartTime: '07:00',
  peakShavingEndTime: '20:00',
  peakShavingAllDay: false,
  peakShavingDays: [0, 1, 2, 3, 4],
  peakShavingMaxImportKw: 0,
  peakShavingFloorKw: 0,
};

// Sensors a Growatt VPP install has: the charge-rate entity exists (it is the
// TOU-mode register), so sensor presence alone would wrongly promise a guard.
const SENSORS = {
  battery_charging_power_rate: 'number.growatt_charge_rate',
  current_l1: 'sensor.l1',
  current_l2: 'sensor.l2',
  current_l3: 'sensor.l3',
};

const NOTE = /Planning-only protection/i;

describe('HomeFormSection fuse protection (#901)', () => {
  it('warns that protection is planning-only when the platform has no real-time guard', () => {
    render(<HomeFormSection form={BASE_FORM} onChange={vi.fn()} sensors={SENSORS} realtimeFuseGuardSupported={false} />);
    expect(screen.getByText(NOTE)).toBeInTheDocument();
  });

  it('does not warn when the real-time guard runs', () => {
    render(<HomeFormSection form={BASE_FORM} onChange={vi.fn()} sensors={SENSORS} realtimeFuseGuardSupported />);
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  });

  it('does not warn when fuse protection is off', () => {
    render(
      <HomeFormSection
        form={{ ...BASE_FORM, powerMonitoringEnabled: false }}
        onChange={vi.fn()}
        sensors={SENSORS}
        realtimeFuseGuardSupported={false}
      />,
    );
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  });

  it('does not warn when the capability is unknown (setup wizard)', () => {
    render(<HomeFormSection form={BASE_FORM} onChange={vi.fn()} sensors={SENSORS} />);
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  });
});

const EXPORT_TOGGLE = { name: 'Also limit export to the fuse' };

describe('HomeFormSection export limit (#910)', () => {
  it('is off by default and turns on when clicked', () => {
    const onChange = vi.fn();
    render(<HomeFormSection form={BASE_FORM} onChange={onChange} sensors={SENSORS} realtimeFuseGuardSupported />);
    const toggle = screen.getByRole('switch', EXPORT_TOGGLE);
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    fireEvent.click(toggle);
    expect(onChange).toHaveBeenCalledWith({ ...BASE_FORM, fuseLimitsExport: true });
  });

  it('is hidden while fuse protection is off', () => {
    render(
      <HomeFormSection
        form={{ ...BASE_FORM, powerMonitoringEnabled: false }}
        onChange={vi.fn()}
        sensors={SENSORS}
        realtimeFuseGuardSupported
      />,
    );
    expect(screen.queryByRole('switch', EXPORT_TOGGLE)).not.toBeInTheDocument();
  });
});

const PHASE_SENSORS = { current_l1: 'sensor.l1', current_l2: 'sensor.l2', current_l3: 'sensor.l3' };

describe('HomeFormSection fuse protection requirements (#1011)', () => {
  const renderOff = (sensors: Record<string, string>, realtimeFuseGuardSupported: boolean) => {
    render(
      <HomeFormSection
        form={{ ...BASE_FORM, powerMonitoringEnabled: false }}
        onChange={vi.fn()}
        sensors={sensors}
        realtimeFuseGuardSupported={realtimeFuseGuardSupported}
      />,
    );
    return screen.getByRole('switch', { name: 'Enable fuse protection' });
  };

  it('can be enabled without the charge-rate entity when protection is planning-only', () => {
    expect(renderOff(PHASE_SENSORS, false)).toBeEnabled();
    expect(screen.queryByText('Battery Charging Power Rate')).not.toBeInTheDocument();
  });

  it('needs the charge-rate entity where the real-time guard runs', () => {
    expect(renderOff(PHASE_SENSORS, true)).toBeDisabled();
    expect(screen.getByText('Battery Charging Power Rate')).toBeInTheDocument();
  });

  it('still needs the phase sensors when protection is planning-only', () => {
    expect(renderOff({ current_l1: 'sensor.l1' }, false)).toBeDisabled();
    expect(screen.getByText(/phase current/i)).toBeInTheDocument();
  });
});
