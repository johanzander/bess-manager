import { test, expect } from '@playwright/test';

test.describe('Settings Page', () => {
  test('loads and displays all setting tabs', async ({ page }) => {
    await page.goto('/settings');

    // Wait for loading to finish
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    // Settings page has tabbed navigation (exact match to avoid sensor group buttons)
    await expect(page.getByRole('button', { name: 'Integrations', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Electricity Pricing', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Battery', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Home', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'System', exact: true })).toBeVisible();
  });

  test('sensors tab shows sensor groups', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    // Sensors tab is active by default — should show inverter platform selector
    await expect(page.getByText('Growatt').first()).toBeVisible();
  });

  test('battery tab shows capacity fields', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'Battery', exact: true }).click();

    // Should show capacity field
    await expect(page.getByText(/Total Capacity/i)).toBeVisible();
  });

  test('home tab shows consumption and grid settings', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'Home', exact: true }).click();

    // Home settings fields
    await expect(page.getByText(/Consumption/i).first()).toBeVisible();
  });

  test('consumption strategy "Home Assistant sensor" is blocked without its sensor', async ({ page }) => {
    // Issue #558: selecting this strategy without a 48h_avg_grid_import entity
    // makes every optimization run abort, so no schedule is ever built and the
    // dashboard sits on "Initializing" forever. The CI settings fixture has no
    // such sensor configured, so the option must be unselectable here.
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'Home', exact: true }).click();

    const sensorOption = page.getByRole('radio', { name: 'Home Assistant sensor' });
    await expect(sensorOption).toBeDisabled();
    await expect(sensorOption).not.toBeChecked();
    await expect(
      page.getByText(/requires the 48h Avg Grid Import sensor/i),
    ).toBeVisible();

    // "Fixed value" needs no sensor and stays selectable — the guard must not
    // leave the user with nothing to choose.
    await expect(page.getByRole('radio', { name: 'Fixed value' })).toBeEnabled();
  });

  test('pricing tab shows provider configuration', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'Electricity Pricing', exact: true }).click();

    // Should show pricing provider options
    await expect(page.getByText(/Nord Pool/i).first()).toBeVisible();
  });

  test('refresh is guarded only while there are unsaved edits (#857)', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    // A page-level beforeunload handler that calls preventDefault() is what
    // makes the browser ask before discarding edits.
    const guardsUnload = () =>
      page.evaluate(() => {
        const e = new Event('beforeunload', { cancelable: true });
        window.dispatchEvent(e);
        return e.defaultPrevented;
      });

    expect(await guardsUnload()).toBe(false);

    await page.getByRole('button', { name: 'Battery', exact: true }).click();
    const capacityInput = page.locator('label').filter({ hasText: /Total Capacity/i }).locator('input');
    const originalValue = await capacityInput.inputValue();
    await capacityInput.fill(String(Number(originalValue) + 1));
    expect(await guardsUnload()).toBe(true);

    await capacityInput.fill(originalValue);
    expect(await guardsUnload()).toBe(false);
  });

  test('keeps pricing controls aligned at an intermediate viewport width', async ({ page }) => {
    await page.setViewportSize({ width: 650, height: 900 });
    await page.route('**/api/settings', route => route.fulfill({
      json: {
        battery: {},
        home: { currency: 'EUR' },
        electricityPrice: { exportTimeWindows: [] },
        energyProvider: { provider: 'nordpool_official' },
      },
    }));
    await page.route('**/api/setup/status', route => route.fulfill({ json: { wizardNeeded: false } }));
    await page.route('**/api/system-health', route => route.fulfill({ json: { checks: [] } }));
    await page.goto('/settings?tab=pricing');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('heading', { name: 'Price Calculation' })).toBeVisible();
    await page.getByTestId('export-price-adjustment-windows-editor').getByRole('button', { name: 'Add time window' }).click();

    for (const width of [640, 650, 767, 768, 980]) {
      await page.setViewportSize({ width, height: 900 });
      for (const labels of [
        ['Supplier markup', 'Buy energy tax & per-kWh grid fees'],
        ['Export fee / compensation', 'Sell energy tax & per-kWh grid fees'],
        ['From (window 1)', 'Until (window 1)', '+ Spot factor (window 1)', '+ Amount (window 1)'],
      ]) {
        const positions = await Promise.all(
          labels.map(label => page.getByLabel(label).evaluate(input => input.getBoundingClientRect().top)),
        );
        expect(Math.max(...positions) - Math.min(...positions), `Controls at ${width}px: ${labels.join(', ')}`)
          .toBeLessThanOrEqual(1);
      }
    }
  });

  test('legacy pricing settings load with neutral export defaults and unchanged prices', async ({ page }) => {
    const response = await page.request.get('/api/settings');
    expect(response.status()).toBe(200);
    const settings = await response.json();
    const prices = settings.electricityPrice;

    // The local stack starts from a copy of the legacy CI settings file, which
    // has non-default buy values but none of the new export-pricing fields.
    expect(prices).toMatchObject({
      markupRate: 0.08,
      vatMultiplier: 1.25,
      additionalCosts: 1.03,
      taxReduction: 0,
      spotMultiplier: 1,
      exportSpotMultiplier: 1,
      exportVatMultiplier: 1,
      exportAdditionalCosts: 0,
      exportTimeWindows: [],
      importTimeWindows: [],
    });

    await page.setViewportSize({ width: 375, height: 844 });
    await page.goto('/settings?tab=pricing');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('heading', { name: 'Price Calculation' })).toBeVisible();
    const quarterBuyRow = page.getByRole('table', { name: /buy price preview/i })
      .getByRole('row', { name: /^0\.25 / });
    const quarterSellRow = page.getByRole('table', { name: /sell price preview/i })
      .getByRole('row', { name: /^0\.25 / });
    await expect(page.getByLabel('Import VAT', { exact: true })).toHaveValue('25');
    await expect(quarterBuyRow.getByRole('cell').nth(1)).toHaveText('1.4425');
    await expect(quarterSellRow.getByRole('cell').nth(1)).toHaveText('0.25');
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();

    // The preview table stays within the mobile viewport, and its controls
    // remain usable in both color modes.
    const themeToggle = page.locator('header button[title^="Switch to"]');
    const initialThemeAction = await themeToggle.getAttribute('title');
    if (initialThemeAction?.startsWith('Switch to dark mode')) {
      await themeToggle.click();
    }
    await expect(themeToggle).toHaveAttribute('title', /^Switch to light mode/);
    await expect(page.getByRole('heading', { name: 'Price Calculation' })).toBeVisible();
    await themeToggle.click();
    await expect(themeToggle).toHaveAttribute('title', /^Switch to dark mode/);
    await expect(page.getByTestId('export-price-adjustment-windows-editor').getByRole('button', { name: 'Add time window' })).toBeVisible();
    const { pageWidth, viewportWidth } = await page.evaluate(() => ({
      pageWidth: document.documentElement.scrollWidth,
      viewportWidth: document.documentElement.clientWidth,
    }));
    expect(pageWidth).toBeLessThanOrEqual(viewportWidth);

    const afterOpenResponse = await page.request.get('/api/settings');
    expect(afterOpenResponse.status()).toBe(200);
    const afterOpen = await afterOpenResponse.json();
    expect(afterOpen.electricityPrice).toMatchObject(prices);
  });

  test('buy and sell windows preview and persist independently', async ({ page }) => {
    const beforeResponse = await page.request.get('/api/settings');
    expect(beforeResponse.status()).toBe(200);
    const before = await beforeResponse.json();
    const beforePrices = before.electricityPrice;
    expect(beforePrices).toMatchObject({
      exportVatMultiplier: 1,
      exportAdditionalCosts: 0,
      exportTimeWindows: [],
    });

    await page.goto('/settings?tab=pricing');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    const sellEditor = page.getByTestId('export-price-adjustment-windows-editor');
    const addWindow = sellEditor.getByRole('button', { name: 'Add time window' });
    await addWindow.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('group', { name: 'Export window 1' })).toBeVisible();

    await page.getByLabel('From (window 1)').fill('06:00');
    await page.getByLabel('Until (window 1)').fill('22:00');
    await page.getByLabel('+ Spot factor (window 1)').fill('0.5');
    await page.getByLabel('+ Amount (window 1)').fill('0');
    await page.getByLabel('Only when spot is (window 1)').selectOption('gt');
    await page.getByLabel('Spot price threshold (window 1)').fill('0');

    const buyEditor = page.getByTestId('import-price-adjustment-windows-editor');
    await buyEditor.getByRole('button', { name: 'Add time window' }).click();
    await buyEditor.getByLabel('+ Amount (window 1)').fill('-0.03');
    await expect(page.getByTestId('buy-formulas')).toContainText('- 0.03');
    await expect(page.getByTestId('sell-formulas')).toContainText('06:00 – 22:00');
    const buyPreview = page.getByRole('table', { name: /buy price preview/i });
    const sellPreview = page.getByRole('table', { name: /sell price preview/i });
    const quarterBuyRow = buyPreview.getByRole('row', { name: /^0\.25 / });
    const quarterSellRow = sellPreview.getByRole('row', { name: /^0\.25 / });
    await expect(buyPreview.getByRole('columnheader')).toHaveText(['Spot', 'Base', '00:00 – 24:00']);
    await expect(sellPreview.getByRole('columnheader')).toHaveText([
      'Spot', 'Base', '00:00 – 06:00', '06:00 – 22:00', '22:00 – 24:00',
    ]);
    const buyBeforeVat = 0.25 * beforePrices.spotMultiplier + beforePrices.markupRate;
    const baseBuy = buyBeforeVat * beforePrices.vatMultiplier + beforePrices.additionalCosts;
    const adjustedBuy = (buyBeforeVat - 0.03) * beforePrices.vatMultiplier + beforePrices.additionalCosts;
    await expect(quarterBuyRow.getByRole('cell')).toHaveText([
      '0.25', String(Number(baseBuy.toFixed(4))), String(Number(adjustedBuy.toFixed(4))),
    ]);
    await expect(quarterSellRow.getByRole('cell')).toHaveText([
      '0.25', '0.25', '0.25', '0.375', '0.25',
    ]);

    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    const savedResponse = await page.request.get('/api/settings');
    expect(savedResponse.status()).toBe(200);
    const saved = await savedResponse.json();
    expect(saved.electricityPrice.importTimeWindows).toEqual([
      { start: '00:00', end: '00:00', spotFactor: 0, amount: -0.03, op: 'any', threshold: 0, months: [] },
    ]);
    expect(saved.electricityPrice.exportTimeWindows).toEqual([
      {
        start: '06:00',
        end: '22:00',
        spotFactor: 0.5,
        amount: 0,
        op: 'gt',
        threshold: 0,
        months: [],
      },
    ]);
    expect(saved.electricityPrice).toMatchObject({
      markupRate: beforePrices.markupRate,
      vatMultiplier: beforePrices.vatMultiplier,
      additionalCosts: beforePrices.additionalCosts,
      taxReduction: beforePrices.taxReduction,
      spotMultiplier: beforePrices.spotMultiplier,
      exportSpotMultiplier: beforePrices.exportSpotMultiplier,
      exportVatMultiplier: 1,
      exportAdditionalCosts: 0,
    });
    expect(saved.energyProvider.provider).toBe(before.energyProvider.provider);

    await page.reload();
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await expect(sellEditor.getByLabel('From (window 1)')).toHaveValue('06:00');
    await expect(buyEditor.getByLabel('+ Amount (window 1)')).toHaveValue('-0.03');

    await page.getByRole('button', { name: 'Remove export window 1' }).click();
    await expect(page.getByTestId('sell-formulas')).toHaveCount(0);
    await expect(page.getByTestId('sell-formula')).toBeVisible();
    await expect(quarterSellRow.getByRole('cell')).toHaveText(['0.25', '0.25', '0.25']);
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    const removedResponse = await page.request.get('/api/settings');
    expect(removedResponse.status()).toBe(200);
    const removed = await removedResponse.json();
    expect(removed.electricityPrice.exportTimeWindows).toEqual([]);
    expect(removed.electricityPrice.importTimeWindows).toEqual(saved.electricityPrice.importTimeWindows);
    await buyEditor.getByRole('button', { name: 'Remove import window 1' }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();
    const clearedResponse = await page.request.get('/api/settings');
    expect(clearedResponse.status()).toBe(200);
    const cleared = await clearedResponse.json();
    expect(cleared.electricityPrice).toMatchObject({
      markupRate: beforePrices.markupRate,
      vatMultiplier: beforePrices.vatMultiplier,
      additionalCosts: beforePrices.additionalCosts,
      taxReduction: beforePrices.taxReduction,
      exportVatMultiplier: 1,
      exportAdditionalCosts: 0,
      importTimeWindows: [],
      exportTimeWindows: [],
    });
    expect(cleared.energyProvider.provider).toBe(before.energyProvider.provider);
  });

  test('editing battery capacity enables save and persists', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'Battery', exact: true }).click();

    // Find the total capacity input
    const capacityInput = page.locator('label').filter({ hasText: /Total Capacity/i }).locator('input');
    await expect(capacityInput).toBeVisible();

    // Read current value
    const originalValue = await capacityInput.inputValue();

    // Change value
    await capacityInput.fill('17.5');

    // Save button (the blue button with text "Save" in the toolbar)
    const saveButton = page.getByRole('button', { name: 'Save', exact: true });
    await expect(saveButton).toBeEnabled();
    await saveButton.click();

    // Should show success feedback
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    // Reload and verify persistence
    await page.reload();
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await page.getByRole('button', { name: 'Battery', exact: true }).click();

    const reloadedInput = page.locator('label').filter({ hasText: /Total Capacity/i }).locator('input');
    await expect(reloadedInput).toHaveValue('17.5');

    // Restore original value
    await reloadedInput.fill(originalValue);
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });
  });

  test('peak shaving window enables and persists (#96)', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'Home', exact: true }).click();

    // Fields are hidden until the toggle is enabled
    await expect(page.getByText(/Window start/i)).not.toBeVisible();
    await page.getByRole('switch', { name: 'Enable peak shaving' }).click();
    await expect(page.getByText(/Window start/i)).toBeVisible();

    const startInput = page.locator('label').filter({ hasText: /Window start/i }).locator('input');
    await startInput.fill('06:00');
    const capInput = page.locator('label').filter({ hasText: /Max grid import during window/i }).locator('input');
    await capInput.fill('2.5');
    const floorInput = page.locator('label').filter({ hasText: /Free peak level/i }).locator('input');
    await floorInput.fill('1.5');

    const saveButton = page.getByRole('button', { name: 'Save', exact: true });
    await expect(saveButton).toBeEnabled();
    await saveButton.click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    await page.reload();
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await page.getByRole('button', { name: 'Home', exact: true }).click();

    await expect(page.getByRole('switch', { name: 'Enable peak shaving' })).toHaveAttribute('aria-checked', 'true');
    const reloadedStart = page.locator('label').filter({ hasText: /Window start/i }).locator('input');
    await expect(reloadedStart).toHaveValue('06:00');
    const reloadedCap = page.locator('label').filter({ hasText: /Max grid import during window/i }).locator('input');
    await expect(reloadedCap).toHaveValue('2.5');
    const reloadedFloor = page.locator('label').filter({ hasText: /Free peak level/i }).locator('input');
    await expect(reloadedFloor).toHaveValue('1.5');

    // Restore disabled so this test leaves the fixture as it found it.
    await page.getByRole('switch', { name: 'Enable peak shaving' }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });
  });

  test('fuse export limit is opt-in and persists through the API (#910)', async ({ request }) => {
    const before = (await (await request.get('/api/settings')).json()).home;
    expect(before.fuseLimitsExport ?? false).toBe(false);

    const on = await request.patch('/api/settings', { data: { home: { fuseLimitsExport: true } } });
    expect(on.ok()).toBeTruthy();
    const after = (await (await request.get('/api/settings')).json()).home;
    expect(after.fuseLimitsExport).toBe(true);

    // Restore so this test leaves the fixture as it found it.
    const off = await request.patch('/api/settings', { data: { home: { fuseLimitsExport: false } } });
    expect(off.ok()).toBeTruthy();
  });

  test('fuse export toggle appears with fuse protection and starts off (#910)', async ({ page }) => {
    // The CI fixture has no phase-current sensors, so fuse protection cannot
    // be switched on through the UI; serve settings with it already on.
    await page.route('**/api/settings', async (route) => {
      if (route.request().method() !== 'GET') return route.continue();
      const response = await route.fetch();
      const body = await response.json();
      body.home = { ...body.home, powerMonitoringEnabled: true };
      await route.fulfill({ response, json: body });
    });
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await page.getByRole('button', { name: 'Home', exact: true }).click();

    const exportSwitch = page.getByRole('switch', { name: 'Also limit export to the fuse' });
    await expect(exportSwitch).toHaveAttribute('aria-checked', 'false');
    await exportSwitch.click();
    await expect(exportSwitch).toHaveAttribute('aria-checked', 'true');
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeEnabled();
  });

  test('peak shaving all-day switch hides the window times and persists (#96)', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await page.getByRole('button', { name: 'Home', exact: true }).click();

    await page.getByRole('switch', { name: 'Enable peak shaving' }).click();
    const windowSwitch = page.getByRole('switch', { name: 'Only during a time window' });
    await expect(windowSwitch).toHaveAttribute('aria-checked', 'true');
    await expect(page.getByText(/Window start/i)).toBeVisible();

    // Off = around the clock: the time fields go away, the day picker stays.
    await windowSwitch.click();
    await expect(page.getByText(/Window start/i)).not.toBeVisible();
    await expect(page.getByText('Active days')).toBeVisible();

    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    await page.reload();
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await page.getByRole('button', { name: 'Home', exact: true }).click();

    await expect(page.getByRole('switch', { name: 'Only during a time window' })).toHaveAttribute('aria-checked', 'false');
    await expect(page.getByText(/Window start/i)).not.toBeVisible();

    // Restore the fixture: window back on, peak shaving off.
    await page.getByRole('switch', { name: 'Only during a time window' }).click();
    await page.getByRole('switch', { name: 'Enable peak shaving' }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });
  });

  test('hourly grid tariff with summer/winter profiles persists (#861)', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await page.getByRole('button', { name: 'Electricity Pricing', exact: true }).click();

    const tariffSwitch = page.getByRole('switch', { name: 'Hourly grid tariff' });
    await expect(tariffSwitch).toHaveAttribute('aria-checked', 'false');
    await tariffSwitch.click();
    await page.getByLabel(/All year .* 17:00/).fill('1.35');

    await page.getByRole('switch', { name: 'Separate summer and winter tariffs' }).click();
    await page.getByLabel(/Summer, Apr–Sep .* 17:00/).fill('0.6');

    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    await page.reload();
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await page.getByRole('button', { name: 'Electricity Pricing', exact: true }).click();

    await expect(page.getByLabel(/Winter, Oct–Mar .* 17:00/)).toHaveValue('1.35');
    await expect(page.getByLabel(/Winter, Oct–Mar .* 16:00/)).toHaveValue('0');
    await expect(page.getByLabel(/Summer, Apr–Sep .* 17:00/)).toHaveValue('0.6');

    // Restore the fixture: tariff off.
    await page.getByRole('switch', { name: 'Hourly grid tariff' }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });
  });

  test('system tab shows diagnostics', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'System', exact: true }).click();

    // System tab has Demo Mode section and Diagnostics section
    await expect(page.getByText('Demo Mode').first()).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText('Diagnostics').first()).toBeVisible({ timeout: 10_000 });
  });
});

