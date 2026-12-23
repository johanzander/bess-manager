import { test, expect, type Page } from '@playwright/test';

// #976: a Growatt VPP power percentage is relative to a full-scale power that
// is specific to the install, so the Battery tab asks for it -- but only on an install that runs
// Growatt VPP control. The real /api/settings response is fetched and only its
// inverter section is swapped, so every other field the page reads stays real.

async function withInverter(
  page: Page,
  inverter: { platform: string; controlMode: string },
  vppFullScalePowerKw = 0,
): Promise<void> {
  await page.route('**/api/settings', async (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    body.inverter = { ...(body.inverter ?? {}), ...inverter };
    body.battery = { ...(body.battery ?? {}), vppFullScalePowerKw };
    await route.fulfill({ response, json: body });
  });
}

async function openBatteryTab(page: Page): Promise<void> {
  await page.goto('/settings');
  await expect(page.getByText('Loading settings')).not.toBeVisible({ timeout: 15_000 });
  await page.getByRole('button', { name: 'Battery', exact: true }).click();
  await expect(page.getByText(/Total Capacity/i)).toBeVisible();
}

const fullScaleInput = (page: Page) =>
  page.locator('label').filter({ hasText: /VPP Power at 100%/i }).locator('input');

test.describe('VPP Power at 100% field (#976)', () => {
  test('GEN3 Growatt (always VPP) shows the field with the stored value', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_sph', controlMode: 'vpp' }, 10);
    await openBatteryTab(page);
    await expect(fullScaleInput(page)).toBeVisible();
    await expect(fullScaleInput(page)).toHaveValue('10');
    await expect(page.getByText(/can differ from both the inverter's\s+nameplate/i)).toBeVisible();
  });

  test('GEN4 Growatt in VPP mode shows the field', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_min', controlMode: 'vpp' });
    await openBatteryTab(page);
    await expect(fullScaleInput(page)).toBeVisible();
  });

  test('GEN4 Growatt in TOU mode hides the field', async ({ page }) => {
    await withInverter(page, { platform: 'solax_modbus_growatt_min', controlMode: 'tou' });
    await openBatteryTab(page);
    await expect(fullScaleInput(page)).toHaveCount(0);
  });

  test('a non-Growatt-modbus platform hides the field', async ({ page }) => {
    await withInverter(page, { platform: 'growatt_server_min', controlMode: 'tou' });
    await openBatteryTab(page);
    await expect(fullScaleInput(page)).toHaveCount(0);
  });
});
