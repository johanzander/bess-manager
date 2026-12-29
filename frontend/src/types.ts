/**
 * Battery state naming convention:
 * - SOE (State of Energy): Absolute energy in kWh (0-30 kWh typical)
 * - SOC (State of Charge): Relative charge in % (0-100%)
 * - USE batterySocEnd for battery level displays (clear and unambiguous)
 */

/**
 * Unified formatting interface for all user-facing values
 */
export interface FormattedValue {
  value: number;        // Raw numeric value for calculations/sorting
  display: string;      // Formatted number without unit ("84.87", "700")
  unit: string;         // Unit label (currency code, "kWh", "Wh", "%")
  text: string;         // Complete formatted text ("84.87 EUR", "700 Wh")
}
export interface HourlyData {
  // Core display fields (use these for UI)
  period: number;  // Period index (0-23 for hourly, 0-95 for quarterly)

  // Economic fields (use these for cost calculations)
  batteryCycleCost?: number;   // battery wear cost
  gridCost?: number;           // net grid cost
  hourlyCost?: number;         // total cost
  hourlySavings?: number;      // savings

  // Battery state (established in SOC/SOE naming fix)
  batterySoeStart?: number;    // kWh
  batterySoeEnd?: number;      // kWh

  // Detailed energy flows (all FormattedValue — backend serializes via safe_format)
  solarToHome?: FormattedValue;
  solarToBattery?: FormattedValue;
  solarToGrid?: FormattedValue;
  clippedSolar?: FormattedValue; // solar never delivered as AC export/consumption: inverter AC output cap, or curtailed by PV export-limit curtailment (#502)
  gridToHome?: FormattedValue;
  gridToBattery?: FormattedValue;
  batteryToHome?: FormattedValue;
  batteryToGrid?: FormattedValue;

  // Control and decision fields
  strategicIntent?: string;    // strategy name
  observedIntent?: string;     // what actually happened (set for past periods only)
  curtailed?: boolean;         // planned PV curtailment, distinct from a profitable SOLAR_EXPORT
  isFreeImport?: boolean;      // inside an Octoplus free-import window (Power Up / Happy Hour) — buyPrice is already the overlaid free price
  shadowPrice?: FormattedValue | null; // plan's marginal value of stored energy per kWh delivered; null for elapsed periods and at the reserve floor

  // All user-facing data via FormattedValue - canonical naming
  buyPrice?: FormattedValue;
  sellPrice?: FormattedValue;
  importCost?: FormattedValue;
  exportRevenue?: FormattedValue;
  solarProduction?: FormattedValue;
  homeConsumption?: FormattedValue;
  // Home-load forecast split (#749). residual = unmanaged forecast (post Managed
  // Loads, pre Planned Consumption Changes); planned = net the #428 overlay
  // applied this period; total = what the optimizer planned against
  // (residual + planned). Fall back to residual = total = homeConsumption,
  // planned = 0 for a period with no split.
  predictedResidualLoad?: FormattedValue;
  plannedManagedLoad?: FormattedValue;
  predictedTotalLoad?: FormattedValue;
  gridImported?: FormattedValue;
  gridExported?: FormattedValue;
  batteryCharged?: FormattedValue;
  batteryDischarged?: FormattedValue;
  batterySocStart?: FormattedValue;
  batterySocEnd?: FormattedValue;
  batteryAction?: FormattedValue;
  
  // Additional economic fields
  solarOnlyCost?: number;
  gridOnlyCost?: number;
  batterySavings?: number;
  solarSavings?: number;       // Solar-Only vs Grid-Only savings
  
  // Metadata
  dataSource?: string;  // 'actual' | 'predicted' | others
  timestamp?: string;         // ISO format
}

export interface ScheduleSummary {
  // Baseline costs (what scenarios would cost)
  gridOnlyCost: number;       // cost if only using grid
  solarOnlyCost: number;      // cost if solar + grid (no battery)
  optimizedCost: number;      // cost with battery optimization

  // Component costs (breakdown of optimized scenario)
  totalGridCost: number;      // net grid costs
  totalBatteryCycleCost: number; // battery wear costs

