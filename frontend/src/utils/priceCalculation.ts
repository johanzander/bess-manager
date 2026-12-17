import type { ElectricitySettings, PriceAdjustmentWindow } from '../types';

export const PREVIEW_SPOT_PRICES = [-0.1, 0, 0.05, 0.1, 0.25] as const;
export const PRICING_DISPLAY_PRECISION = 4;
const PRICE_WINDOW_INTERVAL_MINUTES = 15;
export const PRICE_WINDOW_STEP_SECONDS = PRICE_WINDOW_INTERVAL_MINUTES * 60;

export interface PriceTimeBlock {
  start: string;
  end: string;
  activeWindows: PriceAdjustmentWindow[];
}

export interface BasePriceFormula {
  expression: string;
  calculation: string;
  simplifiedExpression: string;
  simplifiedSpotMultiplier: number;
  simplifiedAmount: number;
}

export interface PriceFormulaRange {
  condition: string;
  spotFactorAdjustments: number[];
  amountAdjustments: number[];
  totalSpotMultiplier: number;
  totalAmount: number;
  expression: string;
  calculation: string;
  simplifiedExpression: string;
}

export interface PriceFormulaBlock extends PriceTimeBlock {
  ranges: PriceFormulaRange[];
  monthLabel?: string;
}

export interface PricePreview {
  timeBlocks: PriceTimeBlock[];
  rows: Array<{
    spot: number;
    basePrice: number;
    pricesByTimeBlock: number[];
  }>;
}

export const PRICING_MONTHS = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
] as const;

export const isWindowInMonth = (window: PriceAdjustmentWindow, month: number): boolean =>
  !window.months?.length || window.months.includes(month);

export const hasSeasonalWindows = (windows: PriceAdjustmentWindow[]): boolean =>
  windows.some(window => PRICING_MONTHS.some((_, index) => !isWindowInMonth(window, index + 1)));

const formatMonthGroup = (months: number[]): string => {
  const count = PRICING_MONTHS.length;
  if (months.length === count) return 'All year';

  const ranges: string[] = [];
  const shortName = (month: number) => PRICING_MONTHS[month - 1].slice(0, 3);
  for (const start of months) {
    const previous = start === 1 ? count : start - 1;
    if (months.includes(previous)) continue;

    let end = start;
    while (months.includes(end % count + 1)) end = end % count + 1;
    ranges.push(start === end ? shortName(start) : `${shortName(start)}–${shortName(end)}`);
  }
  return ranges.join(', ');
};

const groupFormulaMonths = (blocks: PriceTimeBlock[]) =>
  blocks.flatMap(block => {
    const groups = new Map<string, { activeWindows: PriceAdjustmentWindow[]; months: number[] }>();
    PRICING_MONTHS.forEach((_, index) => {
      const month = index + 1;
      const matchingIndexes = block.activeWindows.flatMap((window, windowIndex) =>
        isWindowInMonth(window, month) ? [windowIndex] : [],
      );
      const key = matchingIndexes.join(',');
      const group = groups.get(key);
      if (group) {
        group.months.push(month);
      } else {
        groups.set(key, {
          activeWindows: matchingIndexes.map(windowIndex => block.activeWindows[windowIndex]),
          months: [month],
        });
      }
    });
    return [...groups.values()].map(({ activeWindows, months }) => ({
      ...block, activeWindows, monthLabel: formatMonthGroup(months),
    }));
  });

const minutesFromTime = (time: string): number => {
  const [hours, minutes] = time.split(':').map(Number);
  return hours * 60 + minutes;
};

export const isPriceWindowTime = (time: string): boolean =>
  /^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(time)
  && minutesFromTime(time) % PRICE_WINDOW_INTERVAL_MINUTES === 0;

const timeFromMinutes = (minutes: number): string => {
  if (minutes === 1440) return '24:00';
  const hours = Math.floor(minutes / 60);
  const remainingMinutes = minutes % 60;
  return `${String(hours).padStart(2, '0')}:${String(remainingMinutes).padStart(2, '0')}`;
};

const isTimeInWindow = (time: string, window: PriceAdjustmentWindow): boolean => {
  const timeMinutes = minutesFromTime(time);
  const start = minutesFromTime(window.start);
  const end = minutesFromTime(window.end);

  if (start === end) return true;
  if (start < end) return start <= timeMinutes && timeMinutes < end;
  return timeMinutes >= start || timeMinutes < end;
};

const spotMatchesWindow = (spot: number, window: PriceAdjustmentWindow): boolean => {
  switch (window.op) {
    case 'any':
      return true;
    case 'gt':
      return spot > window.threshold;
    case 'ge':
      return spot >= window.threshold;
    case 'eq':
      return spot === window.threshold;
    case 'lt':
      return spot < window.threshold;
    case 'le':
      return spot <= window.threshold;
  }
};

type PriceSide = 'buy' | 'sell';
type PriceTerms = {
  multiplier: number;
  baseAmount: number;
  vatMultiplier: number;
  additionalCosts: number;
};

