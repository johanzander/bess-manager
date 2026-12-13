import { describe, expect, it } from 'vitest'
import type { ElectricitySettingsForm, PriceAdjustmentWindow } from '../../types'
import {
  PREVIEW_SPOT_PRICES,
  buildPricePreview,
  calculateBuyPrice,
  calculateSellPrice,
  formatPriceForDisplay,
  generateBuyFormula,
  generateSellFormulas,
  getPriceTimeBlocks,
  vatMultiplierToPercent,
  vatPercentToMultiplier,
} from '../priceCalculation'

const makeSettings = (
  overrides: Partial<ElectricitySettingsForm> = {},
): ElectricitySettingsForm => ({
  area: 'SE4',
  markupRate: 0,
  vatMultiplier: 1,
  additionalCosts: 0,
  taxReduction: 0,
  spotMultiplier: 1,
  exportSpotMultiplier: 1,
  exportVatMultiplier: 1,
  exportAdditionalCosts: 0,
  exportTimeWindows: [],
  importTimeWindows: [],
  ...overrides,
})

const window = (overrides: Partial<PriceAdjustmentWindow> = {}): PriceAdjustmentWindow => ({
  start: '00:00',
  end: '00:00',
  spotFactor: 0,
  amount: 0,
  op: 'any',
  threshold: 0,
  ...overrides,
})

