import { describe, expect, it } from 'vitest';
import { PerformanceResult } from '../../types';
import { coverageRuns, dailyStrategy, hourlyStrategyRows, weeklyFlowRows } from '../performance';

describe('weekly chart energy destinations', () => {
  it('exports below zero without changing raw energy or counting grid charging as home supply', () => {
    const energy = {
      homeConsumption: 3,
      solarToHome: 1,
      batteryToHome: 1,
      gridToHome: 1,
      solarToGrid: 2,
      batteryToGrid: 0.5,
      solarToBattery: 1,
      gridToBattery: 4,
      batteryCharged: 5,
      batteryDischarged: 1.5,
    };
    const data = {
      daily: [{ date: '2026-09-07', actualGridCost: -1, optimalGridCost: -2 }],
      periods: [{ date: '2026-09-07', actualEnergy: energy, optimalEnergy: energy }],
    } as PerformanceResult;
    const row = weeklyFlowRows(data, 'actual')[0];
    expect(row.solarExport).toBe(-2);
    expect(row.batteryExport).toBe(-0.5);
    expect(row.solarHome + row.batteryHome + row.gridHome).toBe(3);
    expect(row.gridHome).toBe(1);
    expect(row.gridCharge).toBe(4);
    expect(row.discharge).toBe(-1.5);
    expect(energy.solarToGrid).toBe(2);
    expect(energy.gridToBattery).toBe(4);
  });
});

describe('hindsight strategy summary', () => {
  const quiet = {
    homeConsumption: 1,
    gridImported: 1,
    gridExported: 0,
    solarToHome: 0,
    batteryToHome: 0,
    gridToHome: 1,
    solarToGrid: 0,
    batteryToGrid: 0,
    solarToBattery: 0,
    gridToBattery: 0,
    batteryCharged: 0,
    batteryDischarged: 0,
  };
  const charge = { ...quiet, gridImported: 3, gridToBattery: 2, batteryCharged: 2 };
  const discharge = {
    ...quiet,
    gridImported: 0,
    batteryToHome: 1,
    gridToHome: 0,
    batteryDischarged: 1,
  };
  const data = {
    timezone: 'Europe/Helsinki',
    daily: [
      {
        date: '2026-11-09',
        actualGridCost: 3,
        optimalGridCost: 2,
        actualWearCost: 0.1,
        optimalWearCost: 0.05,
      },
    ],
    periods: [
      // 02:00 and 02:15 local, cheap: hindsight charges, actual idles.
      {
        date: '2026-11-09',
        timestamp: '2026-11-09T00:00:00Z',
        buyPrice: 0.05,
        sellPrice: 0,
        actualEnergy: quiet,
        optimalEnergy: charge,
      },
      {
        date: '2026-11-09',
        timestamp: '2026-11-09T00:15:00Z',
        buyPrice: 0.07,
        sellPrice: 0,
        actualEnergy: quiet,
        optimalEnergy: charge,
      },
      // 18:00 local, dear: both discharge; then an unknown hour.
      {
        date: '2026-11-09',
        timestamp: '2026-11-09T16:00:00Z',
        buyPrice: 0.3,
        sellPrice: 0,
        actualEnergy: discharge,
        optimalEnergy: discharge,
      },
    ],
  } as unknown as PerformanceResult;

  it('weights prices by energy and names local charging hours', () => {
    const [day] = dailyStrategy(data);
    expect(day.optimal.chargedKwh).toBe(4);
    expect(day.optimal.chargePrice).toBeCloseTo(0.06);
    expect(day.optimal.chargeHours).toBe('02–03');
    expect(day.actual.chargePrice).toBeNull();
    expect(day.optimal.dischargePrice).toBeCloseTo(0.3);
    expect(day.costDifference).toBeCloseTo(1.05);
  });

  it('aggregates hours, keeps unknown hours empty and prices the difference', () => {
    const rows = hourlyStrategyRows(data);
    expect(rows).toHaveLength(17);
    expect(rows[0].optimalKwh).toBe(4);
    expect(rows[0].actualKwh).toBe(0);
    expect(rows[1].actualKwh).toBeNull();
    expect(rows[16].optimalKwh).toBe(-1);
    // Hindsight imported 2 kWh more in each charging quarter.
    expect(rows[0].costDifference).toBeCloseTo(-(2 * 0.05 + 2 * 0.07));
  });
});

describe('hourly strategy in a zone a half hour off UTC', () => {
  it('groups the quarters of each local hour', () => {
    const energy = (charged: number) =>
      ({
        batteryCharged: charged,
        batteryDischarged: 0,
        gridImported: 0,
        gridExported: 0,
      }) as never;
    // Asia/Kolkata (+05:30): 10:00 to 11:45 local, charging only from 11:00.
    const periods = [0, 15, 30, 45, 60, 75, 90, 105].map(minute => {
      const local = `2026-09-09T${String(10 + Math.floor(minute / 60)).padStart(2, '0')}:${String(
        minute % 60
      ).padStart(2, '0')}:00+05:30`;
      return {
        date: '2026-09-09',
        timestamp: local,
        buyPrice: 0.1,
        sellPrice: 0,
        actualEnergy: energy(minute >= 60 ? 1 : 0),
        optimalEnergy: energy(0),
      };
    });
    const rows = hourlyStrategyRows({ periods, timezone: 'Asia/Kolkata' } as never);
    expect(rows.map(row => [row.hour, row.actualKwh])).toEqual([
      ['2026-09-09T04:30:00.000Z', 0],
      ['2026-09-09T05:30:00.000Z', 4],
    ]);
  });
});

describe('coverage strip', () => {
  const at = (minute: number) => new Date(Date.UTC(2026, 8, 9, 0, minute)).toISOString();
  const excluded = (minute: number, reason: string) => ({
    date: '2026-09-09',
    period: minute / 15,
    timestamp: at(minute),
    reason,
  });

  it('counts each time slot once, with one primary reason', () => {
    const data = {
      periods: [{ timestamp: at(0) }, { timestamp: at(60) }],
      coverage: {
        excludedIntervals: [
          // One slot stored three times is one invalid quarter.
          excluded(15, 'duplicate quarter records'),
          excluded(15, 'duplicate quarter records'),
          excluded(15, 'duplicate quarter records'),
          // Invalid prices while below the reserve: invalid, not also backup.
          excluded(30, 'battery below the configured reserve (backup use)'),
          excluded(30, 'invalid energy or prices'),
          excluded(45, 'battery below the configured reserve (backup use)'),
          // An observed quarter is never also counted as excluded.
          excluded(60, 'duplicate quarter records'),
          excluded(75, 'missing'),
        ],
      },
    } as unknown as PerformanceResult;
    expect(coverageRuns(data)).toEqual([
      { status: 'observed', start: at(0), quarters: 1 },
      { status: 'invalid', start: at(15), quarters: 2 },
      { status: 'backup', start: at(45), quarters: 1 },
      { status: 'observed', start: at(60), quarters: 1 },
      { status: 'unknown', start: at(75), quarters: 1 },
    ]);
  });
});