const getPriceTerms = (settings: ElectricitySettings, side: PriceSide): PriceTerms =>
  side === 'buy' ? {
    multiplier: settings.spotMultiplier,
    baseAmount: settings.markupRate,
    vatMultiplier: settings.vatMultiplier,
    additionalCosts: settings.additionalCosts,
  } : {
    multiplier: settings.exportSpotMultiplier,
    baseAmount: settings.taxReduction,
    vatMultiplier: settings.exportVatMultiplier,
    additionalCosts: settings.exportAdditionalCosts,
  };

const getWindowTerms = ({ multiplier, baseAmount }: PriceTerms, windows: PriceAdjustmentWindow[]) => {
  const spotFactorAdjustments = windows.map(window => window.spotFactor).filter(factor => factor !== 0);
  const amountAdjustments = [baseAmount, ...windows.map(window => window.amount)]
    .filter(amount => amount !== 0);
  return {
    spotFactorAdjustments,
    amountAdjustments,
    totalSpotMultiplier: multiplier + spotFactorAdjustments.reduce((total, factor) => total + factor, 0),
    totalAmount: amountAdjustments.reduce((total, amount) => total + amount, 0),
  };
};

const calculatePriceWithWindows = (spot: number, terms: PriceTerms, windows: PriceAdjustmentWindow[]): number => {
  const { totalSpotMultiplier, totalAmount } = getWindowTerms(terms, windows);
  return (spot * totalSpotMultiplier + totalAmount) * terms.vatMultiplier + terms.additionalCosts;
};

export const calculateBuyPrice = (spot: number, settings: ElectricitySettings): number =>
  calculatePriceWithWindows(spot, getPriceTerms(settings, 'buy'), []);

export const calculateSellPrice = (
  spot: number,
  settings: ElectricitySettings,
  localTime: string,
  localMonth: number,
): number => {
  const windows = settings.exportTimeWindows.filter(
    (window) => isWindowInMonth(window, localMonth) &&
      isTimeInWindow(localTime, window) && spotMatchesWindow(spot, window),
  );
  return calculatePriceWithWindows(spot, getPriceTerms(settings, 'sell'), windows);
};

const minuteBoundaries = (windows: PriceAdjustmentWindow[]): number[] => {
  const boundaries = new Set([0, 1440]);
  windows.forEach((window) => {
    if (window.start !== window.end) {
      boundaries.add(minutesFromTime(window.start));
      boundaries.add(minutesFromTime(window.end));
    }
  });
  return [...boundaries].sort((a, b) => a - b);
};

export const getPriceTimeBlocks = (windows: PriceAdjustmentWindow[]): PriceTimeBlock[] => {
  const boundaries = minuteBoundaries(windows);
  return boundaries.slice(0, -1).map((start, index) => {
    const end = boundaries[index + 1];
    const localStart = timeFromMinutes(start);

    return {
      start: localStart,
      end: timeFromMinutes(end),
      activeWindows: windows.filter((window) => isTimeInWindow(localStart, window)),
    };
  });
};

interface SpotRange {
  condition: string;
  sample: number;
}

const formatNumber = (value: number): string => String(value);

const formatSignedTerm = (value: number, format: (absoluteValue: number) => string): string =>
  `${value < 0 ? ' - ' : ' + '}${format(Math.abs(value))}`;

const formatSignedPrice = (value: number): string =>
  formatSignedTerm(value, (absoluteValue) =>
    formatPriceForDisplay(absoluteValue, PRICING_DISPLAY_PRECISION),
  );

const getSpotRanges = (windows: PriceAdjustmentWindow[]): SpotRange[] => {
  const thresholds = [...new Set(
    windows
      .filter((window) => window.op !== 'any')
      .map((window) => window.threshold),
  )].sort((a, b) => a - b);

  if (thresholds.length === 0) return [{ condition: 'all spot prices', sample: 0 }];

  const ranges: SpotRange[] = [];
  thresholds.forEach((threshold, index) => {
    if (index === 0) {
      ranges.push({ condition: `spot < ${formatNumber(threshold)}`, sample: threshold - 1 });
    } else {
      const previous = thresholds[index - 1];
      ranges.push({
        condition: `${formatNumber(previous)} < spot < ${formatNumber(threshold)}`,
        sample: previous + (threshold - previous) / 2,
      });
    }
    ranges.push({ condition: `spot = ${formatNumber(threshold)}`, sample: threshold });
  });

  const lastThreshold = thresholds[thresholds.length - 1];
  ranges.push({
    condition: `spot > ${formatNumber(lastThreshold)}`,
    sample: lastThreshold + 1,
  });
  return ranges;
};

