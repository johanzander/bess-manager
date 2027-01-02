import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import DashboardPage from '../DashboardPage';
import api from '../../lib/api';
import * as scheduleApi from '../../api/scheduleApi';
import { toISODate } from '../../utils/timeUtils';

// Heavy child components are faked so the tests can assert (a) which `date`
// each date-aware child receives and (b) that live-only widgets are hidden on
// historical days. Same approach as SavingsPage.test.tsx.
vi.mock('../../components/EnergyFlowCards', () => ({
  default: ({ date }: { date?: string }) => (
    <div data-testid="energy-flow-cards">{date ?? 'live'}</div>
  ),
}));
vi.mock('../../components/BatteryModeTimeline', () => ({
  BatteryModeTimeline: ({ date }: { date?: string }) => (
    <div data-testid="battery-mode-timeline">{date ?? 'live'}</div>
  ),
}));
vi.mock('../../components/EnergyFlowChart', () => ({
  EnergyFlowChart: ({ dailyViewData }: { dailyViewData?: unknown[] }) => (
    <div data-testid="energy-flow-chart">{dailyViewData?.length ?? 0}</div>
  ),
}));
vi.mock('../../components/BatteryLevelChart', () => ({
  BatteryLevelChart: () => <div data-testid="battery-level-chart" />,
}));
vi.mock('../../components/SystemStatusCard', () => ({
  default: ({ date }: { date?: string }) => (
    <div data-testid="system-status-card">{date ?? 'live'}</div>
  ),
  StatusCard: () => null,
}));
vi.mock('../../components/AlertBanner', () => ({ default: () => null }));
vi.mock('../../components/DeprecationBanner', () => ({ default: () => null }));
vi.mock('../../components/ForceModeControl', () => ({
  default: () => <div data-testid="force-mode-control" />,
}));
vi.mock('../../components/RuntimeFailureAlerts', () => ({
  RuntimeFailureAlerts: () => null,
}));
vi.mock('../../hooks/useRuntimeFailures', () => ({
  useRuntimeFailures: () => ({
    failures: [],
    dismissFailure: vi.fn(),
    dismissAllFailures: vi.fn(),
  }),
}));
vi.mock('../../hooks/useHealthRecoveries', () => ({
  useHealthRecoveries: () => ({ recoveries: [], acknowledgeRecoveries: vi.fn() }),
}));
vi.mock('../../hooks/useUserPreferences', () => ({
  useUserPreferences: () => ({
    dataResolution: 'quarter-hourly',
    setDataResolution: vi.fn(),
    showSellPrice: false,
    setShowSellPrice: vi.fn(),
  }),
}));

const today = new Date();
const yesterday = new Date();
yesterday.setDate(today.getDate() - 1);

const renderDashboard = () =>
  render(
    <DashboardPage
      onLoadingChange={vi.fn()}
      settings={{} as never}
    />,
  );

let dashboardSettings: { showForceMode: boolean } | undefined;
let tomorrowData: { isForecastPrice: boolean }[] | null;

describe('DashboardPage', () => {
  beforeEach(() => {
    dashboardSettings = undefined;
    tomorrowData = null;
    vi.restoreAllMocks();
    vi.spyOn(scheduleApi, 'fetchAvailableDashboardDates').mockResolvedValue([
      toISODate(yesterday),
      toISODate(today),
    ]);
    vi.spyOn(api, 'get').mockImplementation((url: string) => {
      if (url === '/api/dashboard') {
        return Promise.resolve({
          data: {
            hourlyData: [{ hour: 0 }],
            tomorrowData,
            currentHour: 0,
            summary: {},
            totals: {},
          },
        });
      }
      if (url === '/api/dashboard-health-summary') {
        return Promise.resolve({
          data: {
            hasCriticalErrors: false,
            hasWarnings: false,
            criticalIssues: [],
            totalCriticalIssues: 0,
            timestamp: '',
          },
        });
      }
      if (url === '/api/historical-data-status') {
        return Promise.resolve({ data: { isIncomplete: false } });
      }
      if (url === '/api/settings') {
        return Promise.resolve({ data: { dashboard: dashboardSettings } });
      }
      return Promise.resolve({ data: {} });
    });
  });

  it('defaults to today (live) and shows the live System Overview', async () => {
    renderDashboard();

    expect(await screen.findByTestId('energy-flow-cards')).toHaveTextContent('live');
    expect(screen.getByTestId('battery-mode-timeline')).toHaveTextContent('live');
    expect(screen.getByText('System Overview')).toBeInTheDocument();
    expect(screen.getByTestId('system-status-card')).toHaveTextContent('live');
  });

  it.each([
    [true, 1],
    [false, 0],
  ])('says so when tomorrow is planned on forecast prices: %s', async (isForecastPrice, notes) => {
    tomorrowData = [{ isForecastPrice }];
    renderDashboard();
    await screen.findByTestId('energy-flow-cards');
    expect(screen.queryAllByText(/based on forecast prices/)).toHaveLength(notes);
  });

  it('threads the selected date to every date-aware widget on a past day', async () => {
    renderDashboard();
    await screen.findByTestId('energy-flow-cards');

    const prevDayButton = screen
      .getAllByRole('button')
      .find((b) => b.querySelector('svg.lucide-chevron-left'));
    expect(prevDayButton).toBeDefined();
    fireEvent.click(prevDayButton as HTMLElement);

    const iso = toISODate(yesterday);
    await waitFor(() => {
      expect(screen.getByTestId('energy-flow-cards')).toHaveTextContent(iso);
    });
    expect(screen.getByTestId('battery-mode-timeline')).toHaveTextContent(iso);
    // System Overview stays, now scoped to the historical day (it renders only
    // that day's Cost & Savings; the live tiles are handled inside the card).
    expect(screen.getByText('System Overview')).toBeInTheDocument();
    expect(screen.getByTestId('system-status-card')).toHaveTextContent(iso);
  });

  it('hides the force mode buttons unless the setting is on', async () => {
    dashboardSettings = { showForceMode: false };
    renderDashboard();
    await screen.findByTestId('energy-flow-cards');
    expect(screen.queryByTestId('force-mode-control')).not.toBeInTheDocument();
  });

  it('shows the force mode buttons when the setting is on', async () => {
    dashboardSettings = { showForceMode: true };
    renderDashboard();
    expect(await screen.findByTestId('force-mode-control')).toBeInTheDocument();
  });
});
