import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import api from '../../lib/api';
import SetupWizardPage from '../SetupWizardPage';

vi.mock('../../lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('../../lib/api')>(),
  default: {
    get: vi.fn(),
    patch: vi.fn(),
    post: vi.fn(),
  },
}));

vi.mock('../../lib/sensorDefinitions', async importOriginal => {
  const actual = await importOriginal<typeof import('../../lib/sensorDefinitions')>();
  return { ...actual, INTEGRATIONS: [] };
});

vi.mock('../../components/settings/SensorConfigSection', () => ({
  SensorConfigSection: () => <div data-testid="sensor-config">Sensors</div>,
}));

vi.mock('../../components/settings/BatteryFormSection', () => ({
  BatteryFormSection: () => <div>Battery form</div>,
}));

vi.mock('../../components/settings/HomeFormSection', () => ({
  HomeFormSection: () => <div>Home form</div>,
}));

const savedPricing = {
  area: 'SE3',
  markupRate: 0.045,
  vatMultiplier: 1.234567890123,
  additionalCosts: 0.08,
  taxReduction: -0.035,
  spotMultiplier: 1.12,
  exportSpotMultiplier: 0.91,
  exportVatMultiplier: 1.098765432109,
  exportAdditionalCosts: -0.017,
  exportTimeWindows: [
    { start: '18:00', end: '22:00', spotFactor: 0.2, amount: -0.01, op: 'gt', threshold: 0.1 },
  ],
};

const discovery = {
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
  octopusFound: true,
  octopusEntities: { importToday: 'sensor.discovered_octopus_import' },
  entsoeFound: false,
  entsoeEntity: null,
  sensors: {},
  missingSensors: [],
  detectedPhaseCount: null,
  currency: 'GBP',
  vatMultiplier: 1.05,
  pricingDefaults: { spotMultiplier: 1, exportSpotMultiplier: 1 },
};

const persistedSettings = {
  home: { currency: 'SEK' },
  electricityPrice: savedPricing,
  energyProvider: {
    provider: 'nordpool_official',
    nordpoolOfficial: { configEntryId: 'saved-nordpool-entry' },
    nordpoolHacs: { entity: '' },
    octopus: { importTodayEntity: '' },
    entsoe: { entity: '' },
  },
};

describe('SetupWizardPage export pricing', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.get).mockImplementation(async path => {
      if (path === '/api/setup/status') return { data: { wizardNeeded: false } } as never;
      return { data: JSON.parse(JSON.stringify(persistedSettings)) } as never;
    });
    vi.mocked(api.post).mockImplementation(async path => {
      if (path === '/api/setup/discover') return { data: discovery } as never;
      return { data: {} } as never;
    });
  });

  it('restores contract values across discovery-driven provider changes and includes them on completion', async () => {
    render(
      <MemoryRouter>
        <SetupWizardPage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Next: Electricity Pricing' }));
    expect(screen.getByRole('radio', { name: 'Octopus Energy' })).toBeChecked();

    fireEvent.click(screen.getByRole('radio', { name: 'Nord Pool (official HA integration)' }));
    expect(screen.getByLabelText('Import VAT')).toHaveValue('23.4568');
    expect(screen.getByLabelText('Export VAT')).toHaveValue('9.8765');

    fireEvent.click(screen.getByRole('radio', { name: 'Octopus Energy' }));
    expect(screen.queryByLabelText('Export VAT')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Next: Battery' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: Home' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: Control Mode' }));
    fireEvent.click(screen.getByRole('button', { name: /Demo Mode/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Complete Setup' }));

    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      '/api/setup/complete',
      expect.objectContaining({
        provider: 'octopus',
        octopusImportTodayEntity: 'sensor.discovered_octopus_import',
        nordpoolConfigEntryId: 'saved-nordpool-entry',
        markupRate: savedPricing.markupRate,
        vatMultiplier: savedPricing.vatMultiplier,
        additionalCosts: savedPricing.additionalCosts,
        taxReduction: savedPricing.taxReduction,
        spotMultiplier: savedPricing.spotMultiplier,
        exportSpotMultiplier: savedPricing.exportSpotMultiplier,
        exportVatMultiplier: savedPricing.exportVatMultiplier,
        exportAdditionalCosts: savedPricing.exportAdditionalCosts,
        exportTimeWindows: savedPricing.exportTimeWindows,
      }),
    ));
  });

  it('preserves edited import VAT when a new setup rescans', async () => {
    vi.mocked(api.get).mockResolvedValueOnce({ data: { wizardNeeded: true } });
    vi.mocked(api.post).mockResolvedValue({
      data: {
        ...discovery,
        octopusFound: false,
        nordpoolFound: true,
        nordpoolConfigEntryId: 'discovered-nordpool-entry',
      },
    });

    render(
      <MemoryRouter>
        <SetupWizardPage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Next: Electricity Pricing' }));
    const vat = screen.getByLabelText('Import VAT');
    expect(vat).toHaveValue('5');
    fireEvent.change(vat, { target: { value: '17' } });
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    fireEvent.click(screen.getByRole('button', { name: 'Re-scan' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Next: Electricity Pricing' }));

    expect(screen.getByLabelText('Import VAT')).toHaveValue('17');
  });

  it('stays on pricing until invalid numbers are corrected', async () => {
    render(
      <MemoryRouter>
        <SetupWizardPage />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Next: Electricity Pricing' }));
    fireEvent.click(screen.getByRole('radio', { name: 'Nord Pool (official HA integration)' }));
    const vat = screen.getByLabelText('Export VAT');
    fireEvent.change(vat, { target: { value: 'oops' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next: Battery' }));
    expect(screen.queryByText('Battery form')).not.toBeInTheDocument();

    fireEvent.change(vat, { target: { value: '15' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next: Battery' }));
    expect(screen.getByText('Battery form')).toBeInTheDocument();
  });

  it('shows backend validation details when wizard completion is rejected', async () => {
    render(
      <MemoryRouter>
        <SetupWizardPage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Next: Electricity Pricing' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: Battery' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: Home' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: Control Mode' }));
    fireEvent.click(screen.getByRole('button', { name: /Demo Mode/ }));
    vi.mocked(api.post).mockRejectedValueOnce(Object.assign(
      new Error('Request failed with status code 400'),
      { response: { data: { detail: 'Invalid export time window.' } } },
    ));
    fireEvent.click(screen.getByRole('button', { name: 'Complete Setup' }));

    expect(await screen.findByText('Invalid export time window.')).toBeInTheDocument();
  });
});