const generateBasePriceFormula = (
  side: PriceSide,
  { multiplier, baseAmount, vatMultiplier, additionalCosts }: PriceTerms,
): BasePriceFormula => {
  const simplifiedSpotMultiplier = multiplier * vatMultiplier;
  const simplifiedAmount = baseAmount * vatMultiplier + additionalCosts;
  const calculation =
    `(spot × ${formatNumber(multiplier)}${formatSignedPrice(baseAmount)}) × ` +
    `${formatNumber(vatMultiplier)}${formatSignedPrice(additionalCosts)}`;
  const simplifiedExpression =
    `spot × ${formatNumber(simplifiedSpotMultiplier)}${formatSignedPrice(simplifiedAmount)}`;

  return {
    expression: `${side} = ${calculation} = ${simplifiedExpression}`,
    calculation,
    simplifiedExpression,
    simplifiedSpotMultiplier,
    simplifiedAmount,
  };
};

export const generateBuyFormula = (settings: ElectricitySettings): BasePriceFormula =>
  generateBasePriceFormula('buy', getPriceTerms(settings, 'buy'));

export const generateSellFormula = (settings: ElectricitySettings): BasePriceFormula =>
  generateBasePriceFormula('sell', getPriceTerms(settings, 'sell'));

const generatePriceFormulas = (
  direction: PriceSide,
  blocks: (PriceTimeBlock & { monthLabel?: string })[],
  terms: PriceTerms,
): PriceFormulaBlock[] => {
  const { multiplier, vatMultiplier, additionalCosts } = terms;
  return blocks.map((block) => ({
    ...block,
    ranges: getSpotRanges(block.activeWindows).map(({ condition, sample }) => {
      const matchingWindows = block.activeWindows.filter((window) =>
        spotMatchesWindow(sample, window),
      );
      const adjustments = getWindowTerms(terms, matchingWindows);
      const { spotFactorAdjustments, amountAdjustments, totalSpotMultiplier, totalAmount } = adjustments;
      const individualFactors =
        formatNumber(multiplier) +
        spotFactorAdjustments.map((factor) => formatSignedTerm(factor, formatNumber)).join('');
      const spotTerm = spotFactorAdjustments.length > 0
        ? `spot × (${individualFactors})`
        : `spot × ${individualFactors}`;
      const amountTerms = (amountAdjustments.length > 0 ? amountAdjustments : [0])
        .map(formatSignedPrice)
        .join('');
      const calculation =
        `(${spotTerm}${amountTerms}) × ${formatNumber(vatMultiplier)}` +
        formatSignedPrice(additionalCosts);
      const simplifiedExpression =
        `(spot × ${formatNumber(totalSpotMultiplier)}${formatSignedPrice(totalAmount)}) × ` +
        `${formatNumber(vatMultiplier)}${formatSignedPrice(additionalCosts)}`;

      return {
        condition,
        ...adjustments,
        expression: `${direction} = ${calculation} = ${simplifiedExpression}`,
        calculation,
        simplifiedExpression,
      };
    }),
  }));
};

const getFormulaTimeBlocks = (windows: PriceAdjustmentWindow[]) => {
  const blocks = getPriceTimeBlocks(windows);
  return hasSeasonalWindows(windows) ? groupFormulaMonths(blocks) : blocks;
};

export const generateBuyFormulas = (settings: ElectricitySettings): PriceFormulaBlock[] =>
  generatePriceFormulas('buy', getFormulaTimeBlocks(settings.importTimeWindows), getPriceTerms(settings, 'buy'));

export const generateSellFormulas = (settings: ElectricitySettings): PriceFormulaBlock[] =>
  generatePriceFormulas('sell', getFormulaTimeBlocks(settings.exportTimeWindows), getPriceTerms(settings, 'sell'));

export const buildPricePreview = (
  settings: ElectricitySettings,
  side: PriceSide,
): PricePreview => {
  const timeBlocks = getPriceTimeBlocks(side === 'buy' ? settings.importTimeWindows : settings.exportTimeWindows);
  const terms = getPriceTerms(settings, side);

  return {
    timeBlocks,
    rows: PREVIEW_SPOT_PRICES.map((spot) => ({
      spot,
      basePrice: calculatePriceWithWindows(spot, terms, []),
      pricesByTimeBlock: timeBlocks.map(({ activeWindows }) =>
        calculatePriceWithWindows(spot, terms, activeWindows.filter(window => spotMatchesWindow(spot, window))),
      ),
    })),
  };
};

export const formatPriceForDisplay = (value: number, precision = 2): string =>
  String(Number(value.toFixed(precision)));

export const vatMultiplierToPercent = (vatMultiplier: number): number =>
  (vatMultiplier - 1) * 100;

export const vatPercentToMultiplier = (vatPercent: number): number => {
  // Add 1 in decimal before converting to a float, so 14% serializes as 1.14.
  const [mantissa, exponent] = vatPercent.toExponential().split('e');
  const [whole, fraction = ''] = mantissa.split('.');
  const decimalPlaces = fraction.length + 2 - Number(exponent);
  const scale = Math.max(0, decimalPlaces);
  const percentUnits = BigInt(whole + fraction) * 10n ** BigInt(scale - decimalPlaces);
  return Number(`${10n ** BigInt(scale) + percentUnits}e-${scale}`);
};