  // Savings calculations (vs baselines)
  totalSavings: number;       // total savings vs grid-only
  solarSavings: number;       // savings from solar vs grid-only
  batterySavings: number;     // additional savings from battery
  
  // Energy totals (for context)
  totalSolarProduction: number;   // kWh
  totalHomeConsumption: number;   // kWh
  totalBatteryCharged: number;    // kWh
  totalBatteryDischarged: number; // kWh
  totalGridImported: number;      // kWh
  totalGridExported: number;      // kWh
  
  // Efficiency metrics
  cycleCount: number;         // number of battery cycles
}

export interface BatterySettings {
  // Capacity settings (kWh)
  totalCapacity: number;        // kWh total capacity
  reservedCapacity: number;     // kWh reserved (unusable)
  
  // State of charge limits (%)
  minSoc: number;               // % minimum charge
  maxSoc: number;               // % maximum charge
  
  // Power limits (kW) 
  maxChargePowerKw: number;     // kW max charge power
  maxDischargePowerKw: number;  // kW max discharge power
  
  // Economic settings
  cycleCostPerKwh: number;      // wear cost per kWh
  chargingPowerRate: number;    // % of max power to use
  dischargingPowerRate: number; // % of max power to use for discharge
  
  // Efficiency settings (%)
  efficiencyCharge: number;     // % charging efficiency
  efficiencyDischarge: number;  // % discharge efficiency

  // Inverter AC output cap (solar clipping avoidance); 0 disables
  inverterMaxAcPowerKw: number;     // kW total AC output cap
  inverterAcPowerMargin: number; // 0-1 model-side haircut on the cap

  // Inverter rated power (kW): Growatt GEN3's VPP percent base (#976).
  // 0 = not set; required on GEN3, unused elsewhere.
  inverterRatedPowerKw: number;

  // PV export-limit curtailment (issue #269) — opt-in, requires a grid
  // CT/smart meter and a platform with export-limit register support.
  exportCurtailmentEnabled: boolean;
  exportCurtailmentPriceFloor: number; // SEK/kWh — curtail below this sell price

  // Consumption estimate
  estimatedConsumption: number; // kWh daily estimate
  consumptionStrategy: string;  // "sensor", "fixed", "load_power_7d_avg", or "ha_statistics"
  
  // Price settings
  useActualPrice?: boolean;     // use actual vs estimated prices
}

export type PriceAdjustmentWindowOperator = 'any' | 'gt' | 'ge' | 'eq' | 'lt' | 'le';

export interface PriceAdjustmentWindow {
  start: string;
  end: string;
  spotFactor: number;
  amount: number;
  op: PriceAdjustmentWindowOperator;
  threshold: number;
  /** Local calendar months, 1–12; omitted or empty means all year. */
  months?: number[];
}

export interface APIPriceSettings {
  area: string;
  markupRate: number;
  vatMultiplier: number;
  additionalCosts: number;
  taxReduction: number;
  spotMultiplier: number;
  exportSpotMultiplier: number;
  exportVatMultiplier: number;
  exportAdditionalCosts: number;
  exportTimeWindows: PriceAdjustmentWindow[];
  importTimeWindows: PriceAdjustmentWindow[];
}

export type ElectricitySettings = APIPriceSettings;

export type ElectricitySettingsForm = APIPriceSettings;

export interface ScheduleData {
  hourlyData: HourlyData[];
  summary: ScheduleSummary;
}

export type HealthStatus = "OK" | "WARNING" | "ERROR" | "UNKNOWN" | "NOT_CONFIGURED";

export interface HealthCheckResult {
  name: string;
  key: string | null;
  entity_id?: string | null;
  status: HealthStatus;
  rawValue: any; // Original sensor value for logic/comparisons
  displayValue: string; // Human-readable with units (required, no fallbacks)
  error: string | null;
  message?: string | null;
}

export interface ComponentHealthStatus {
  name: string;
  description: string;
  required: boolean;
  status: HealthStatus;
  checks: HealthCheckResult[];
  last_run: string;
}

export interface SystemHealthData {
  timestamp: string;
  system_mode: string;
  checks: ComponentHealthStatus[];
}

