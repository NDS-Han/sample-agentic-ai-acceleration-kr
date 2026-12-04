// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ServiceAccountKeysTable } from '@/components/service-accounts/ServiceAccountKeysTable';
import type { ServiceAccountKeyUsageItem } from '@/types/entities';

vi.mock('next-intl', () => ({
  useTranslations: () => (key: string, params?: Record<string, unknown>) =>
    params ? `${key}:${JSON.stringify(params)}` : key,
  useLocale: () => 'ko',
}));

vi.mock('@/components/common/ReportingTimezoneProvider', () => ({
  useReportingTz: () => 'Asia/Seoul',
  useDisplayTz: () => 'Asia/Seoul',
  useIsClient: () => true,
}));

vi.mock('@/components/common/usePointInTime', () => ({
  usePointInTime: () => ({
    header: (label: string) => label,
    stamp: (iso: string) => iso,
    cellTitle: () => undefined,
    title: undefined,
  }),
}));

function key(overrides: Partial<ServiceAccountKeyUsageItem>): ServiceAccountKeyUsageItem {
  return {
    key_id: 'k-1',
    key_prefix: 'sk-test',
    status: 'ACTIVE',
    issued_at: '2026-01-01T00:00:00Z',
    expires_at: '2027-01-01',
    revoked_at: null,
    last_used_at: null,
    requests: 0,
    cost_usd: 0,
    last_request_at: null,
    ...overrides,
  };
}

const activeOld = key({
  key_id: 'k-active-old',
  key_prefix: 'sk-active-old',
  status: 'ACTIVE',
  issued_at: '2026-01-01T09:00:00Z',
});
const activeNew = key({
  key_id: 'k-active-new',
  key_prefix: 'sk-active-new',
  status: 'ACTIVE',
  issued_at: '2026-01-03T09:00:00Z',
});
const expired = key({
  key_id: 'k-expired',
  key_prefix: 'sk-expired',
  status: 'EXPIRED',
  issued_at: '2026-01-02T09:00:00Z',
});
const revoked = key({
  key_id: 'k-revoked',
  key_prefix: 'sk-revoked',
  status: 'REVOKED',
  issued_at: '2026-01-04T09:00:00Z',
});

describe('ServiceAccountKeysTable status tabs', () => {
  it('상태 탭에 각 상태의 키 수를 표시한다', () => {
    render(<ServiceAccountKeysTable keys={[activeOld, activeNew, expired, revoked]} />);

    expect(screen.getByRole('button', { name: /keyStatus\.ACTIVE/ })).toHaveTextContent('2');
    expect(screen.getByRole('button', { name: /keyStatus\.EXPIRED/ })).toHaveTextContent(
      '1',
    );
    expect(screen.getByRole('button', { name: /keyStatus\.REVOKED/ })).toHaveTextContent(
      '1',
    );
  });

  it('기본 탭은 활성이고 활성 키만 보여준다', () => {
    render(<ServiceAccountKeysTable keys={[activeOld, expired, revoked]} />);

    expect(screen.getByRole('button', { name: /keyStatus\.ACTIVE/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(screen.getByText('sk-active-old')).toBeInTheDocument();
    expect(screen.queryByText('sk-expired')).not.toBeInTheDocument();
    expect(screen.queryByText('sk-revoked')).not.toBeInTheDocument();
  });

  it('활성 키가 0개면 첫 번째 비어 있지 않은 상태 탭을 기본 선택한다', () => {
    render(<ServiceAccountKeysTable keys={[expired, revoked]} />);

    expect(screen.getByRole('button', { name: /keyStatus\.ACTIVE/ })).toHaveAttribute(
      'aria-pressed',
      'false',
    );
    expect(screen.getByRole('button', { name: /keyStatus\.EXPIRED/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(screen.getByText('sk-expired')).toBeInTheDocument();
    expect(screen.queryByText('sk-revoked')).not.toBeInTheDocument();
  });

  it('탭을 누르면 그 상태의 키만 필터링한다', async () => {
    const user = userEvent.setup();
    render(<ServiceAccountKeysTable keys={[activeOld, expired, revoked]} />);

    await user.click(screen.getByRole('button', { name: /keyStatus\.EXPIRED/ }));
    expect(screen.queryByText('sk-active-old')).not.toBeInTheDocument();
    expect(screen.getByText('sk-expired')).toBeInTheDocument();
    expect(screen.queryByText('sk-revoked')).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /keyStatus\.REVOKED/ }));
    expect(screen.queryByText('sk-active-old')).not.toBeInTheDocument();
    expect(screen.queryByText('sk-expired')).not.toBeInTheDocument();
    expect(screen.getByText('sk-revoked')).toBeInTheDocument();
  });

  it('탭 안에서는 발급일 최신순으로 정렬한다', () => {
    render(<ServiceAccountKeysTable keys={[activeOld, activeNew]} />);

    const rows = screen.getAllByRole('row').map((row) => row.textContent ?? '');
    const newIndex = rows.findIndex((text) => text.includes('sk-active-new'));
    const oldIndex = rows.findIndex((text) => text.includes('sk-active-old'));
    expect(newIndex).toBeGreaterThanOrEqual(0);
    expect(oldIndex).toBeGreaterThanOrEqual(0);
    expect(newIndex).toBeLessThan(oldIndex);
  });

  it('빈 탭에는 그 상태의 빈 상태 메시지를 보여준다', async () => {
    const user = userEvent.setup();
    render(<ServiceAccountKeysTable keys={[activeOld]} />);

    await user.click(screen.getByRole('button', { name: /keyStatus\.EXPIRED/ }));
    expect(screen.getByText('noKeysByStatus.EXPIRED')).toBeInTheDocument();
  });
});
