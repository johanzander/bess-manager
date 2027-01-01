import { render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import api from '../../lib/api';
import InverterStatusDashboard from '../InverterStatusDashboard';

// The plan's row for the current period: released to the inverter's self-use.
const plannedGroup = {
  startTime: '00:00',
  endTime: '23:59',
  vppPowerPct: 0,
  vppRemoteControl: false,
  dominantIntent: 'SOLAR_STORAGE',
  intentCounts: { SOLAR_STORAGE: 96 },
  periodCount: 96,
  durationMinutes: 1440,
  chargePowerRate: 100,
  dischargePowerRate: 0,
  gridCharge: false,
  plannedLoadKwh: 0,
  solarToBatteryKwh: 0,
  gridToBatteryKwh: 0,
};

const mockApi = (status: Record<string, unknown>) =>
  vi.spyOn(api, 'get').mockImplementation(async (url: string) => {
    if (url === '/api/inverter/status') {
      return { data: { controlModel: 'vpp_power', ...status } };
    }
    if (url === '/api/inverter/schedule') {
      return {
        data: {
          controlModel: 'vpp_power',
          touIntervals: [],
          scheduleData: [],
          periodGroups: [plannedGroup],
          tomorrowPeriodGroups: null,
        },
      };
    }
    return { data: { hourlyData: [] } };
  });

afterEach(() => vi.restoreAllMocks());

describe('InverterStatusDashboard current VPP mode', () => {
  it('shows the commanded mode when the discharge inhibit overrides the plan', async () => {
    mockApi({ dischargeInhibitActive: true, vppPowerPct: 1, vppRemoteControl: true });
    render(<InverterStatusDashboard />);
    expect(await screen.findByText('+1% (Remote)')).toBeInTheDocument();
    expect(screen.queryByText('0% (Local)')).not.toBeInTheDocument();
  });

  it('says so when nothing has been commanded yet, instead of showing the plan', async () => {
    mockApi({ dischargeInhibitActive: false });
    render(<InverterStatusDashboard />);
    expect(await screen.findByText('Unavailable')).toBeInTheDocument();
  });
});