test.describe('Control mode persists when saved from the Integrations tab (#787)', () => {
  // The Control Mode (TOU/VPP) toggle renders on the Integrations tab
  // alongside the platform picker and that platform's sensor list — it needs
  // to stay there, since switching platform changes which sensors apply.
  // Until #787 was fixed, the Integrations tab's own Save button did not
  // persist inverterForm at all (isDirty.sensors never saw it, and
  // saveSensors()'s payload never included an `inverter` key), so this is
  // the reporter's exact repro: no tab switch, just the Integrations tab's
  // Save button.

  test('switching to VPP enables Save on the Integrations tab and actually reaches the backend', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    // Default CI fixture is growatt_server_min (cloud) — switch to the SolaX
    // Modbus / Growatt MIN(GEN4) platform, the only one with a Control Mode
    // toggle. (The CI fixture has no sensors mapped for this platform, so a
    // full page reload afterwards would land on the setup wizard rather than
    // Settings — the assertions below check persistence via the settings API
    // directly instead, which is what actually regressed and is unaffected by
    // that unrelated completeness gate.)
    await page.getByRole('tab', { name: 'SolaX Modbus' }).click();
    await page.getByRole('button', { name: 'Growatt MIN/GEN4' }).click();

    const saveButton = page.getByRole('button', { name: 'Save', exact: true });

    await page.getByRole('button', { name: 'VPP Remote Power' }).click();

    // Symptom 1: Save must not stay disabled just because the only change
    // was to inverterForm.
    await expect(saveButton).toBeEnabled();
    await saveButton.click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    // Symptom 2: the save must have actually reached the backend, not just
    // updated React state and shown a success toast.
    const afterSave = await (await page.request.get('/api/settings')).json();
    expect(afterSave.inverter.platform).toBe('solax_modbus_growatt_min');
    expect(afterSave.inverter.controlMode).toBe('vpp');

    // Restore TOU and the original platform so later tests see an unmodified
    // install — no reload needed, so the wizard-redirect gate above never
    // applies. (Switching platform alone does not reset controlMode — only
    // deviceId/serviceDomain — so it must be flipped back explicitly too.)
    await page.getByRole('tab', { name: 'SolaX Modbus' }).click();
    await page.getByRole('button', { name: 'TOU Schedule (default)' }).click();
    await page.getByRole('tab', { name: 'Growatt Cloud' }).click();
    await expect(saveButton).toBeEnabled();
    await saveButton.click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    const restored = await (await page.request.get('/api/settings')).json();
    expect(restored.inverter.platform).toBe('growatt_server_min');
    expect(restored.inverter.controlMode).toBe('tou');
  });
});

