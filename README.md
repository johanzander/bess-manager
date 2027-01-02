<div align="center">

# BESS Manager

### Smart battery optimization for Home Assistant

**Install it, forget it, and slash your energy bills.**<br>
BESS Manager continuously optimizes your battery against live electricity prices, solar forecasts, and your household patterns.

[![Release](https://img.shields.io/github/v/release/johanzander/bess-manager?style=flat-square)](https://github.com/johanzander/bess-manager/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/johanzander/bess-manager/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/johanzander/bess-manager/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-website-teal?style=flat-square)](https://johanzander.github.io/bess-manager/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

[**📖 Documentation**](https://johanzander.github.io/bess-manager/) ·
[**🚀 Installation**](https://johanzander.github.io/bess-manager/INSTALLATION/) ·
[**🔌 Inverters**](https://johanzander.github.io/bess-manager/INVERTER_PLATFORMS/) ·
[**💬 Issues**](https://github.com/johanzander/bess-manager/issues)

![Dashboard Overview](./assets/dashboard.png)

</div>

## Why BESS Manager

<table>
<tr>
<td width="50%" valign="top">

### ⚡ Setup in minutes
No YAML, no manual entity IDs. The setup wizard auto-discovers your inverter, price source and solar forecast from Home Assistant.

<img src="./assets/wizard.png" alt="Setup Wizard">

</td>
<td width="50%" valign="top">

### 💰 See where your money goes
Compare **grid only**, **solar only** and **solar + optimized battery** side by side — see exactly what the battery adds.

<img src="./assets/scenario-analysis.png" alt="Scenario Comparison">

</td>
</tr>
<tr>
<td width="50%" valign="top">

### 📈 Predictions you can trust
Predicted-vs-actual for solar, consumption and savings — so you know it's working, not guessing.

<img src="./assets/insights.png" alt="Insights">

</td>
<td width="50%" valign="top">

### 🤖 Ask your battery why
The built-in AI Analyst explains every decision in plain language: *"why did the battery charge at 3am?"*

<img src="./assets/bess-analyst.png" alt="AI Analyst">

</td>
</tr>
</table>

## Features

| | |
|---|---|
| **Optimization** | Dynamic programming finds the mathematically optimal schedule — not a simulation, not a heuristic |
| **Resolution** | 15-minute granularity (Nordpool) or 30-minute (Octopus) |
| **Solar aware** | Integrates solar forecast to maximize self-consumption |
| **Battery protection** | Models cycle degradation cost — won't chase marginal gains that wear out your battery |
| **Fuse protection** | Plans schedules to keep grid import (and optionally export) within your main fuse's limit, and on inverters with charge-rate control (Growatt MIN/TOU) also throttles charging against real-time phase current |
| **Time-of-day grid tariffs** | Hourly grid transport fees (e.g. Danish DSOs), with optional summer/winter profiles, priced into every buy decision |
| **Peak shaving** | Cap grid import during a configured time window, independent of price — for capacity/demand tariffs |
| **EV aware** | Automatically pauses battery discharge when your EV is charging |
| **Planned loads** | Declare upcoming EV charging or other known consumption changes so forecasts — and the dashboard — account for them |
| **Best start** | Ask BESS over the API when to run a flexible load, such as the car or dishwasher, and get the start that costs least |
| **Re-optimization** | Continuously updates as prices, solar, and consumption data change |
| **AI Analyst** | Chat with your battery system — ask questions, get explanations |

## Supported hardware & markets

| Inverters | Electricity markets | Optional |
|---|---|---|
| **Growatt MIC/MIN/MOD/MID** — cloud or Modbus (TOU or VPP) | **Nordpool** — SE, NO, FI, DK, EE, LT, LV | **Solcast** / other solar forecast |
| **Growatt SPH** — cloud or Modbus (VPP *exp.*) | **Octopus Energy Agile** — UK import/export | **InfluxDB** — historical data |
| **SolaX** — Solax modbus | **ENTSO-e / Belpex** — European day-ahead | **Tibber** — power monitoring |
| **Solis** — [solis_modbus](https://github.com/Pho3niX90/solis_modbus) | | |
| **Huawei LUNA2000** *(experimental)* — huawei_solar | | |

Setup details per platform: **[Inverter platforms](https://johanzander.github.io/bess-manager/INVERTER_PLATFORMS/)**

> [!TIP]
> **Want support for your inverter?** We're actively looking for testers with GivEnergy, Huawei, and other systems. [Open an issue](https://github.com/johanzander/bess-manager/issues) — [sponsoring](#sponsorship) helps prioritize new hardware support.

## Installation

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fjohanzander%2Fbess-manager)

1. Add the repository — click the button above, or go to **Settings → Add-ons → Add-on Store → ⋮ → Repositories** and add `https://github.com/johanzander/bess-manager`
2. Find **BESS Manager** in the store, click **Install**, then **Start**
3. Open the web UI and follow the setup wizard

Full instructions: **[Installation guide](https://johanzander.github.io/bess-manager/INSTALLATION/)**

## Documentation

| | |
|---|---|
| 🚀 [Installation guide](https://johanzander.github.io/bess-manager/INSTALLATION/) | Prerequisites, setup wizard, price sources, consumption forecast |
| 📊 [User guide](https://johanzander.github.io/bess-manager/USER_GUIDE/) | Dashboard, charts and optimization strategies explained |
| 🔌 [Inverter platforms](https://johanzander.github.io/bess-manager/INVERTER_PLATFORMS/) | Per-inverter setup and capabilities |
| 🧮 [Algorithm explained](https://johanzander.github.io/bess-manager/ALGORITHM_EXPLAINED/) | How the optimizer decides |
| 🛠️ [Development guide](https://johanzander.github.io/bess-manager/DEVELOPMENT/) | Contributing |

## Community

- **Issues & feature requests:** [GitHub Issues](https://github.com/johanzander/bess-manager/issues)
- **Discussion:** [Home Assistant Community Forum](https://community.home-assistant.io/)

## Sponsorship

BESS Manager is free and open source. If it's saving you money on your energy bill, consider sponsoring — it directly funds the AI tools used to build new features.

[![Sponsor](https://img.shields.io/badge/❤️_Sponsor_on_GitHub-ea4aaa?style=for-the-badge)](https://github.com/sponsors/johanzander)

## License

MIT License — see [LICENSE](LICENSE) for details.