export interface PredictionSnapshot {
  snapshotTimestamp: string;
  optimizationPeriod: number;
  predictedDailySavings: FormattedValue;
  totalExpectedSavings: FormattedValue;
  periodCount: number;
  actualCount: number;
  growattScheduleCount: number;
}

export interface PeriodDeviation {
  period: number;
  predictedBatteryAction: FormattedValue;
  actualBatteryAction: FormattedValue;
  batteryActionDeviation: FormattedValue;
  predictedConsumption: FormattedValue;
  actualConsumption: FormattedValue;
  consumptionDeviation: FormattedValue;
  predictedSolar: FormattedValue;
  actualSolar: FormattedValue;
  solarDeviation: FormattedValue;
  predictedGridImport: FormattedValue;
  actualGridImport: FormattedValue;
  gridImportDeviation: FormattedValue;
  predictedGridExport: FormattedValue;
  actualGridExport: FormattedValue;
  gridExportDeviation: FormattedValue;
  predictedSavings: FormattedValue;
  actualSavings: FormattedValue;
  savingsDeviation: FormattedValue;
  deviationType: string;
}

export interface SnapshotComparison {
  snapshotTimestamp: string;
  snapshotPeriod: number;
  comparisonTime: string;
  periodDeviations: PeriodDeviation[];
  totalPredictedSavings: FormattedValue;
  totalActualSavings: FormattedValue;
  savingsDeviation: FormattedValue;
  primaryDeviationCause: string;
  // Full-day savings breakdown at snapshot time (actuals + predicted = total)
  snapshotTotalSavings: FormattedValue;
  snapshotActualSavings: FormattedValue;
  snapshotPredictedSavings: FormattedValue;
  // Full-day savings breakdown now (actuals + predicted = total)
  currentTotalSavings: FormattedValue;
  currentActualSavings: FormattedValue;
  currentPredictedSavings: FormattedValue;
  predictedGrowattSchedule: any[];
  currentGrowattSchedule: any[];
}

export interface SnapshotDataPoint {
  solar: FormattedValue;
  consumption: FormattedValue;
  batteryAction: FormattedValue;
  batterySoe: FormattedValue;
  gridImport: FormattedValue;
  gridExport: FormattedValue;
  cost: FormattedValue;
  gridOnlyCost: FormattedValue;
  savings: FormattedValue;
  dataSource: string;
}

export interface PeriodComparison {
  period: number;
  snapshotA: SnapshotDataPoint;
  snapshotB: SnapshotDataPoint;
  delta: Omit<SnapshotDataPoint, 'dataSource'>;
}

export interface SnapshotToSnapshotComparison {
  snapshotAPeriod: number;
  snapshotATimestamp: string;
  snapshotBPeriod: number;
  snapshotBTimestamp: string;
  periodComparisons: PeriodComparison[];
  growattScheduleA: any[];
  growattScheduleB: any[];
}

export interface StrategyForecast {
  name: string;
  isActive: boolean;
  available: boolean;
  error: string | null;
  totalKwh: FormattedValue | null;
  hourlyProfile: FormattedValue[];
  mae: FormattedValue | null;
}

export interface ConsumptionForecastComparison {
  activeStrategy: string;
  strategies: StrategyForecast[];
  actualHourlyProfile: (FormattedValue | null)[];
  actualHoursAvailable: number;
}

export interface RuntimeFailure {
  id: string;
  timestamp: string;
  operation: string;
  category: string;
  error_message: string;
  occurrence_count: number;
}

/**
 * Which inverter control primitive the platform exposes for battery
 * scheduling. Determines whether a discrete "battery mode" register is
 * meaningful for display purposes (tou_register only) -- vpp_power and
 * period_list installs have no such register.
 * See docs/superpowers/specs/2026-07-29-control-model-display-design.md.
 */
export type ControlModel = 'tou_register' | 'vpp_power' | 'period_list';




/** Insights → Performance: one week or month against perfect hindsight. */
export interface HindsightEnergy {
  homeConsumption: number;
  solarProduction: number;
  gridImported: number;
  gridExported: number;
  solarToHome: number;
  batteryToHome: number;
  gridToHome: number;
  solarToGrid: number;
  batteryToGrid: number;
  solarToBattery: number;
  gridToBattery: number;
  batteryCharged: number;
  batteryDischarged: number;
}

