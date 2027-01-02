import React, { useState, useEffect } from 'react';
import { ComposedChart, Area, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, ReferenceLine, ReferenceArea, Customized } from 'recharts';
import { HourlyData, FormattedValue } from '../types';
import { periodToTimeRange } from '../utils/timeUtils';
import { DataResolution } from '../hooks/useUserPreferences';
import { toggle } from './settings/FormHelpers';

// Exported for unit testing without needing to render the full recharts tree.
// Always shown in the tooltip regardless of the "Show sell price" line toggle.
export function getSellPriceTooltipText(
  data: { sellPriceFormatted?: FormattedValue }
): string | null {
  if (!data.sellPriceFormatted) {
    return null;
  }
  return data.sellPriceFormatted.text;
}

// Home-load forecast split (#749). The dashboard draws consumption below the
// zero axis, so the returned values are negative.
//
//  - A future period whose API payload carries the breakdown stacks as
//    residual + planned (solid, filled), landing on the same curve
//    `homeConsumption` gives.
//  - An elapsed period's stack stays the measured `homeConsumption` (one
//    area, as before -- there's no "residual" on the measured side, a meter
//    gives one lump number). `forecastResidual`/`forecastTotal` then carry
//    the same residual+planned shape the period would have drawn as a
//    future one, so the chart can outline it (dotted, unfilled) over the
//    solid actual area -- the frozen forecast, for comparison, not a second
//    measurement. Scoped to hours where a plan was actually declared
//    (planned != 0) -- this is a plan-verification outline, not a general
//    forecast-accuracy one (that's the Prediction Accuracy page), so it
//    stays silent on ordinary hours.
//  - No breakdown available (overlay-free install): all residual, planned 0.
//
// Exported for unit testing without rendering the full recharts tree.
export function getHomeLoadSplit(
  hour: Partial<HourlyData> | undefined,
  homeConsumption: number
): {
  residual: number;
  planned: number;
  forecastResidual: number | null;
  forecastTotal: number | null;
} {
  const residual = hour?.predictedResidualLoad?.value;
  const planned = hour?.plannedManagedLoad?.value;
  const hasSplit = residual !== undefined && planned !== undefined;
  const isActual = hour?.dataSource === 'actual';

  if (hasSplit && !isActual) {
    return { residual: -residual, planned: -planned, forecastResidual: null, forecastTotal: null };
  }
  if (hasSplit && isActual && planned !== 0) {
    return {
      residual: -homeConsumption,
      planned: 0,
      forecastResidual: -residual,
      forecastTotal: -(residual + planned),
    };
  }
  return { residual: -homeConsumption, planned: 0, forecastResidual: null, forecastTotal: null };
}

