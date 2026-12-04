// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { notFound } from 'next/navigation';
import { OrgTreeView } from '@/components/users/OrgTreeView';
import type { OrgNodeMeta, OrgTreeNode } from '@/types/entities';

const BASE_META: OrgNodeMeta = {
  member_count: null,
  team_count: null,
  leader_name: null,
  leader_user_id: null,
  email: null,
  role: null,
  team_name: null,
};

function meta(overrides: Partial<OrgNodeMeta> = {}): OrgNodeMeta {
  return { ...BASE_META, ...overrides };
}

function department(index: number, children: OrgTreeNode[] = []): OrgTreeNode {
  return {
    id: `fixture-dept-${index}`,
    name: `Fixture Department ${index}`,
    type: 'DEPARTMENT',
    children,
    meta: meta({ member_count: 3, team_count: 1 }),
  };
}

const alphaTeam: OrgTreeNode = {
  id: 'fixture-team-alpha',
  name: 'Alpha Team',
  type: 'TEAM',
  children: [],
  meta: meta({ member_count: 2 }),
};

const fixtureRoot: OrgTreeNode = {
  id: 'fixture-org',
  name: 'Fixture Org',
  type: 'ORGANIZATION',
  children: [
    department(1, [alphaTeam]),
    department(2),
    department(3),
    department(4),
    department(5),
    department(6),
    department(7),
    department(8),
  ],
  meta: meta({ member_count: 24, team_count: 8 }),
};

export default function OrgSearchFixturePage() {
  if (process.env.NODE_ENV === 'production') notFound();
  return <OrgTreeView root={fixtureRoot} />;
}
