// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { defineConfig, devices } from '@playwright/test';

const orgSearchPort = Number(process.env.ORG_SEARCH_E2E_PORT ?? 3101);

if (!Number.isInteger(orgSearchPort) || orgSearchPort < 1 || orgSearchPort > 65535) {
  throw new Error(`invalid ORG_SEARCH_E2E_PORT: ${process.env.ORG_SEARCH_E2E_PORT}`);
}

const orgSearchBaseURL = `http://localhost:${orgSearchPort}`;

export default defineConfig({
  testDir: './tests/e2e',
  testMatch: '**/org-search-dropdown.spec.ts',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 1 : undefined,
  reporter: 'html',
  use: {
    baseURL: orgSearchBaseURL,
    trace: 'on-first-retry',
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
  ],
  webServer: {
    command: 'node tests/e2e/dev-with-mock-admin-api.mjs',
    url: orgSearchBaseURL,
    reuseExistingServer: false,
    env: {
      ORG_SEARCH_E2E_PORT: String(orgSearchPort),
    },
  },
});
