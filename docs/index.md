---
hide:
  - navigation
---

# BESS Manager — Smart Battery Optimization for Home Assistant

**Install it, forget it, and slash your energy bills.** BESS Manager continuously optimizes your battery against live electricity prices, solar forecasts, and your household patterns.

[Get started](INSTALLATION.md){ .md-button .md-button--primary }
[User guide](USER_GUIDE.md){ .md-button }

![Dashboard Overview](assets/dashboard.png)

<div class="grid cards" markdown>

-   :material-auto-fix:{ .lg .middle } **Setup in minutes, not hours**

    ---

    No YAML files, no manual entity IDs. The setup wizard auto-discovers your inverter, price source and solar forecast from Home Assistant.

-   :material-cash-multiple:{ .lg .middle } **See where your money goes**

    ---

    Compare grid only, solar only and solar + optimized battery side by side, so you see exactly what the battery adds.

-   :material-chart-bell-curve:{ .lg .middle } **Predictions you can trust**

    ---

    Predicted-vs-actual comparisons for solar, consumption and savings — so you know it's working, not guessing.

-   :material-robot-outline:{ .lg .middle } **Ask your battery why**

    ---

    The built-in AI Analyst explains every decision in plain language, backed by actual system data.

</div>

## Features

| | |
|---|---|
| **Optimization** | Dynamic programming finds the mathematically optimal schedule — not a simulation, not a heuristic |
| **Resolution** | 15-minute granularity (Nordpool) or 30-minute (Octopus) |
| **Solar aware** | Integrates solar forecast to maximize self-consumption |
| **Battery protection** | Models cycle degradation cost — won't chase marginal gains that wear out your battery |
| **Fuse protection** | Plans schedules to keep grid import (and optionally export) within your main fuse's limit, and on inverters with charge-rate control (Growatt MIN/TOU) also throttles charging against real-time phase current |
| **Time-of-day grid tariffs** | Hourly grid transport fees, with optional summer/winter profiles |
| **Peak shaving** | Cap grid import during a configured time window, for capacity/demand tariffs |
| **EV aware** | Automatically pauses battery discharge when your EV is charging |
| **Planned loads** | Declare upcoming EV charging or other known consumption changes |
| **Re-optimization** | Continuously updates as prices, solar and consumption data change |
| **AI Analyst** | Chat with your battery system — ask questions, get explanations |

## Supported hardware & markets

=== "Inverters"

    - **Growatt MIC/MIN/MOD/MID** — Growatt Server (cloud) or Modbus (local, TOU or VPP *(VPP experimental)*)
    - **Growatt SPH** — Growatt Server (cloud) or Modbus (local, VPP *(experimental)*)
    - **SolaX** — Solax modbus integration
    - **Solis** — [solis_modbus](https://github.com/Pho3niX90/solis_modbus) integration (local Modbus)
    - **Huawei LUNA2000** *(experimental)* — huawei_solar integration (local Modbus)

    Details per platform: [Inverter platforms](INVERTER_PLATFORMS.md)

=== "Electricity markets"

    - **Nordpool** — Nordic spot market (SE, NO, FI, DK, EE, LT, LV)
    - **Octopus Energy Agile** — UK market with separate import/export rates
    - **ENTSO-e / Belpex** — European day-ahead prices via the ENTSO-e Transparency Platform

=== "Optional integrations"

    - **Solcast** or other solar forecast for production predictions
    - **InfluxDB** for historical data persistence
    - **Tibber** for power monitoring

## Quick install

1. In Home Assistant, go to **Settings → Add-ons → Add-on Store**, open the menu (⋮) → **Repositories**, and add `https://github.com/johanzander/bess-manager`
2. Find **BESS Manager** in the store, click **Install**, then **Start**
3. Open the web UI and follow the setup wizard

Full instructions: [Installation guide](INSTALLATION.md)

!!! tip "Want support for your inverter?"
    We're actively looking for testers with GivEnergy, Huawei and other systems. [Open an issue](https://github.com/johanzander/bess-manager/issues) — [sponsoring](https://github.com/sponsors/johanzander) helps prioritize new hardware support.