export interface ScenarioCost {
  netGridCost: number;
  wearCost: number;
  totalEconomicCost: number;
}

export interface PerformanceScenario extends ScenarioCost {
  gridImportKwh: number;
  gridExportKwh: number;
  importCost: number;
  exportRevenue: number;
  chargedKwh: number;
  dischargedKwh: number;
  throughputKwh: number;
  solarExportKwh: number;
  solarSelfConsumptionPercent: number | null;
  initialSoc: number;
  finalSoc: number;
  terminalShortfallCost: number;
}

export interface PerformanceCoverage {
  expectedPeriods: number;
  analyzedPeriods: number;
  coveragePercent: number;
  actualPeriods: number;
  predictedPeriods: number;
  missingPeriods: number;
  invalidRecords: number;
  restartPlaceholders: number;
  socDropouts: number;
  belowReservePeriods: number;
  excludedIntervals: { date: string; period: number; timestamp: string; reason: string }[];
  gapBoundaries: { after: string; resumes: string; measuredEnergyChangeKwh: number | null }[];
}

export interface PerformanceBatteryModel {
  capacityKwh: number;
  minSoc: number;
  maxSoc: number;
  maxChargePowerKw: number;
  maxDischargePowerKw: number;
  efficiencyCharge: number;
  efficiencyDischarge: number;
  cycleCostPerKwh: number;
  historySource: string | null;
  efficiencyCalibration: {
    applied: boolean;
    configuredCharge: number;
    configuredDischarge: number;
    charge: number | null;
    discharge: number | null;
    capped: boolean;
    reason: string | null;
  } | null;
  capacityCalibration: {
    applied: boolean;
    configuredCapacityKwh: number;
    capacityKwh: number | null;
    reason: string | null;
  } | null;
}

export interface PhysicsCheck {
  maxEnergyBalanceErrorKwh: number;
  energyBalanceMismatches: number;
  operationalSocViolations: number;
  minimumEnergyKwh: number;
  maximumEnergyKwh: number;
}

export interface PerformanceComparison {
  actual: PerformanceScenario;
  optimal: PerformanceScenario;
  solarOnly: ScenarioCost;
  gridOnly: ScenarioCost;
  missedSavings: number;
  capturedPercent: number | null;
  comparisonStart: string;
  comparisonEnd: string;
  initialEnergyKwh: number;
  terminalEnergyKwh: number;
  terminalTimestamp: string;
  terminalEvidence: string;
  modelTerminalEnergyKwh: number;
  terminalDifferenceKwh: number;
  executionReplayed: boolean;
  solver: { solveSeconds: number };
  actualValidation: PhysicsCheck;
  modelValidation: PhysicsCheck;
}

export interface PerformanceResult {
  startDate: string;
  endDate: string;
  period: 'week' | 'month';
  inProgress: boolean;
  timezone: string;
  currency: string;
  status: 'estimated' | 'estimated_partial' | 'insufficient_data' | 'unsupported_model';
  issues: string[];
  warnings: string[];
  availablePeriods: string[];
  coverage: PerformanceCoverage;
  batteryModel: PerformanceBatteryModel | null;
  comparison: PerformanceComparison | null;
  daily: {
    date: string;
    observedPeriods: number;
    actualGridCost: number;
    optimalGridCost: number;
    gridOnlyCost: number;
    solarOnlyCost: number;
    actualWearCost: number;
    optimalWearCost: number;
  }[];
  periods: {
    timestamp: string;
    date: string;
    buyPrice: number;
    sellPrice: number;
    actualSoc: number | null;
    optimalSoc: number;
    actualSocEnd: number | null;
    optimalSocEnd: number;
    actualEnergy: HindsightEnergy;
    optimalEnergy: HindsightEnergy;
  }[];
  socTimeline: {
    timestamp: string;
    buyPrice: number | null;
    sellPrice: number | null;
    actualSoc: number | null;
    optimalSoc: number | null;
    energyUnknown: boolean;
  }[];
}
