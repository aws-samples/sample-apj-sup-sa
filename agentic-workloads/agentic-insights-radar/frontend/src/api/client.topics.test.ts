// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/** Topic watch requests: the paths, methods and bodies the API expects. */
import { describe, expect, it } from 'vitest';

import { ApiClient } from './client';

describe('topic watches', () => {
  it('calls each route with its method and body, and quotes the id', async () => {
    const seen: { url: string; method: string; body: unknown }[] = [];
    const api = new ApiClient(
      () => 'tok',
      (async (url: string, init?: RequestInit) => {
        seen.push({ url, method: init?.method ?? 'GET', body: init?.body ? JSON.parse(String(init.body)) : undefined });
        return new Response('{}', { status: 200 });
      }) as unknown as typeof fetch,
    );
    await api.topics();
    await api.createTopic({ topic: 'ports', threshold: 0.4 });
    await api.updateTopic('0123456789abcdef', { types: ['signal'] });
    await api.updateTopic('a/b', { threshold: 0.5 });
    await api.deleteTopic('0123456789abcdef');
    await api.simulateTopic({ topic: 'ports', since: '2026-12-01T00:00:00Z' });
    expect(seen.map((s) => `${s.method} ${new URL(s.url, 'https://x').pathname}`)).toEqual([
      'GET /api/me/watches/topics',
      'POST /api/me/watches/topics',
      'PATCH /api/me/watches/topics/0123456789abcdef',
      'PATCH /api/me/watches/topics/a%2Fb',
      'DELETE /api/me/watches/topics/0123456789abcdef',
      'POST /api/me/watches/topics/simulate',
    ]);
    expect(seen.map((s) => s.body)).toEqual([
      undefined,
      { topic: 'ports', threshold: 0.4 },
      { types: ['signal'] },
      { threshold: 0.5 },
      undefined,
      { topic: 'ports', since: '2026-12-01T00:00:00Z' },
    ]);
  });
});