test.describe('Inverter service domain override', () => {
  // The vendor service domain (huawei_solar / growatt_server) used to be
  // hardcoded, which forced a compatible integration under a different domain
  // name to become a whole new BESS platform (PR #412). It is now an override
  // on the inverter section, editable per install.
  //
  // The inverter form renders on the Integrations tab, and (since #787) is
  // saved correctly by either the Integrations tab's own Save button or the
  // Battery tab's — this spec exercises the Battery-tab path, which was
  // always correct, as a second independent route to the same data.

  const serviceDomainInput = (page: import('@playwright/test').Page) =>
    page.locator('label').filter({ hasText: /Service domain/i }).locator('input');

  test('shows the platform default as placeholder, not a value', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    const input = serviceDomainInput(page);
    await expect(input).toBeVisible();
    // Empty override — the effective domain is shown as a placeholder so an
    // untouched install stays on the platform default.
    await expect(input).toHaveValue('');
    await expect(input).toHaveAttribute('placeholder', 'growatt_server');
  });

  test('override persists across a reload', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await serviceDomainInput(page).fill('my_growatt_bridge');

    // The tab button is renamed to "Battery Unsaved changes" once the form is
    // dirty, so this cannot match on the exact label.
    await page.getByRole('button', { name: /^Battery( Unsaved changes)?$/ }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });

    await page.reload();
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
    await expect(serviceDomainInput(page)).toHaveValue('my_growatt_bridge');

    // Restore the default so later tests see an unmodified install.
    await serviceDomainInput(page).fill('');
    await page.getByRole('button', { name: /^Battery( Unsaved changes)?$/ }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText(/saved|success/i).first()).toBeVisible({ timeout: 5_000 });
  });
});

