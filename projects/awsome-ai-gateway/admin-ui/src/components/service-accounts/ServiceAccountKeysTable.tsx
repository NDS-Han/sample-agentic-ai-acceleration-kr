'use client';

// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { useMemo, useState } from 'react';
import { useTranslations } from 'next-intl';
import { Badge } from '@/components/common/Badge';
import { useReportingTz } from '@/components/common/ReportingTimezoneProvider';
import { ReportingTzCaption } from '@/components/common/ReportingTzCaption';
import { Segmented } from '@/components/common/Segmented';
import { Table, THead, TBody, Tr, Th, Td } from '@/components/common/Table';
import { Usd } from '@/components/common/Usd';
import { usePointInTime } from '@/components/common/usePointInTime';
import { fmtDate } from '@/lib/utils/format';
import type { ServiceAccountKeyUsageItem } from '@/types/entities';
import { KeyStatus } from '@/types/enums';

const KEY_STATUSES = [KeyStatus.ACTIVE, KeyStatus.EXPIRED, KeyStatus.REVOKED] as const;

type KeyStatusMessageKey = 'keyStatus.ACTIVE' | 'keyStatus.EXPIRED' | 'keyStatus.REVOKED';
type EmptyKeysMessageKey =
  | 'noKeysByStatus.ACTIVE'
  | 'noKeysByStatus.EXPIRED'
  | 'noKeysByStatus.REVOKED';

function statusTone(status: ServiceAccountKeyUsageItem['status']) {
  return status === 'ACTIVE' ? ('teal' as const) : ('neutral' as const);
}

function issuedTime(iso: string): number {
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? 0 : ms;
}

export function ServiceAccountKeysTable({ keys }: { keys: ServiceAccountKeyUsageItem[] }) {
  const t = useTranslations('serviceAccounts');
  const tz = useReportingTz();
  const pit = usePointInTime();
  const [selectedStatus, setSelectedStatus] = useState<KeyStatus | null>(null);

  const counts = useMemo(() => {
    const next: Record<KeyStatus, number> = {
      [KeyStatus.ACTIVE]: 0,
      [KeyStatus.EXPIRED]: 0,
      [KeyStatus.REVOKED]: 0,
    };
    for (const key of keys) next[key.status] += 1;
    return next;
  }, [keys]);

  const defaultStatus =
    KEY_STATUSES.find((status) => counts[status] > 0) ?? KeyStatus.ACTIVE;
  const currentStatus = selectedStatus ?? defaultStatus;

  const visibleKeys = useMemo(
    () =>
      keys
        .filter((key) => key.status === currentStatus)
        .sort((a, b) => issuedTime(b.issued_at) - issuedTime(a.issued_at)),
    [keys, currentStatus],
  );

  return (
    <div className="glass rounded-apple p-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">{t('keysTitle')}</h3>
        <Segmented
          label={t('keyStatusCol')}
          value={currentStatus}
          onSelect={(value) => setSelectedStatus(value as KeyStatus)}
          items={KEY_STATUSES.map((status) => ({
            value: status,
            label: (
              <span className="inline-flex items-baseline gap-1.5">
                <span>{t(`keyStatus.${status}` as KeyStatusMessageKey)}</span>
                <span className="tabular-nums">
                  {counts[status].toLocaleString()}
                </span>
              </span>
            ),
          }))}
        />
      </div>
      <Table>
        <THead>
          <Tr>
            <Th>{t('keyPrefix')}</Th>
            <Th>{t('keyStatusCol')}</Th>
            <Th>{pit.header(t('keyIssuedAt'))}</Th>
            <Th>{t('keyExpiresAt')}</Th>
            <Th>{pit.header(t('keyLastRequest'))}</Th>
            <Th numeric>{t('keyRequests')}</Th>
            <Th numeric>{t('keyCost')}</Th>
          </Tr>
        </THead>
        <TBody>
          {visibleKeys.map((k) => (
            <Tr key={k.key_id}>
              <Td>
                <Badge tone="teal">{k.key_prefix}</Badge>
              </Td>
              <Td>
                <Badge tone={statusTone(k.status)}>
                  {t(`keyStatus.${k.status}` as KeyStatusMessageKey)}
                </Badge>
              </Td>
              <Td className="text-muted-foreground" title={pit.cellTitle(k.issued_at) ?? pit.title}>
                {pit.stamp(k.issued_at)}
              </Td>
              <Td className="text-muted-foreground">{fmtDate(k.expires_at, tz)}</Td>
              <Td
                className="text-muted-foreground"
                title={pit.cellTitle(k.last_request_at) ?? pit.title}
              >
                {k.last_request_at ? pit.stamp(k.last_request_at) : '—'}
              </Td>
              <Td numeric className="text-muted-foreground">
                {k.requests.toLocaleString()}
              </Td>
              <Td numeric className="text-muted-foreground">
                <Usd value={k.cost_usd} />
              </Td>
            </Tr>
          ))}
          {visibleKeys.length === 0 && (
            <Tr>
              <Td className="text-muted-foreground" colSpan={7}>
                {t(`noKeysByStatus.${currentStatus}` as EmptyKeysMessageKey)}
              </Td>
            </Tr>
          )}
        </TBody>
      </Table>
      {/* 만료일만 시각 없는 날짜(리포팅 TZ). */}
      <ReportingTzCaption kind="dateOnly" className="mt-2" />
    </div>
  );
}
