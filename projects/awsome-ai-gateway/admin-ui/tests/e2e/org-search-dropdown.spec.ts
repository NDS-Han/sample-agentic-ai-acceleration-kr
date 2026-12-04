// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { expect, test } from '@playwright/test';

function devAdminJwt(): string {
  const payload = {
    user_id: 'playwright-admin',
    email: 'playwright@example.local',
    display_name: 'Playwright Admin',
    role: 'ADMIN',
    team_id: null,
    department_id: null,
    issued_at: new Date().toISOString(),
    expires_at: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
  };
  return `dev.${Buffer.from(JSON.stringify(payload)).toString('base64url')}.sig`;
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
  test.beforeEach(async ({ context, baseURL }) => {
    await context.addCookies([
      {
        name: 'admin_jwt',
        value: devAdminJwt(),
        url: baseURL ?? 'http://localhost:3000',
      },
    ]);
  });

  for (const theme of ['light', 'dark'] as const) {
    test(`first result is topmost and opaque in ${theme} theme`, async ({ page }) => {
      await page.addInitScript((value) => {
        window.localStorage.setItem('theme', value);
      }, theme);
      await page.goto('/users/org-search-fixture');

      const input = page.getByRole('combobox');
      await expect(input).toBeVisible();
      await input.fill('Alpha');

      const firstOption = page.getByRole('option').first();
      await expect(firstOption).toBeVisible();
      await expect(firstOption).toContainText('Alpha Team');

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
