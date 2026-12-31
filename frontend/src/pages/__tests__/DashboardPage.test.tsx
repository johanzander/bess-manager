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
vi.mock('../../components/ForceModeControl', () => ({ default: () => null }));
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

describe('DashboardPage historical day navigation', () => {
  beforeEach(() => {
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
});

describe('DashboardPage replan now', () => {
  let dashboardLoads: number;

  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.spyOn(scheduleApi, 'fetchAvailableDashboardDates').mockResolvedValue([
      toISODate(yesterday),
      toISODate(today),
    ]);
    dashboardLoads = 0;
    vi.spyOn(api, 'get').mockImplementation((url: string) => {
      if (url === '/api/dashboard') {
        dashboardLoads += 1;
        return Promise.resolve({ data: { hourlyData: [{ hour: 0 }] } });
      }
      return Promise.resolve({ data: {} });
    });
  });

  it('replans, says so and reloads the dashboard', async () => {
    const post = vi.spyOn(api, 'post').mockResolvedValue({ data: { success: true } });
    renderDashboard();
    await screen.findByTestId('battery-mode-timeline');
    const timelineBefore = screen.getByTestId('battery-mode-timeline');
    const loadsBefore = dashboardLoads;

    fireEvent.click(screen.getByRole('button', { name: 'Replan now' }));

    expect(await screen.findByText('Plan updated')).toBeInTheDocument();
    expect(post).toHaveBeenCalledWith('/api/schedule/replan');
    await waitFor(() => expect(dashboardLoads).toBeGreaterThan(loadsBefore));
    // Self-polling widgets are remounted, so they fetch the new plan too.
    expect(screen.getByTestId('battery-mode-timeline')).not.toBe(timelineBefore);
  });

  it('cannot be pressed again while a replan runs', async () => {
    vi.spyOn(api, 'post').mockReturnValue(new Promise(() => {}));
    renderDashboard();
    await screen.findByTestId('battery-mode-timeline');

    fireEvent.click(screen.getByRole('button', { name: 'Replan now' }));

    expect(await screen.findByRole('button', { name: 'Replanning…' })).toBeDisabled();
  });

  it('reports a failed replan and can be retried', async () => {
    vi.spyOn(api, 'post').mockRejectedValue(new Error('500'));
    renderDashboard();
    await screen.findByTestId('battery-mode-timeline');

    fireEvent.click(screen.getByRole('button', { name: 'Replan now' }));

    expect(await screen.findByText(/Replan failed/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Replan now' })).toBeEnabled();
  });

  it('is not offered on a past day', async () => {
    renderDashboard();
    await screen.findByTestId('battery-mode-timeline');
    const prevDayButton = screen
      .getAllByRole('button')
      .find((b) => b.querySelector('svg.lucide-chevron-left'));
    fireEvent.click(prevDayButton as HTMLElement);

    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Replan now' })).not.toBeInTheDocument(),
    );
  });

  it('keeps a past day on screen when a replan started today finishes', async () => {
    let finishReplan!: (value: unknown) => void;
    vi.spyOn(api, 'post').mockReturnValue(new Promise((resolve) => (finishReplan = resolve)));
    renderDashboard();
    await screen.findByTestId('battery-mode-timeline');
    fireEvent.click(screen.getByRole('button', { name: 'Replan now' }));
    const prevDayButton = screen
      .getAllByRole('button')
      .find((b) => b.querySelector('svg.lucide-chevron-left'));
    fireEvent.click(prevDayButton as HTMLElement);
    const iso = toISODate(yesterday);
    await waitFor(() =>
      expect(screen.getByTestId('battery-mode-timeline')).toHaveTextContent(iso),
    );

    const loadsBefore = dashboardLoads;
    finishReplan({ data: { success: true } });

    await waitFor(() => expect(dashboardLoads).toBeGreaterThan(loadsBefore));
    const lastLoad = vi
      .mocked(api.get)
      .mock.calls.filter(([url]) => url === '/api/dashboard')
      .at(-1);
    expect(lastLoad?.[1]?.params).toMatchObject({ date: iso });
  });
});
