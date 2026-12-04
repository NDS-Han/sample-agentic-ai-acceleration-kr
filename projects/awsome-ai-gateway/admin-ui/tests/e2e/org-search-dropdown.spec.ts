// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { expect, test, type Page } from '@playwright/test';
import fixtureData from './org-search-fixture-data.json';

function devAdminJwt(): string {
  const payload = {
    user_id: 'playwright-org-search-admin',
    email: 'playwright-org-search@example.local',
    display_name: 'Playwright Org Search Admin',
    role: 'ADMIN',
    team_id: null,
    department_id: null,
    issued_at: new Date().toISOString(),
    expires_at: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
  };
  return `dev.${Buffer.from(JSON.stringify(payload)).toString('base64url')}.sig`;
}

async function installMockAuth(page: Page, baseURL: string | undefined): Promise<void> {
  const origin = new URL(baseURL ?? 'http://localhost:3000').origin;
  const jwt = devAdminJwt();
  await page.route(`${origin}/api/auth/login`, async (route) => {
    await route.fulfill({
      status: 307,
      headers: {
        location: '/users',
        'set-cookie': `admin_jwt=${jwt}; Path=/; HttpOnly; SameSite=Lax`,
        'cache-control': 'no-store',
      },
      body: '',
    });
  });
}

async function signInAsAdmin(page: Page): Promise<void> {
  await page.goto('/api/auth/login');
  await page.waitForURL('/users');
}

function cssAlpha(color: string): number {
  if (color === 'transparent') return 0;
  const match = color.match(/^rgba?\((.+)\)$/);
  if (!match) return 1;
  const body = match[1].trim();
  if (body.includes('/')) {
    const alpha = body.split('/').pop()?.trim() ?? '1';
    const value = Number.parseFloat(alpha);
    return alpha.endsWith('%') ? value / 100 : value;
  }
  const parts = body.split(',').map((part) => part.trim());
  return parts.length >= 4 ? Number.parseFloat(parts[3]) : 1;
}

test.describe('organization search dropdown stacking', () => {
  test.describe.configure({ mode: 'serial', timeout: 60_000 });

  test.beforeEach(async ({ context, page, baseURL }) => {
    await context.addCookies([
      { name: 'locale', value: 'ko', url: baseURL ?? 'http://localhost:3000' },
    ]);
    await installMockAuth(page, baseURL);
  });

  for (const theme of ['light', 'dark'] as const) {
    test(`first email result is topmost and opaque on /users in ${theme} theme`, async ({ page }) => {
      await page.addInitScript((value) => {
        window.localStorage.setItem('theme', value);
      }, theme);
      await signInAsAdmin(page);
      await expect(page).toHaveURL(/\/users$/);
      await expect
        .poll(() => page.evaluate(() => document.documentElement.classList.contains('dark')))
        .toBe(theme === 'dark');
      await expect(page.getByRole('heading', { name: '사용자/팀 관리', level: 1 })).toBeVisible({ timeout: 30_000 });

      const input = page.getByRole('combobox');
      await expect(input).toBeVisible({ timeout: 30_000 });
      await input.fill(fixtureData.searchTerm);

      const expectedUser = fixtureData.searchUsers.items[0];
      const firstOption = page.getByRole('option').first();
      await expect(firstOption).toBeVisible();
      await expect(firstOption).toContainText(expectedUser.display_name);
      await expect(firstOption).toContainText(expectedUser.email);

      const hitTest = await firstOption.evaluate((option) => {
        const rect = option.getBoundingClientRect();
        const x = rect.left + rect.width / 2;
        const y = rect.top + rect.height / 2;
        const hit = document.elementFromPoint(x, y);
        return {
          hitInside: hit ? option.contains(hit) : false,
          hitDescription: hit
            ? `${hit.tagName.toLowerCase()}${hit.id ? `#${hit.id}` : ''}:${hit.textContent?.trim().slice(0, 80) ?? ''}`
            : 'null',
          x,
          y,
          rect: {
            left: rect.left,
            top: rect.top,
            width: rect.width,
            height: rect.height,
          },
        };
      });
      expect(hitTest.hitInside, JSON.stringify(hitTest, null, 2)).toBe(true);

      const dropdownStyle = await page.locator('#org-search-results').evaluate((list) => {
        const dropdown = list.parentElement;
        if (!dropdown) throw new Error('dropdown wrapper missing');
        const style = window.getComputedStyle(dropdown);
        return {
          backgroundColor: style.backgroundColor,
          boxShadow: style.boxShadow,
        };
      });
      expect(cssAlpha(dropdownStyle.backgroundColor)).toBe(1);
      expect(dropdownStyle.boxShadow).not.toBe('none');
    });
  }
});
