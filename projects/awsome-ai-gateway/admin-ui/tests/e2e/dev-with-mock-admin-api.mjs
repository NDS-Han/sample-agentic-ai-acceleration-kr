// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { fileURLToPath } from 'node:url';

const fixture = JSON.parse(
  readFileSync(new URL('./org-search-fixture-data.json', import.meta.url), 'utf8'),
);
const nextBin = fileURLToPath(new URL('../../node_modules/next/dist/bin/next', import.meta.url));
const ORG_SEARCH_TEST_USER_ID = 'playwright-org-search-admin';
const nextDevPort = Number(process.env.ORG_SEARCH_E2E_PORT ?? 3101);

if (!Number.isInteger(nextDevPort) || nextDevPort < 1 || nextDevPort > 65535) {
  throw new Error(`invalid ORG_SEARCH_E2E_PORT: ${process.env.ORG_SEARCH_E2E_PORT}`);
}

function sendJson(response, status, body) {
  response.writeHead(status, {
    'Content-Type': 'application/json',
    'Cache-Control': 'no-store',
  });
  response.end(JSON.stringify(body));
}

function adminJwtUserId(request) {
  const cookie = request.headers.cookie ?? '';
  const encoded = cookie.match(/(?:^|;\s*)admin_jwt=([^;]+)/)?.[1];
  if (!encoded) return null;
  try {
    const payload = encoded.split('.')[1];
    return JSON.parse(Buffer.from(payload, 'base64url').toString('utf8')).user_id ?? null;
  } catch {
    return null;
  }
}

function searchUsers(term) {
  const needle = term.trim().toLowerCase();
  const items = fixture.searchUsers.items.filter((user) =>
    user.email.toLowerCase().includes(needle) || user.display_name.toLowerCase().includes(needle),
  );
  return { items, truncated: false };
}

const mockAdminApi = createServer((request, response) => {
  const url = new URL(request.url ?? '/', 'http://127.0.0.1');
  const isOrgSearchTest = adminJwtUserId(request) === ORG_SEARCH_TEST_USER_ID;

  if (request.method === 'GET' && url.pathname === '/health') {
    sendJson(response, 200, { status: 'ok' });
    return;
  }

  if (isOrgSearchTest && request.method === 'GET' && url.pathname === '/admin/users/tree') {
    sendJson(response, 200, fixture.tree);
    return;
  }

  if (isOrgSearchTest && request.method === 'GET' && url.pathname === '/admin/users/search') {
    sendJson(response, 200, searchUsers(url.searchParams.get('q') ?? ''));
    return;
  }

  if (isOrgSearchTest && request.method === 'GET' && url.pathname === '/admin/audit/logs') {
    sendJson(response, 200, { items: [] });
    return;
  }

  if (
    isOrgSearchTest &&
    request.method === 'GET' &&
    /^\/admin\/organizations\/[^/]+\/allowed-clients$/.test(url.pathname)
  ) {
    sendJson(response, 200, { scope_id: url.pathname.split('/')[3], clients: [] });
    return;
  }

  sendJson(response, 404, {
    error: {
      code: 'not_found',
      message: `mock admin-api route not implemented: ${url.pathname}`,
    },
  });
});

let mockAdminApiClosing = false;

function closeMockAdminApi(callback) {
  if (mockAdminApiClosing) {
    callback?.();
    return;
  }
  mockAdminApiClosing = true;
  mockAdminApi.close(() => callback?.());
  mockAdminApi.closeAllConnections?.();
}

function shutdown(child) {
  if (child.exitCode === null && child.signalCode === null) child.kill('SIGTERM');
  closeMockAdminApi();
  setTimeout(() => {
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
  }, 2_000).unref();
}

mockAdminApi.listen(0, '127.0.0.1', () => {
  const address = mockAdminApi.address();
  if (!address || typeof address === 'string') {
    throw new Error('mock admin-api did not bind to a TCP port');
  }

  const child = spawn(process.execPath, [nextBin, 'dev', '--port', String(nextDevPort)], {
    env: {
      ...process.env,
      ADMIN_API_URL: `http://127.0.0.1:${address.port}`,
      DEV_LOGIN_ENABLED: 'true',
    },
    stdio: 'inherit',
  });

  process.once('SIGINT', () => shutdown(child));
  process.once('SIGTERM', () => shutdown(child));
  child.once('exit', (code, signal) => {
    closeMockAdminApi(() => process.exit(code ?? (signal ? 1 : 0)));
  });
});