test.describe('Huawei grid power polarity override (#818)', () => {
  // The e2e backend is a Growatt install, so the Huawei tab is selected in the
  // form only and the PATCH is intercepted: saving for real would switch the
  // shared backend's platform and break every later spec.
  test('toggle is off by default and sends gridPowerPolarity on save', async ({ page }) => {
    await page.goto('/settings');
    await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });

    await page.getByRole('tab', { name: /Huawei/ }).click();

    const toggle = page.getByTestId('huawei-grid-import-positive');
    await expect(toggle).toBeVisible();
    await expect(toggle).not.toBeChecked();

    await toggle.check();

    const patchBodies: unknown[] = [];
    await page.route('**/api/settings', async route => {
      if (route.request().method() === 'PATCH') {
        patchBodies.push(route.request().postDataJSON());
        await route.abort();
      } else {
        await route.continue();
      }
    });

    await page.getByRole('button', { name: /^Battery( Unsaved changes)?$/ }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();

    await expect.poll(() => patchBodies.length).toBeGreaterThan(0);
    const inverter = (patchBodies[0] as { inverter: Record<string, unknown> }).inverter;
    expect(inverter.platform).toBe('huawei_solar_luna2000');
    expect(inverter.gridPowerPolarity).toBe('import_positive');
  });
});
