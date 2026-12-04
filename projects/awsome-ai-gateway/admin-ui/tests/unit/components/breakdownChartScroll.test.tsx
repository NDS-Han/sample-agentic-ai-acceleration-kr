// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * 모델/사용자 breakdown 차트의 높이 상한·내부 세로 스크롤 계약.
 * 많은 항목에서 카드가 무한히 커지지 않고, 적은 항목에서는 스크롤/페이드가 없다.
 */

import { fireEvent, render, screen } from '@testing-library/react';
import { NextIntlClientProvider, type AbstractIntlMessages } from 'next-intl';
import type { ReactNode } from 'react';
import { describe, expect, it, vi } from 'vitest';

import en from '../../../messages/en.json';
import { BreakdownChartClient } from '@/components/analytics/BreakdownChartClient';
import {
  USER_MODEL_OPEN_EVENT,
  type UserModelOpenDetail,
  type UserModelTarget,
} from '@/components/analytics/userModel';

vi.mock('next-themes', () => ({
  useTheme: () => ({ resolvedTheme: 'light' }),
}));

// jsdom 은 ResizeObserver/레이아웃이 없어 ResponsiveContainer 자식이 렌더되지 않는다.
// 숫자 width/height 를 주는 실제 ResponsiveContainer 로 감싸 차트 내부(SVG tick 포함)까지
// 렌더되게 한다.
vi.mock('recharts', async () => {
  const actual = await vi.importActual<typeof import('recharts')>('recharts');
  return {
    ...actual,
    ResponsiveContainer: ({ height, children }: { height?: number | string; children?: ReactNode }) => {
      const numericHeight = typeof height === 'number' ? height : 400;
      return (
        <actual.ResponsiveContainer width={640} height={numericHeight}>
          {children}
        </actual.ResponsiveContainer>
      );
    },
  };
});

function renderChart(count: number, userTargets?: UserModelTarget[]) {
  const labels = Array.from({ length: count }, (_, i) => `Item ${i + 1}`);
  const values = Array.from({ length: count }, (_, i) => (count - i) * 10);
  return render(
    <NextIntlClientProvider locale="en" messages={en as unknown as AbstractIntlMessages}>
      <BreakdownChartClient
        labels={labels}
        values={values}
        title="Cost by Model"
        userTargets={userTargets}
      />
    </NextIntlClientProvider>,
  );
}

describe('BreakdownChartClient 스크롤 높이', () => {
  it('30개 항목: 막대 콘텐츠는 30×32px를 유지하고 뷰포트는 고정 상한 안에 있다', () => {
    renderChart(30);

    const scroll = screen.getByTestId('breakdown-scroll-region');
    const bars = screen.getByTestId('breakdown-bars-content');
    const fixedAxis = screen.getByTestId('breakdown-fixed-axis');

    // 32px/행 유지 — 30개면 내부 막대 영역은 960px 다.
    expect(bars).toHaveStyle({ height: '960px' });
    // 보이는 막대 영역 320px(10행) + 고정 축 28px. 카드 전체 높이가
    // 비용 추이 카드의 자연 높이(약 410px)를 넘지 않게 하는 상한이다.
    expect(scroll).toHaveStyle({ height: '348px' });
    expect(fixedAxis).toHaveStyle({ height: '28px' });
    expect(scroll).toHaveAttribute('data-overflowing', 'true');
    expect(scroll).toHaveAttribute('tabindex', '0');
    expect(scroll).toHaveAttribute('aria-label', 'Cost by Model chart scroll area');
    expect(screen.getByTestId('breakdown-bottom-fade')).toBeInTheDocument();

    // 값 축은 스크롤 콘텐츠 밖으로 사라지지 않고 고정 스트립에 남는다.
    expect(fixedAxis.querySelector('.recharts-xAxis')).not.toBeNull();
    expect(fixedAxis.textContent).toContain('$0');
  });

  it('5개 항목: 콘텐츠가 들어가면 스크롤도 페이드도 없다', () => {
    renderChart(5);

    const scroll = screen.getByTestId('breakdown-scroll-region');
    const bars = screen.getByTestId('breakdown-bars-content');

    expect(bars).toHaveStyle({ height: '160px' });
    // 적은 항목은 뷰포트가 콘텐츠 높이로 줄어든다 — grid stretch 로 카드가
    // 비용 추이 높이까지 늘어날 때 차트는 위쪽에 붙고 스크롤만 생기지 않는다.
    expect(scroll).toHaveStyle({ height: '188px' });
    expect(scroll).toHaveAttribute('data-overflowing', 'false');
    expect(screen.queryByTestId('breakdown-bottom-fade')).not.toBeInTheDocument();
  });

  it('By User 모드: 이름 tick 클릭이 사용자 breakdown 드로어 이벤트를 연다', () => {
    const targets: UserModelTarget[] = [
      { user_id: 'u1', email: 'kim@example.com', name: 'Item 1' },
      { user_id: 'u2', email: 'lee@example.com', name: 'Item 2' },
    ];
    const opened: UserModelOpenDetail[] = [];
    const listener = (event: Event) => opened.push((event as CustomEvent<UserModelOpenDetail>).detail);
    window.addEventListener(USER_MODEL_OPEN_EVENT, listener);
    try {
      renderChart(2, targets);

      const tick = screen.getByRole('button', { name: 'Item 1: open model breakdown' });
      fireEvent.click(tick);

      expect(opened).toHaveLength(1);
      expect(opened[0]).toMatchObject({ user_id: 'u1', email: 'kim@example.com', name: 'Item 1' });
      expect(opened[0].trigger).toBe(tick);
    } finally {
      window.removeEventListener(USER_MODEL_OPEN_EVENT, listener);
    }
  });
});