describe('export pricing previews', () => {
  it('calculates the buy price with the backend formula and keeps full precision', () => {
    const settings = makeSettings({
      markupRate: 0.08,
      vatMultiplier: 1.25,
      additionalCosts: 0.773,
      spotMultiplier: 1.2,
    })

    expect(calculateBuyPrice(0.25, settings)).toBeCloseTo(1.248, 12)
    expect(formatPriceForDisplay(calculateBuyPrice(0.25, settings))).toBe('1.25')
  })

  it('calculates the sell price with the backend VAT and post-VAT fee formula', () => {
    const settings = makeSettings({
      taxReduction: -0.01,
      exportVatMultiplier: 1.21,
      exportAdditionalCosts: -0.02,
      exportTimeWindows: [
        window({ start: '06:00', end: '22:00', spotFactor: 0.5, op: 'gt', threshold: 0 }),
      ],
    })

    expect(calculateSellPrice(0.25, settings, '06:00', 4)).toBeCloseTo(0.42165, 12)
  })

  it('uses the raw spot price for every condition operator at and around its threshold', () => {
    const operators = ['any', 'gt', 'ge', 'eq', 'lt', 'le'] as const
    const expectedFactors = {
      any: [0.5, 0.5, 0.5],
      gt: [0, 0, 0.5],
      ge: [0, 0.5, 0.5],
      eq: [0, 0.5, 0],
      lt: [0.5, 0, 0],
      le: [0.5, 0.5, 0],
    }
    const spots = [0.09, 0.1, 0.11]

    operators.forEach((op) => {
      const settings = makeSettings({
        exportSpotMultiplier: 2,
        exportTimeWindows: [window({ spotFactor: 0.5, op, threshold: 0.1 })],
      })
      const prices = spots.map((spot) =>
        calculateSellPrice(spot, settings, '12:00', 4),
      )

      expect(prices).toEqual(expectedFactors[op].map((factor, index) =>
        spots[index] * (2 + factor),
      ))
    })
  })

  it('adds every overlapping window adjustment', () => {
    const settings = makeSettings({
      taxReduction: -0.01,
      exportTimeWindows: [
        window({ start: '06:00', end: '12:00', spotFactor: 0.5, amount: 0.01 }),
        window({ start: '10:00', end: '22:00', spotFactor: 0.25, amount: -0.02 }),
      ],
    })

    expect(calculateSellPrice(0.25, settings, '11:00', 4)).toBeCloseTo(0.4175, 12)
  })

  it('applies seasonal sell adjustments only in the supplied local month', () => {
    const settings = makeSettings({
      exportTimeWindows: [window({ amount: 0.4, months: [10] }), window({ amount: 0.05 })],
    })

    expect(calculateSellPrice(0.25, settings, '12:00', 4)).toBeCloseTo(0.30, 12)
    expect(calculateSellPrice(0.25, settings, '12:00', 10)).toBeCloseTo(0.70, 12)
  })

  it('matches the start boundary inclusively and the end boundary exclusively', () => {
    const settings = makeSettings({
      exportTimeWindows: [window({ start: '06:10', end: '07:00', spotFactor: 0.5 })],
    })

    expect(calculateSellPrice(0.25, settings, '06:10', 4)).toBeCloseTo(0.375, 12)
    expect(calculateSellPrice(0.25, settings, '06:59', 4)).toBeCloseTo(0.375, 12)
    expect(calculateSellPrice(0.25, settings, '07:00', 4)).toBe(0.25)
  })

  it('splits the day at minute-based boundaries and marks matching windows', () => {
    const windows = [
      window({ start: '06:00', end: '22:00', amount: 0.01 }),
      window({ start: '06:10', end: '07:00', amount: 0.02 }),
    ]

    expect(getPriceTimeBlocks(windows).map(({ start, end, activeWindows }) => [
      start,
      end,
      activeWindows.length,
    ])).toEqual([
      ['00:00', '06:00', 0],
      ['06:00', '06:10', 1],
      ['06:10', '07:00', 2],
      ['07:00', '22:00', 1],
      ['22:00', '24:00', 0],
    ])
  })

  it('supports overnight and all-day windows', () => {
    const overnight = getPriceTimeBlocks([
      window({ start: '22:00', end: '06:00', amount: -0.1 }),
    ])
    const allDay = getPriceTimeBlocks([
      window({ start: '08:00', end: '08:00', amount: -0.1 }),
    ])

    expect(overnight.map(({ start, end, activeWindows }) => [
      start,
      end,
      activeWindows.length,
    ])).toEqual([
      ['00:00', '06:00', 1],
      ['06:00', '22:00', 0],
      ['22:00', '24:00', 1],
    ])
    expect(allDay).toHaveLength(1)
    expect(allDay[0].activeWindows).toHaveLength(1)
  })

  it('applies negative amounts as deductions', () => {
    const settings = makeSettings({
      taxReduction: 0.1,
      exportTimeWindows: [window({ amount: -0.3 })],
    })

    expect(calculateSellPrice(0.1, settings, '12:00', 4)).toBeCloseTo(-0.1, 12)
  })

  it('splits sell formulas by raw spot-price ranges with exact threshold semantics', () => {
    const settings = makeSettings({
      exportTimeWindows: [
        window({ spotFactor: 0.5, op: 'gt', threshold: 0.1 }),
        window({ spotFactor: 0.25, op: 'ge', threshold: 0.1 }),
        window({ amount: -0.02, op: 'lt', threshold: 0.1 }),
      ],
    })
    const formulas = generateSellFormulas(settings)

    expect(formulas).toHaveLength(1)
    expect(formulas[0].ranges.map(({ condition }) => condition)).toEqual([
      'spot < 0.1',
      'spot = 0.1',
      'spot > 0.1',
    ])
    expect(formulas[0].ranges.map(({ spotFactorAdjustments, amountAdjustments }) => [
      spotFactorAdjustments,
      amountAdjustments,
    ])).toEqual([
      [[], [-0.02]],
      [[0.25], []],
      [[0.5, 0.25], []],
    ])
  })

  it('partitions multiple distinct thresholds without merging their equality cases', () => {
    const settings = makeSettings({
      exportTimeWindows: [
        window({ spotFactor: 0.5, op: 'gt', threshold: 0.1 }),
        window({ amount: -0.02, op: 'ge', threshold: 0.2 }),
      ],
    })
    const ranges = generateSellFormulas(settings)[0].ranges

    expect(ranges.map(({ condition }) => condition)).toEqual([
      'spot < 0.1',
      'spot = 0.1',
      '0.1 < spot < 0.2',
      'spot = 0.2',
      'spot > 0.2',
    ])
    expect(ranges.map(({ spotFactorAdjustments, amountAdjustments }) => [
      spotFactorAdjustments,
      amountAdjustments,
    ])).toEqual([
      [[], []],
      [[], []],
      [[0.5], []],
      [[0.5], [-0.02]],
      [[0.5], [-0.02]],
    ])
  })

  it('shows individual formula adjustments and their simplified totals', () => {
    const settings = makeSettings({
      taxReduction: -0.01,
      exportVatMultiplier: 1.21,
      exportAdditionalCosts: -0.02,
      exportTimeWindows: [
        window({ start: '06:00', end: '22:00', spotFactor: 0.5, amount: 0.01 }),
        window({ start: '10:00', end: '20:00', spotFactor: 0.25, amount: -0.02 }),
      ],
    })
    const buyFormula = generateBuyFormula(makeSettings({
      markupRate: 0.08,
      vatMultiplier: 1.25,
      additionalCosts: 0.773,
      spotMultiplier: 1.2,
    }))
    const sellFormula = generateSellFormulas(settings)
      .find(({ start, end }) => start === '10:00' && end === '20:00')!
      .ranges[0]

    expect(buyFormula.simplifiedSpotMultiplier).toBe(1.5)
    expect(buyFormula.simplifiedAmount).toBeCloseTo(0.873, 12)
    expect(sellFormula.spotFactorAdjustments).toEqual([0.5, 0.25])
    expect(sellFormula.amountAdjustments).toEqual([-0.01, 0.01, -0.02])
    expect(sellFormula.totalSpotMultiplier).toBe(1.75)
    expect(sellFormula.totalAmount).toBeCloseTo(-0.02, 12)
    expect(sellFormula.expression).toContain('0.5')
    expect(sellFormula.expression).toContain('0.25')
  })

  it('keeps four-decimal pricing inputs visible in buy and sell formulas', () => {
    const settings = makeSettings({
      markupRate: 0.0181,
      vatMultiplier: 1.21,
      additionalCosts: 0.1065,
      taxReduction: -0.01,
      exportAdditionalCosts: 0.0002,
      exportTimeWindows: [window({ amount: 0.0025 })],
    })

    const buyFormula = generateBuyFormula(settings).expression
    const sellFormula = generateSellFormulas(settings)[0].ranges[0].expression
    expect(buyFormula).toContain('0.0181')
    expect(buyFormula).toContain('0.1065')
    expect(sellFormula).toContain('- 0.0100')
    expect(sellFormula).toContain('0.0025')
    expect(sellFormula).toContain('0.0002')
  })

  it('writes negative pricing inputs as deductions in displayed formulas', () => {
    const settings = makeSettings({
      markupRate: -0.01,
      additionalCosts: -0.0002,
      taxReduction: -0.01,
      exportAdditionalCosts: -0.0002,
      exportTimeWindows: [window({ spotFactor: -0.3, amount: -0.0025 })],
    })

    expect(generateBuyFormula(settings).expression).toContain(
      '(spot × 1 - 0.0100) × 1 - 0.0002',
    )
    expect(generateSellFormulas(settings)[0].ranges[0].expression).toContain(
      '(spot × (1 - 0.3) - 0.0100 - 0.0025) × 1 - 0.0002',
    )
    expect(generateSellFormulas(settings)[0].ranges[0].expression).toContain(
      '(spot × 0.7 - 0.0125) × 1 - 0.0002',
    )
  })

  it('generates a valid base sell formula when no amounts are configured', () => {
    const formula = generateSellFormulas(makeSettings())[0].ranges[0]

    expect(formula.condition).toBe('all spot prices')
    expect(formula.expression).toContain('spot × 1 + 0.0000')
  })

  it('previews the fixed spot prices without rounding calculated amounts', () => {
    const settings = makeSettings({
      importTimeWindows: [window({ amount: 0.1 })],
      exportTimeWindows: [window({ start: '06:00', end: '22:00', spotFactor: 0.5 })],
    })
    const buy = buildPricePreview(settings, 'buy')
    const sell = buildPricePreview(settings, 'sell')

    expect(buy.rows.map(({ spot }) => spot)).toEqual(PREVIEW_SPOT_PRICES)
    expect(buy.rows[4]).toEqual({ spot: 0.25, basePrice: 0.25, pricesByTimeBlock: [0.35] })
    expect(sell.rows[4]).toEqual({ spot: 0.25, basePrice: 0.25, pricesByTimeBlock: [0.25, 0.375, 0.25] })
  })

  it('rounds display strings without changing calculated prices', () => {
    const settings = makeSettings({ taxReduction: -0.0004 })
    const sellPrice = calculateSellPrice(0, settings, '12:00', 4)

    expect(sellPrice).toBe(-0.0004)
    expect(formatPriceForDisplay(sellPrice)).toBe('0.00')
  })

  it('shows VAT percentages while retaining raw multipliers in form state', () => {
    const settings = makeSettings({ vatMultiplier: 1.257, exportVatMultiplier: 1.1937 })

    expect(vatMultiplierToPercent(settings.vatMultiplier)).toBeCloseTo(25.7, 12)
    expect(settings.vatMultiplier).toBe(1.257)
    expect(settings.exportVatMultiplier).toBe(1.1937)
  })

  it.each([
    [14, 1.14],
    [25.7, 1.257],
    [16.6666667, 1.166666667],
    [200, 3],
  ])('converts VAT percentage %s to the exact multiplier %s', (percent, multiplier) => {
    expect(vatPercentToMultiplier(percent)).toBe(multiplier)
  })
})
