import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import api from '../../lib/api';
import SettingsPage from '../SettingsPage';

vi.mock('../../lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('../../lib/api')>(),
  default: {
    get: vi.fn(),
    patch: vi.fn(),
    post: vi.fn(),
  },
}));

const originalPricing = {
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

interface PersistedSettings {
  home: Record<string, unknown>;
  electricityPrice: Record<string, unknown>;
  energyProvider: Record<string, unknown>;
}

let persistedSettings: PersistedSettings;

const copy = <T,>(value: T): T => JSON.parse(JSON.stringify(value)) as T;

function renderSettingsPage() {
  return render(
    <MemoryRouter initialEntries={['/settings?tab=pricing']}>
      <SettingsPage />
    </MemoryRouter>,
  );
}

describe('SettingsPage export pricing', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    persistedSettings = {
      home: { currency: 'SEK' },
      electricityPrice: copy(originalPricing),
      energyProvider: {
        provider: 'nordpool_official',
        nordpoolOfficial: { configEntryId: 'nordpool-entry' },
        nordpoolHacs: { entity: '' },
        octopus: { importTodayEntity: 'sensor.octopus_import_today' },
        entsoe: { entity: '' },
      },
    };

    vi.mocked(api.get).mockImplementation(async path => {
      if (path === '/api/settings') return { data: copy(persistedSettings) } as never;
      return { data: { checks: [] } } as never;
    });
    vi.mocked(api.patch).mockImplementation(async (_path, payload) => {
      const body = payload as {
        electricityPrice?: Record<string, unknown>;
        energyProvider?: Record<string, unknown>;
        home?: Record<string, unknown>;
      };
      persistedSettings.electricityPrice = {
        ...persistedSettings.electricityPrice,
        ...body.electricityPrice,
      };
      persistedSettings.energyProvider = {
        ...persistedSettings.energyProvider,
        ...body.energyProvider,
      };
      persistedSettings.home = { ...persistedSettings.home, ...body.home };
      return { data: copy(persistedSettings) } as never;
    });
  });

  it('round-trips untouched VAT multipliers through the Settings save path and provider switching', async () => {
    const firstRender = renderSettingsPage();
    await screen.findByLabelText('Import VAT');
    expect(screen.getByLabelText('Import VAT')).toHaveValue('23.4568');
    expect(screen.getByLabelText('Export VAT')).toHaveValue('9.8765');

    fireEvent.click(screen.getByRole('radio', { name: 'Octopus Energy' }));
    expect(screen.getByLabelText('Import today')).toHaveValue('sensor.octopus_import_today');
    expect(screen.getByLabelText(/Tax Reduction/i)).toBeInTheDocument();
    expect(screen.queryByLabelText('Export VAT')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(api.patch).toHaveBeenCalledTimes(1));
    const octopusPayload = vi.mocked(api.patch).mock.calls[0][1] as {
      electricityPrice: Record<string, unknown>;
      energyProvider: {
        provider: string;
        octopus: { importTodayEntity: string };
      };
    };
    expect(octopusPayload.energyProvider.provider).toBe('octopus');
    expect(octopusPayload.energyProvider.octopus.importTodayEntity).toBe('sensor.octopus_import_today');
    expect(octopusPayload.electricityPrice).toMatchObject({
      vatMultiplier: originalPricing.vatMultiplier,
      exportVatMultiplier: originalPricing.exportVatMultiplier,
      exportAdditionalCosts: originalPricing.exportAdditionalCosts,
      exportTimeWindows: originalPricing.exportTimeWindows,
    });

    firstRender.unmount();
    renderSettingsPage();
    await screen.findByLabelText('Import today');
    fireEvent.click(screen.getByRole('radio', { name: 'Nord Pool (official HA integration)' }));
    expect(screen.getByLabelText('Export VAT')).toHaveValue('9.8765');

    fireEvent.change(screen.getByLabelText('Supplier markup'), { target: { value: '0.06' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(api.patch).toHaveBeenCalledTimes(2));
    const reloadedPayload = vi.mocked(api.patch).mock.calls[1][1] as {
      electricityPrice: Record<string, unknown>;
    };
    expect(reloadedPayload.electricityPrice).toMatchObject({
      vatMultiplier: originalPricing.vatMultiplier,
      exportVatMultiplier: originalPricing.exportVatMultiplier,
      exportAdditionalCosts: originalPricing.exportAdditionalCosts,
      exportTimeWindows: originalPricing.exportTimeWindows,
    });
  });

  it('clears pricing dirty state when an export field is restored to its saved value', async () => {
    renderSettingsPage();
    await screen.findByLabelText('Sell energy tax & per-kWh grid fees');

    const saveButton = screen.getByRole('button', { name: 'Save' });
    expect(saveButton).toBeDisabled();

    const exportCosts = screen.getByLabelText('Sell energy tax & per-kWh grid fees');
    fireEvent.change(exportCosts, { target: { value: '0.12' } });
    expect(saveButton).toBeEnabled();

    fireEvent.change(exportCosts, { target: { value: String(originalPricing.exportAdditionalCosts) } });
    expect(saveButton).toBeDisabled();
  });

  it('saves a negative decimal export fee entered one keystroke at a time', async () => {
    const user = userEvent.setup();
    persistedSettings.electricityPrice.taxReduction = 0;
    renderSettingsPage();
    const exportFee = await screen.findByLabelText('Export fee / compensation');

    await user.clear(exportFee);
    await user.type(exportFee, '-0.25');
    await user.click(screen.getByRole('button', { name: 'Save' }));

    expect(persistedSettings.electricityPrice.taxReduction).toBe(-0.25);
    expect(exportFee).toHaveValue('-0.25');
  });

  it('restores unsaved export pricing edits after leaving and reopening settings', async () => {
    const firstRender = renderSettingsPage();
    await screen.findByLabelText('Export VAT');

    fireEvent.change(screen.getByLabelText('Export VAT'), { target: { value: '20' } });
    fireEvent.change(screen.getByLabelText('From (window 1)'), { target: { value: '19:00' } });
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();

    firstRender.unmount();
    expect(api.patch).not.toHaveBeenCalled();

    renderSettingsPage();
    await screen.findByLabelText('Export VAT');

    expect(screen.getByLabelText('Export VAT')).toHaveValue('9.8765');
    expect(screen.getByLabelText('Sell energy tax & per-kWh grid fees')).toHaveValue('-0.017');
    expect(screen.getByLabelText('From (window 1)')).toHaveValue('18:00');
    expect(screen.getByLabelText('Until (window 1)')).toHaveValue('22:00');
    expect(screen.getByLabelText('+ Spot factor (window 1)')).toHaveValue('0.2');
    expect(screen.getByLabelText('+ Amount (window 1)')).toHaveValue('-0.01');
    expect(screen.getByLabelText('Only when spot is (window 1)')).toHaveValue('gt');
    expect(screen.getByLabelText('Spot price threshold (window 1)')).toHaveValue('0.1');
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
  });

  it('does not save while a pricing number is invalid', async () => {
    renderSettingsPage();
    const vat = await screen.findByLabelText('Export VAT');
    fireEvent.change(vat, { target: { value: 'oops' } });
    fireEvent.change(screen.getByLabelText('Supplier markup'), { target: { value: '0.2' } });
    const save = screen.getByRole('button', { name: 'Save' });
    fireEvent.click(save);

    expect(api.patch).not.toHaveBeenCalled();

    fireEvent.change(vat, { target: { value: '15' } });
    fireEvent.click(save);
    await waitFor(() => expect(api.patch).toHaveBeenCalledWith(
      '/api/settings',
      expect.objectContaining({
        electricityPrice: expect.objectContaining({ exportVatMultiplier: 1.15, markupRate: 0.2 }),
      }),
    ));
  });

  it('keeps incomplete windows out of the preview and blocks saving them', async () => {
    renderSettingsPage();
    const start = await screen.findByLabelText('From (window 1)');
    fireEvent.change(start, { target: { value: '' } });

    expect(screen.getByText('Enter a start time.')).toBeInTheDocument();
    expect(screen.queryByText(/NaN:NaN/)).not.toBeInTheDocument();
    const sellPreview = screen.getByRole('table', { name: /sell price preview/i });
    expect(sellPreview).not.toHaveTextContent('22:00');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(api.patch).not.toHaveBeenCalled();

    fireEvent.change(start, { target: { value: '19:00' } });
    expect(sellPreview).toHaveTextContent(/19:00.*22:00/);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(api.patch).toHaveBeenCalledTimes(1));
  });

  it('keeps migrated neutral export defaults in an otherwise unchanged pricing save', async () => {
    persistedSettings.electricityPrice = {
      ...originalPricing,
      exportVatMultiplier: 1,
      exportAdditionalCosts: 0,
      exportTimeWindows: [],
    };
    renderSettingsPage();
    await screen.findByLabelText('Supplier markup');

    fireEvent.change(screen.getByLabelText('Supplier markup'), { target: { value: '0.06' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(api.patch).toHaveBeenCalledTimes(1));
    const payload = vi.mocked(api.patch).mock.calls[0][1] as {
      electricityPrice: Record<string, unknown>;
    };
    expect(payload.electricityPrice).toMatchObject({
      exportVatMultiplier: 1,
      exportAdditionalCosts: 0,
      exportTimeWindows: [],
    });
  });

  it('shows backend pricing validation details in the existing save feedback', async () => {
    renderSettingsPage();
    await screen.findByLabelText('Supplier markup');
    fireEvent.change(screen.getByLabelText('Supplier markup'), { target: { value: '0.06' } });
    vi.mocked(api.patch).mockRejectedValueOnce(Object.assign(
      new Error('Request failed with status code 400'),
      { response: { data: { detail: 'Export window threshold must be finite.' } } },
    ));

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByText('Export window threshold must be finite.')).toBeInTheDocument();
  });
});
