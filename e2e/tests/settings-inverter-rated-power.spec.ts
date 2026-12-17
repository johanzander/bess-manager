import { test, expect, type Page } from '@playwright/test';

// #976: Growatt applies a VPP power percentage to the inverter's rated power,
// so the Battery tab asks for that rating -- but only on an install that runs
// Growatt VPP control. The real /api/settings response is fetched and only its
// inverter section is swapped, so every other field the page reads stays real.

async function withInverter(
  page: Page,
  inverter: { platform: string; controlMode: string },
  inverterRatedPowerKw = 0,
): Promise<void> {
  await page.route('**/api/settings', async (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    body.inverter = { ...(body.inverter ?? {}), ...inverter };
    body.battery = { ...(body.battery ?? {}), inverterRatedPowerKw };
    await route.fulfill({ response, json: body });
  });
}

async function openBatteryTab(page: Page): Promise<void> {
  await page.goto('/settings');
  await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
  await page.getByRole('button', { name: 'Battery', exact: true }).click();
  await expect(page.getByText(/Total Capacity/i)).toBeVisible();
}

const ratedPowerInput = (page: Page) =>
  page.locator('label').filter({ hasText: /Inverter Rated Power/i }).locator('input');

test.describe('Inverter Rated Power field (#976)', () => {
  test('GEN3 Growatt (always VPP) shows the field with the stored rating', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_sph', controlMode: 'vpp' }, 10);
    await openBatteryTab(page);
    await expect(ratedPowerInput(page)).toBeVisible();
    await expect(ratedPowerInput(page)).toHaveValue('10');
    await expect(page.getByText(/percentage of the inverter's rated power/i)).toBeVisible();
  });

  test('GEN4 Growatt in VPP mode shows the field', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_min', controlMode: 'vpp' });
    await openBatteryTab(page);
    await expect(ratedPowerInput(page)).toBeVisible();
  });

  test('GEN4 Growatt in TOU mode hides the field', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_min', controlMode: 'tou' });
    await openBatteryTab(page);
    await expect(ratedPowerInput(page)).toHaveCount(0);
  });

  test('a non-Growatt-modbus platform hides the field', async ({ page }) => {
    await withInverter(page, { platform: 'growatt_server_min', controlMode: 'tou' });
    await openBatteryTab(page);
    await expect(ratedPowerInput(page)).toHaveCount(0);
  });
});
