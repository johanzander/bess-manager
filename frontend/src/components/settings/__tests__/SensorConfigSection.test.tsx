import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { emptyPerPlatformSensors } from '../../../lib/sensorDefinitions';
import { SensorConfigSection, type DiscoveryResult } from '../SensorConfigSection';

const noInverterDetected: DiscoveryResult = {
  growattFound: false,
  growattDeviceId: null,
  solaxFound: false,
  solaxHasGrowattTou: false,
  solaxHasGrowattGen3: false,
  solisFound: false,
  huaweiFound: false,
  huaweiDeviceId: null,
  nordpoolFound: false,
  nordpoolArea: null,
  nordpoolCustomArea: null,
  nordpoolCustomEntity: null,
  nordpoolConfigEntryId: null,
  octopusFound: false,
  entsoeFound: false,
  entsoeEntity: null,
  priceForecastEntity: null,
  sensors: {},
  missingSensors: [],
  realtimeFuseGuardModes: {},
  detectedPhaseCount: null,
  currency: null,
  vatMultiplier: null,
};

describe('SensorConfigSection', () => {
  it('allows manual Huawei selection when auto-detection finds no Huawei integration', async () => {
    const user = userEvent.setup();
    const onInverterChange = vi.fn();

    render(
      <SensorConfigSection
        sensors={emptyPerPlatformSensors('growatt_server_min')}
        onChange={vi.fn()}
        inverterForm={{
          inverterPlatform: 'growatt_server_min',
          deviceId: '',
          serviceDomain: '',
        }}
        onInverterChange={onInverterChange}
        discovery={noInverterDetected}
        provider="nordpool_official"
        priceForecastEntity=""
        onPriceForecastChange={vi.fn()}
      />,
    );

    const huaweiTab = screen.getByRole('tab', { name: /Huawei/i });
    expect(huaweiTab).toBeEnabled();

    await user.click(huaweiTab);

    expect(onInverterChange).toHaveBeenCalledWith(
      expect.objectContaining({ inverterPlatform: 'huawei_solar_luna2000' }),
    );
  });
});

describe('SensorConfigSection price forecast', () => {
  const renderSection = (overrides: Partial<ComponentProps<typeof SensorConfigSection>> = {}) => {
    const onPriceForecastChange = vi.fn();
    const onChange = vi.fn();
    render(
      <SensorConfigSection
        sensors={emptyPerPlatformSensors('growatt_server_min')}
        onChange={onChange}
        inverterForm={{ inverterPlatform: 'growatt_server_min', deviceId: '', serviceDomain: '' }}
        onInverterChange={vi.fn()}
        provider="nordpool_official"
        priceForecastEntity=""
        onPriceForecastChange={onPriceForecastChange}
        {...overrides}
      />,
    );
    return { onPriceForecastChange, onChange };
  };
  const section = () => screen.getByRole('button', { name: /^Price Forecast/ });

  it('shows a found sensor as configured, and lets the user clear it', async () => {
    const user = userEvent.setup();
    const { onPriceForecastChange, onChange } = renderSection({
      discovery: noInverterDetected,
      priceForecastEntity: 'sensor.found',
    });

    expect(section()).toHaveTextContent('1/1 configured');
    await user.click(section());
    await user.clear(screen.getByDisplayValue('sensor.found'));

    expect(onPriceForecastChange).toHaveBeenCalledWith('');
    expect(onChange).not.toHaveBeenCalled();
  });

  it('shows that no sensor was found', () => {
    renderSection({ discovery: noInverterDetected });
    expect(section()).toHaveTextContent('0/1 configured');
  });

  it('is not offered for Octopus, whose prices are not spot-based', () => {
    renderSection({ provider: 'octopus' });
    expect(screen.queryByRole('button', { name: /^Price Forecast/ })).not.toBeInTheDocument();
  });
});
