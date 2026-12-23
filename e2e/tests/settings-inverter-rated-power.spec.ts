import { test, expect, type Page } from '@playwright/test';

// #976: Growatt GEN3 (SPH) applies a VPP percentage to the inverter's rating, so
// the Battery tab asks for it there and nowhere else. The real /api/settings
// response is fetched and only these fields are swapped.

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
  test('GEN3 Growatt shows the field with the stored value', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_sph', controlMode: 'vpp' }, 10);
    await openBatteryTab(page);
    await expect(ratedPowerInput(page)).toBeVisible();
    await expect(ratedPowerInput(page)).toHaveValue('10');
    await expect(page.getByText(/percentage of the\s+inverter's rated power/i)).toBeVisible();
  });

  test('GEN4 Growatt in VPP mode hides the field', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_min', controlMode: 'vpp' });
    await openBatteryTab(page);
    await expect(ratedPowerInput(page)).toHaveCount(0);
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