const CustomTooltip = ({ active, payload, label, resolution }: any) => {
  if (active && payload && payload.length) {
    const data = payload[0].payload;

    // Get time range from period number stored in data
    const periodNum = data.periodNum;
    const isTomorrow = data.isTomorrow;
    const timeRange = periodToTimeRange(periodNum, resolution);
    const dayLabel = isTomorrow ? 'Tomorrow' : '';

    // Map chart dataKeys to their corresponding FormattedValue fields
    const getFormattedText = (dataKey: string): string => {
      switch (dataKey) {
        case 'solar':
          return data.solarProductionFormatted?.text || 'N/A';
        case 'home':
          return data.homeConsumptionFormatted?.text || 'N/A';
        case 'homeResidual':
          // Actual periods stack the measured total here; future periods the
          // residual (planned is the sibling area on top).
          return data.isActual
            ? (data.homeConsumptionFormatted?.text || 'N/A')
            : (data.homeResidualFormatted?.text || data.homeConsumptionFormatted?.text || 'N/A');
        case 'homePlanned':
          return data.homePlannedFormatted?.text || 'N/A';
        case 'forecastTotal':
          return data.forecastTotalFormatted?.text || 'N/A';
        case 'batteryOut':
          return data.batteryDischargedFormatted?.text || 'N/A';
        case 'batteryIn':
          return data.batteryChargedFormatted?.text || 'N/A';
        case 'gridIn':
          return data.gridImportedFormatted?.text || 'N/A';
        case 'gridOut':
          return data.gridExportedFormatted?.text || 'N/A';
        default:
          return 'N/A';
      }
    };

    // Filter out entries with zero values and price (since we handle price separately)
    // Also separate into sources and consumption
    const energyEntries = payload.filter((entry: any) =>
      entry.dataKey !== 'price' && entry.dataKey !== 'sell' && Math.abs(entry.value) > 0
    );
    const sources = energyEntries.filter((entry: any) => entry.value > 0);
    const consumption = energyEntries.filter((entry: any) => entry.value < 0);

    if (energyEntries.length === 0) {
      return null; // Don't show tooltip if all energy values are zero
    }

    const statusLabel = data.isActual ? '(Actual)' : '(Predicted)';

    return (
      <div className="bg-white dark:bg-gray-800 border border-gray-300 dark:border-gray-600 rounded-lg p-3 shadow-lg">
        <p className="font-semibold mb-2 text-gray-900 dark:text-white">
          {dayLabel ? `${dayLabel} ` : ''}Hour {timeRange} {statusLabel}
        </p>
        <div className="space-y-1 text-sm">
          {sources.length > 0 && (
            <>
              <p className="font-medium text-gray-700 dark:text-gray-300">Energy Sources:</p>
              {sources.map((entry: any, index: number) => (
                <p key={index} style={{ color: entry.color }} className="ml-2">
                  {entry.name}: {getFormattedText(entry.dataKey)}
                </p>
              ))}
            </>
          )}
          {consumption.length > 0 && (
            <>
              <p className="font-medium text-gray-700 dark:text-gray-300 mt-2">Energy Consumption:</p>
              {consumption.map((entry: any, index: number) => (
                <p key={index} style={{ color: entry.color }} className="ml-2">
                  {entry.name}: {getFormattedText(entry.dataKey)}
                </p>
              ))}
            </>
          )}
          {data.buyPriceFormatted && (
            <p className="text-gray-600 dark:text-gray-400 mt-2">
              Buy Price{data.isForecastPrice && ' (forecast)'}: {data.buyPriceFormatted.text}
            </p>
          )}
          {getSellPriceTooltipText(data) !== null && (
            <p className="text-gray-600 dark:text-gray-400">
              Sell Price{data.isForecastPrice && ' (forecast)'}: {getSellPriceTooltipText(data)}
            </p>
          )}
        </div>
      </div>
    );
  }
  return null;
};export const EnergyFlowChart: React.FC<{
  dailyViewData: HourlyData[];
  tomorrowData?: HourlyData[] | null;
  currentHour: number;
  resolution: DataResolution;
  showSellPrice: boolean;
  onShowSellPriceChange: (show: boolean) => void;
}> = ({ dailyViewData, tomorrowData, resolution, showSellPrice, onShowSellPriceChange }) => {
  
  // Helper function to get currency unit from price data
  const getCurrencyUnit = () => {
    const firstPriceData = dailyViewData.find(hour => hour.buyPrice?.unit);
    return firstPriceData?.buyPrice?.unit || '???';
  };

  // Get the actual currency unit for the chart label
  const currencyUnit = getCurrencyUnit();

  // Reactive dark mode detection — observes class changes on <html> to match Tailwind's 'class' strategy
  const [isDarkMode, setIsDarkMode] = useState(
    document.documentElement.classList.contains('dark')
  );

  useEffect(() => {
    const observer = new MutationObserver(() => {
      setIsDarkMode(document.documentElement.classList.contains('dark'));
    });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
    return () => observer.disconnect();
  }, []);
  
  const colors = {
    solar: '#fbbf24',        // Yellow
    battery: '#10b981',      // Green  
    grid: '#3b82f6',         // Blue (for both import and export)
    home: '#ef4444',         // Red — residual / unmanaged home load (#749)
    homePlanned: '#a855f7',  // Purple — planned managed load (Planned Consumption Changes, #749)
    gridExport: '#3b82f6',   // Same blue as grid import
    text: isDarkMode ? '#9CA3AF' : '#374151',
    gridLines: isDarkMode ? '#374151' : '#e5e7eb',
  };

  // Extract values from FormattedValue objects or fallback to raw numbers
  const getValue = (field: any) => {
    if (typeof field === 'object' && field?.value !== undefined) {
      return field.value;
    }
    return field || 0;
  };

  // Map each period to a chart data point positioned at the START of its hour
  // Period END positioning + stepBefore + zero anchor: bar fills correct slot, tooltip at period end
  const numDataPoints = dailyViewData?.length || 24;
  const chartData: any[] = Array.from({ length: numDataPoints }, (_, index) => {
    const dailyViewHour = dailyViewData?.[index];
    const isActual = dailyViewHour?.dataSource === 'actual';
    const periodNum = index;

    // Map unified API data format to chart format
    const solarProduction = getValue(dailyViewHour?.solarProduction);
    const homeConsumption = getValue(dailyViewHour?.homeConsumption);
    const batteryCharged = getValue(dailyViewHour?.batteryCharged) || 0;
    const batteryDischarged = getValue(dailyViewHour?.batteryDischarged) || 0;
    const gridImported = getValue(dailyViewHour?.gridImported) || 0;
    const gridExported = getValue(dailyViewHour?.gridExported) || 0;
    const { residual: homeResidual, planned: homePlanned, forecastResidual, forecastTotal } = getHomeLoadSplit(dailyViewHour, homeConsumption);

    // Midpoint positioning: period 0 (00:00-01:00) placed at x=0.5
    // Line passes through the middle of each period, tooltip snaps to nearest point
    const hourPosition = resolution === 'quarter-hourly' ? (periodNum + 0.5) / 4 : periodNum + 0.5;

    return {
      hour: hourPosition,
      periodNum,
      solar: solarProduction,
      batteryOut: batteryDischarged,
      gridIn: gridImported,
      home: -homeConsumption,
      homeResidual,
      homePlanned,
      forecastResidual,
      forecastTotal,
      batteryIn: batteryCharged > 0 ? -batteryCharged : 0,
      gridOut: gridExported > 0 ? -gridExported : 0,
      isActual,
      isTomorrow: false,
      price: getValue(dailyViewHour?.buyPrice) || null, // Treat zero/missing price as null for visual gaps
      sell: getValue(dailyViewHour?.sellPrice) || null, // Treat zero/missing price as null for visual gaps
      // Include FormattedValue objects for tooltip
      solarProductionFormatted: dailyViewHour?.solarProduction,
      homeConsumptionFormatted: dailyViewHour?.homeConsumption,
      homeResidualFormatted: dailyViewHour?.predictedResidualLoad,
      homePlannedFormatted: dailyViewHour?.plannedManagedLoad,
      forecastTotalFormatted: dailyViewHour?.predictedTotalLoad,
      batteryChargedFormatted: dailyViewHour?.batteryCharged,
      batteryDischargedFormatted: dailyViewHour?.batteryDischarged,
      gridImportedFormatted: dailyViewHour?.gridImported,
      gridExportedFormatted: dailyViewHour?.gridExported,
      buyPriceFormatted: dailyViewHour?.buyPrice,
      sellPriceFormatted: dailyViewHour?.sellPrice,
    };
  });


  // Append tomorrow's data with hour offset 24+
  const hasTomorrowData = tomorrowData && tomorrowData.length > 0;
  if (hasTomorrowData) {
    for (const [idx, hourData] of tomorrowData.entries()) {
      const rawPeriodNum = hourData.period ?? idx;
      // Normalize period numbers: API may return 96-191 (continuation from today) or 0-95
      const tomorrowPeriodsPerDay = resolution === 'quarter-hourly' ? 96 : 24;
      const periodNum = rawPeriodNum >= tomorrowPeriodsPerDay ? rawPeriodNum - tomorrowPeriodsPerDay : rawPeriodNum;
      const hourPosition = resolution === 'quarter-hourly'
        ? 24 + (periodNum + 0.5) / 4
        : 24 + periodNum + 0.5;

      const solarProduction = getValue(hourData?.solarProduction);
      const homeConsumption = getValue(hourData?.homeConsumption);
      const batteryCharged = getValue(hourData?.batteryCharged) || 0;
      const batteryDischarged = getValue(hourData?.batteryDischarged) || 0;
      const gridImported = getValue(hourData?.gridImported) || 0;
      const gridExported = getValue(hourData?.gridExported) || 0;
      const { residual: homeResidual, planned: homePlanned, forecastResidual, forecastTotal } = getHomeLoadSplit(hourData, homeConsumption);

      chartData.push({
        hour: hourPosition,
        periodNum,
        solar: solarProduction,
        batteryOut: batteryDischarged,
        gridIn: gridImported,
        home: -homeConsumption,
        homeResidual,
        homePlanned,
        forecastResidual,
        forecastTotal,
        batteryIn: batteryCharged > 0 ? -batteryCharged : 0,
        gridOut: gridExported > 0 ? -gridExported : 0,
        isActual: false,
        isTomorrow: true,
        price: getValue(hourData?.buyPrice) || null, // Treat zero/missing price as null for visual gaps
        sell: getValue(hourData?.sellPrice) || null, // Treat zero/missing price as null for visual gaps
        // Include FormattedValue objects for tooltip
        solarProductionFormatted: hourData?.solarProduction,
        homeConsumptionFormatted: hourData?.homeConsumption,
        homeResidualFormatted: hourData?.predictedResidualLoad,
        homePlannedFormatted: hourData?.plannedManagedLoad,
        forecastTotalFormatted: hourData?.predictedTotalLoad,
        batteryChargedFormatted: hourData?.batteryCharged,
        batteryDischargedFormatted: hourData?.batteryDischarged,
        gridImportedFormatted: hourData?.gridImported,
        gridExportedFormatted: hourData?.gridExported,
        isForecastPrice: hourData?.isForecastPrice ?? false,
        buyPriceFormatted: hourData?.buyPrice,
        sellPriceFormatted: hourData?.sellPrice,
      } as any);
    }
  }

  // Compute max hour for X-axis domain
  // Period 23 is at x=24, so today-only maxHour is naturally 24
  const maxHour = hasTomorrowData
    ? Math.ceil(Math.max(...chartData.map(d => d.hour)))
    : 24;


  // Explicit tick positions at whole hours
  const xAxisTicks = Array.from({ length: Math.ceil(maxHour) + 1 }, (_, i) => i);

  // Find predicted hours range for shading
  // Subtract half-period to get period START boundary (data points are at midpoints)
  const halfPeriod = resolution === 'quarter-hourly' ? 1 / 8 : 0.5;
  const firstPredictedIdx = chartData.findIndex(d => !d.isActual && !d.isTomorrow);
  const lastTodayIdx = chartData.findIndex(d => d.isTomorrow);
  const firstPredictedHour = firstPredictedIdx > -1 ? chartData[firstPredictedIdx].hour - halfPeriod : null;
  const lastTodayHour = lastTodayIdx > -1 ? chartData[lastTodayIdx - 1]?.hour + halfPeriod : maxHour;

  // Gate the single "Planned Load" legend row on there being an actual mark
  // for it to draw -- not just "a plan exists somewhere today" (#749
  // follow-up). Covers both renderings: a future plan stacks as
  // homePlanned != 0 (solid, filled); an elapsed plan draws the outlined
  // forecast shape once forecastTotal != null. Both use the same purple, so
  // one legend row covers both -- which one applies at a given hour is
  // already obvious from where it falls relative to "now".
  const hasPlannedLoad = chartData.some(d => d.homePlanned !== 0 || d.forecastTotal !== null);

  // A recharts <Customized> layer: for each elapsed period with a plan,
  // draws the frozen forecast shape -- the same residual+planned stack a
  // future period renders solid and filled, just as a dotted, unfilled
  // outline (with the residual/planned seam still marked) over the solid
  // measured Home Load area. Reads xAxisMap/yAxisMap off recharts' own
  // chart state (spread onto Customized's rendered element) rather than
  // recomputing pixel positions by hand.
  const ForecastOutline = (customizedProps: any) => {
    const xAxis = customizedProps.xAxisMap?.[0];
    const yAxis = customizedProps.yAxisMap?.[0];
    if (!xAxis || !yAxis) return null;
    const periodWidthDomain = resolution === 'quarter-hourly' ? 0.25 : 1;
    const barWidth = Math.max(2, Math.abs(xAxis.scale(periodWidthDomain) - xAxis.scale(0)) * 0.7);
    const zeroY = yAxis.scale(0);

    return (
      <g>
        {chartData.map((d: any, i: number) => {
          if (d.forecastTotal === null || d.forecastTotal === undefined) return null;
          const x = xAxis.scale(d.hour);
          const yTotal = yAxis.scale(d.forecastTotal);
          const ySeam = yAxis.scale(d.forecastResidual);
          return (
            <g key={`forecast-outline-${i}`}>
              <rect
                x={x - barWidth / 2}
                y={Math.min(zeroY, yTotal)}
                width={barWidth}
                height={Math.abs(yTotal - zeroY)}
                fill="none"
                stroke={colors.homePlanned}
                strokeWidth={1.5}
                strokeDasharray="2 2.5"
              />
              <line
                x1={x - barWidth / 2}
                x2={x + barWidth / 2}
                y1={ySeam}
                y2={ySeam}
                stroke={colors.homePlanned}
                strokeWidth={1.25}
                strokeDasharray="2 2.5"
              />
            </g>
          );
        })}
      </g>
    );
  };

  return (
    <div className="bg-white dark:bg-gray-800 p-6 rounded-lg shadow">
      <div className="flex justify-end mb-2">
        <div className="w-48">
          {toggle('Show sell price', showSellPrice, onShowSellPriceChange)}
        </div>
      </div>
      <div style={{ width: '100%', height: '400px' }}>
        <ResponsiveContainer>
          <ComposedChart
            data={chartData}
            margin={{ top: 20, right: 5, left: 5, bottom: 60 }}
          >
            <defs>
              {/* Solid colors for actual data */}
              <linearGradient id="solarActualGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.solar} stopOpacity="0.8"/>
                <stop offset="100%" stopColor={colors.solar} stopOpacity="0.1"/>
              </linearGradient>
              <linearGradient id="batteryActualGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.battery} stopOpacity="0.8"/>
                <stop offset="100%" stopColor={colors.battery} stopOpacity="0.1"/>
              </linearGradient>
              <linearGradient id="gridActualGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.grid} stopOpacity="0.8"/>
                <stop offset="100%" stopColor={colors.grid} stopOpacity="0.1"/>
              </linearGradient>
              <linearGradient id="homeActualGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.home} stopOpacity="0.8"/>
                <stop offset="100%" stopColor={colors.home} stopOpacity="0.1"/>
              </linearGradient>
              <linearGradient id="homePlannedActualGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.homePlanned} stopOpacity="0.8"/>
                <stop offset="100%" stopColor={colors.homePlanned} stopOpacity="0.1"/>
              </linearGradient>
              <linearGradient id="gridExportActualGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.gridExport} stopOpacity="0.8"/>
                <stop offset="100%" stopColor={colors.gridExport} stopOpacity="0.1"/>
              </linearGradient>
              <linearGradient id="batteryChargeActualGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.battery} stopOpacity="0.8"/>
                <stop offset="100%" stopColor={colors.battery} stopOpacity="0.1"/>
              </linearGradient>
              
              {/* Reduced opacity colors for predicted data */}
              <linearGradient id="solarPredictedGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.solar} stopOpacity="0.3"/>
                <stop offset="100%" stopColor={colors.solar} stopOpacity="0.05"/>
              </linearGradient>
              <linearGradient id="batteryPredictedGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.battery} stopOpacity="0.3"/>
                <stop offset="100%" stopColor={colors.battery} stopOpacity="0.05"/>
              </linearGradient>
              <linearGradient id="gridPredictedGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.grid} stopOpacity="0.3"/>
                <stop offset="100%" stopColor={colors.grid} stopOpacity="0.05"/>
              </linearGradient>
              <linearGradient id="homePredictedGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.home} stopOpacity="0.3"/>
                <stop offset="100%" stopColor={colors.home} stopOpacity="0.05"/>
              </linearGradient>
              <linearGradient id="gridExportPredictedGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.gridExport} stopOpacity="0.3"/>
                <stop offset="100%" stopColor={colors.gridExport} stopOpacity="0.05"/>
              </linearGradient>
              <linearGradient id="batteryChargePredictedGradient" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={colors.battery} stopOpacity="0.3"/>
                <stop offset="100%" stopColor={colors.battery} stopOpacity="0.05"/>
              </linearGradient>
            </defs>
            
            <CartesianGrid stroke={colors.gridLines} strokeOpacity={isDarkMode ? 0.12 : 0.3} strokeWidth={0.5} />
            <XAxis
              dataKey="hour"
              type="number"
              stroke={colors.text}
              tick={{ fill: colors.text, fontSize: 12 }}
              axisLine={{ stroke: colors.text }}
              tickLine={{ stroke: colors.text }}
              domain={[0, maxHour]}
              ticks={xAxisTicks}
              interval={0}
              label={{ value: 'Hour of Day', position: 'insideBottom', offset: -10, fill: colors.text }}
              tickFormatter={(hour: number) => {
                return (Math.floor(hour) % 24).toString().padStart(2, '0');
              }}
            />
            <YAxis
              width={60}
              stroke={colors.text}
              tick={{ fill: colors.text, fontSize: 12 }}
              label={{
                value: 'Energy (kWh)',
                angle: -90,
                position: 'insideLeft',
                style: { textAnchor: 'middle', dominantBaseline: 'central', fill: colors.text }
              }}
            />
            <YAxis
              yAxisId="price"
              orientation="right"
              width={60}
              stroke={colors.text}
              tick={{ fill: colors.text, fontSize: 11 }}
              tickFormatter={(value) => value.toLocaleString('sv-SE', {minimumFractionDigits: 2, maximumFractionDigits: 2})}
              label={{
                value: `Electricity Price (${currencyUnit}/kWh)`,
                angle: 90,
                position: 'insideRight',
                style: { textAnchor: 'middle', dominantBaseline: 'central', fill: colors.text }
              }}
            />
            <Tooltip content={<CustomTooltip resolution={resolution} />} />
            
            {/* Reference line at zero to separate sources from consumption */}
            <ReferenceLine y={0} stroke={colors.text} strokeWidth={2} />

            {/* ENERGY SOURCES - Single series, style by isActual */}
            <Area
              type="monotone"
              dataKey="solar"
              stackId="sources"
              stroke={colors.solar}
              fill="url(#solarActualGradient)"
              strokeWidth={2}
              name="Solar Production"
              isAnimationActive={false}
              dot={false}
              connectNulls
            />
            <Area
              type="monotone"
              dataKey="batteryOut"
              stackId="sources"
              stroke={colors.battery}
              fill="url(#batteryActualGradient)"
              strokeWidth={2}
              name="Battery Discharge"
              isAnimationActive={false}
              dot={false}
              connectNulls
            />
            <Area
              type="monotone"
              dataKey="gridIn"
              stackId="sources"
              stroke={colors.grid}
              fill="url(#gridActualGradient)"
              strokeWidth={2}
              name="Grid Import"
              isAnimationActive={false}
              dot={false}
              connectNulls
            />
            {/* ENERGY CONSUMPTION - Home Load (#749). Future periods stack
                residual + planned (Planned Consumption Changes, e.g. EV
                charging), solid and filled. An elapsed period with a plan
                keeps the measured total as the base area (planned == 0 here
                -- a meter gives one lump number, not a residual/planned
                split), and ForecastOutline below draws the frozen forecast
                shape (residual + planned stacked to the total, same as a
                future period would) as a dotted, unfilled outline over it,
                so actual-vs-planned reads at a glance. An overlay-free
                install is all residual, unchanged. */}
            <Area
              type="monotone"
              dataKey="homeResidual"
              stackId="consumption"
              stroke={colors.home}
              fill="url(#homeActualGradient)"
              strokeWidth={2}
              name="Home Load"
              isAnimationActive={false}
              dot={false}
              connectNulls
            />
            <Area
              type="monotone"
              dataKey="homePlanned"
              stackId="consumption"
              stroke={colors.homePlanned}
              fill="url(#homePlannedActualGradient)"
              strokeWidth={2}
              name="Planned Load"
              isAnimationActive={false}
              dot={false}
              connectNulls
            />
            {/* Invisible line purely to feed the shared Tooltip's payload --
                ForecastOutline (a Customized layer) draws the actual visual
                mark, but isn't a data series recharts' Tooltip knows about. */}
            <Line
              type="monotone"
              dataKey="forecastTotal"
              stroke={colors.homePlanned}
              strokeWidth={0}
              name="Forecast Total"
              isAnimationActive={false}
              dot={false}
              activeDot={false}
              legendType="none"
              connectNulls={false}
            />
            <Customized component={ForecastOutline} />
            <Area
              type="monotone"
              dataKey="batteryIn"
              stackId="consumption"
              stroke={colors.battery}
              fill="url(#batteryChargeActualGradient)"
              strokeWidth={2}
              name="Battery Charge"
              isAnimationActive={false}
              dot={false}
              connectNulls
            />
            <Area
              type="monotone"
              dataKey="gridOut"
              stackId="consumption"
              stroke={colors.gridExport}
              fill="url(#gridExportActualGradient)"
              strokeWidth={2}
              name="Grid Export"
              isAnimationActive={false}
              dot={false}
              connectNulls
            />
            {/* Overlay for predicted hours (today only) */}
            {firstPredictedHour !== null && (
              <ReferenceArea
                x1={firstPredictedHour}
                x2={lastTodayHour}
                fill={isDarkMode ? 'rgba(120,120,120,0.12)' : 'rgba(120,120,120,0.10)'}
                ifOverflow="hidden"
              />
            )}

            {/* Grey background for tomorrow's data */}
            {hasTomorrowData && (
              <ReferenceArea
                x1={24}
                x2={maxHour}
                fill={isDarkMode ? 'rgba(120,120,120,0.12)' : 'rgba(120,120,120,0.08)'}
              />
            )}

            {/* Today/tomorrow divider */}
            {hasTomorrowData && (
              <ReferenceLine
                x={24}
                stroke="#9CA3AF"
                strokeWidth={0.5}
                strokeOpacity={0.4}
                label={{ value: 'Tomorrow', position: 'insideTopRight', fontSize: 11, fill: '#9CA3AF', fillOpacity: 0.4 }}
              />
            )}

            {/* Price line on secondary Y-axis */}
            <Line
              type="monotone"
              dataKey="price"
              yAxisId="price"
              stroke="#9CA3AF"
              strokeWidth={1.5}
              dot={false}
              name="Buy Price"
              connectNulls={false}
            />
            {showSellPrice && (
              <Line
                type="monotone"
                dataKey="sell"
                yAxisId="price"
                stroke="#f59e0b"
                strokeWidth={1.5}
                strokeDasharray="4 3"
                dot={false}
                name="Sell Price"
                connectNulls={false}
              />
            )}
          </ComposedChart>
        </ResponsiveContainer>
      </div>

      {/* Custom Legend - showing main categories and actual/predicted distinction */}
      <div className="flex flex-wrap justify-center gap-6 mt-1 text-sm">
        <div className="flex items-center">
          <div className="w-4 h-3 rounded mr-2" style={{ backgroundColor: colors.solar }}></div>
          <span className="text-gray-700 dark:text-gray-300">Solar Production</span>
        </div>
        <div className="flex items-center">
          <div className="w-4 h-3 rounded mr-2" style={{ backgroundColor: colors.battery }}></div>
          <span className="text-gray-700 dark:text-gray-300">Battery Charge / Discharge</span>
        </div>
        <div className="flex items-center">
          <div className="w-4 h-3 rounded mr-2" style={{ backgroundColor: colors.grid }}></div>
          <span className="text-gray-700 dark:text-gray-300">Grid Import / Export</span>
        </div>
        <div className="flex items-center">
          <div className="w-4 h-3 rounded mr-2" style={{ backgroundColor: colors.home }}></div>
          <span className="text-gray-700 dark:text-gray-300">Home Load</span>
        </div>
        {hasPlannedLoad && (
          <div className="flex items-center">
            <div className="w-4 h-3 rounded mr-2" style={{ backgroundColor: colors.homePlanned }}></div>
            <span className="text-gray-700 dark:text-gray-300">Planned Load</span>
          </div>
        )}
        <div className="flex items-center">
          <div className="w-4 h-1" style={{ backgroundColor: '#9CA3AF', borderStyle: 'dashed', borderWidth: '1px 0' }}></div>
          <span className="text-gray-700 dark:text-gray-300 ml-2">Buy Price</span>
        </div>
        {showSellPrice && (
          <div className="flex items-center">
            <div className="w-4 h-1" style={{ backgroundColor: '#f59e0b', borderStyle: 'dashed', borderWidth: '1px 0' }}></div>
            <span className="text-gray-700 dark:text-gray-300 ml-2">Sell Price</span>
          </div>
        )}
      </div>
    </div>
  );
};