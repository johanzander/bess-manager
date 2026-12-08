import { act, render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../../api/scheduleApi', () => ({
  getForceMode: vi.fn(),
  clearForceMode: vi.fn(),
  setForceMode: vi.fn(),
}));

import ForceModeBanner from '../ForceModeBanner';
import ForceModeControl from '../ForceModeControl';
import { ForceModeProvider } from '../ForceModeContext';
import { getForceMode, setForceMode } from '../../api/scheduleApi';

const inactive = {
  active: false,
  mode: null,
  activatedAt: null,
  supportedModes: ['IDLE', 'SOLAR_STORAGE'],
};

// What the API answers before setup is complete or while the backend starts.
const notReady = Object.assign(new Error('Request failed with status code 503'), {
  response: { status: 503 },
});

const renderBannerAndControl = () =>
  render(
    <ForceModeProvider>
      <ForceModeBanner />
      <ForceModeControl />
    </ForceModeProvider>,
  );

describe('ForceModeProvider', () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => vi.useRealTimers());

  it('serves the banner and the control from one fetch', async () => {
    vi.mocked(getForceMode).mockResolvedValue(inactive);
    renderBannerAndControl();
    await screen.findByRole('button', { name: 'Standby' });
    expect(getForceMode).toHaveBeenCalledTimes(1);
  });

  it('a mode set in the control shows in the banner without a refetch', async () => {
    vi.mocked(getForceMode).mockResolvedValue(inactive);
    vi.mocked(setForceMode).mockResolvedValue({
      ...inactive,
      active: true,
      mode: 'IDLE',
      activatedAt: '2026-11-13T10:00:00+00:00',
    });
    renderBannerAndControl();

    fireEvent.click(await screen.findByRole('button', { name: 'Standby' }));
    fireEvent.click(screen.getByRole('button', { name: 'Force Standby' }));

    expect(await screen.findByText(/Force mode: Standby/)).toBeInTheDocument();
    expect(getForceMode).toHaveBeenCalledTimes(1);
  });

  it('a poll that was in flight when the mode changed does not bring the old mode back', async () => {
    vi.useFakeTimers();
    vi.mocked(getForceMode).mockResolvedValueOnce(inactive);
    vi.mocked(setForceMode).mockResolvedValue({
      ...inactive,
      active: true,
      mode: 'IDLE',
      activatedAt: '2026-11-13T10:00:00+00:00',
    });
    renderBannerAndControl();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    let answerPoll: (state: typeof inactive) => void = () => {};
    vi.mocked(getForceMode).mockReturnValueOnce(
      new Promise((resolve) => {
        answerPoll = resolve;
      }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });

    fireEvent.click(screen.getByRole('button', { name: 'Standby' }));
    fireEvent.click(screen.getByRole('button', { name: 'Force Standby' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    await act(async () => {
      answerPoll(inactive);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(screen.getByText(/Force mode: Standby/)).toBeInTheDocument();
  });

  it('a fetch that failed while the backend was starting is retried', async () => {
    vi.useFakeTimers();
    vi.mocked(getForceMode)
      .mockRejectedValueOnce(notReady)
      .mockResolvedValue(inactive);
    renderBannerAndControl();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.queryByRole('button', { name: 'Standby' })).not.toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });

    expect(screen.getByRole('button', { name: 'Standby' })).toBeInTheDocument();
  });

  it('stays quiet while the backend is not ready', async () => {
    vi.mocked(getForceMode).mockRejectedValue(notReady);
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    renderBannerAndControl();
    await act(async () => {});
    expect(getForceMode).toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();
    consoleError.mockRestore();
  });

  it('logs any other failure', async () => {
    vi.mocked(getForceMode).mockRejectedValue(new Error('Network Error'));
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    renderBannerAndControl();
    await act(async () => {});
    expect(consoleError).toHaveBeenCalled();
    consoleError.mockRestore();
  });
});
