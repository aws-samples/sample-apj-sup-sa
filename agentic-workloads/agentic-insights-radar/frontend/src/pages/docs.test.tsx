// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

import { fireEvent, render, screen } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it } from 'vitest';

import { DOC_NODES, findDoc, searchDocs, visibleDocs } from '@/docs/registry';
import { applyProfile } from '@/lib/profile';
import { DocsPage } from '@/pages/DocsPage';
import { ADMIN, fakeApi, VIEWER, wrap } from '@/test/session';

const page = (path: string, me = ADMIN) =>
  render(
    wrap(
      <Routes>
        <Route path="/docs" element={<DocsPage />} />
        <Route path="/docs/:id" element={<DocsPage />} />
      </Routes>,
      { api: fakeApi({}).api, path, me },
    ),
  );

const reset = () => applyProfile({ app_name: '', tagline: '', about_md: '', version: 0, lists: {} });

describe('the documentation registry (CTR /docs parity)', () => {
  afterEach(reset);

  it('has unique ids, text for search and a body for every article', () => {
    expect(new Set(DOC_NODES.map((n) => n.id)).size).toBe(DOC_NODES.length);
    for (const n of DOC_NODES) {
      expect(n.text().length, n.id).toBeGreaterThan(40);
      expect(n.body(), n.id).toBeTruthy();
    }
  });

  it('keeps administrator articles from other readers', () => {
    const admin = DOC_NODES.filter((n) => n.admin).map((n) => n.id);
    expect(admin).toEqual(expect.arrayContaining(['modules', 'admin']));
    expect(visibleDocs(false).map((n) => n.id)).not.toEqual(expect.arrayContaining(['modules']));
    expect(visibleDocs(false).some((n) => n.admin)).toBe(false);
    expect(findDoc('admin', false)).toBeUndefined();
    expect(findDoc('admin', true)?.title).toBe('Administration');
  });

  it('leaves out a section the deployment hides', () => {
    expect(findDoc('radars', true)).toBeDefined();
    applyProfile({ app_name: 'Trade Radar', tagline: '', about_md: '', version: 1, lists: {}, sections: { radars: false, products: false } });
    expect(findDoc('radars', true)).toBeUndefined();
    expect(findDoc('products', true)).toBeUndefined();
    expect(findDoc('getting-started', true)?.text()).toContain('Trade Radar'); // the deployment's own name
  });

  it('searches titles, keywords and text, every word, title matches first', () => {
    expect(searchDocs('', false)).toEqual(visibleDocs(false));
    expect(searchDocs('unsubscribe', false).map((n) => n.id)).toEqual(['deliveries']);
    // A viewer finds how to propose a source; the approving side is in the administrators' article.
    expect(searchDocs('propose source', false).map((n) => n.id)).toEqual(['propose-source']);
    expect(searchDocs('approve proposals', true).map((n) => n.id)).toContain('modules');
    expect(searchDocs('THRESHOLD preview', false).map((n) => n.id)).toEqual(['whats-new']);
    expect(searchDocs('radars', true)[0]?.id).toBe('radars');
    expect(searchDocs('no such words anywhere', true)).toEqual([]);
  });
});

describe('the documentation page', () => {
  afterEach(reset);

  it('opens on the first article and moves between articles', async () => {
    page('/docs');
    expect(await screen.findByRole('heading', { name: 'Getting started', level: 2 })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('link', { name: 'Troubleshooting' }));
    expect(await screen.findByRole('heading', { name: 'Troubleshooting', level: 2 })).toBeInTheDocument();
    expect(screen.getByText(/AI features are paused/)).toBeInTheDocument();
  });

  it('filters the list and says when nothing matches', async () => {
    page('/docs/chat', VIEWER);
    const box = await screen.findByRole('searchbox', { name: 'Search the documentation' });
    fireEvent.change(box, { target: { value: 'unsubscribe' } });
    expect(screen.getAllByText('1 match').length).toBeGreaterThan(0);
    expect(screen.getByRole('link', { name: 'Getting the digest by Slack or email' })).toBeInTheDocument();
    fireEvent.change(box, { target: { value: 'tariff' } });
    expect(screen.getByText('No article matches. Try fewer words.')).toBeInTheDocument();
    fireEvent.change(box, { target: { value: 'chat budget' } });
    expect(screen.getAllByText(/^\d+ matches$/).length).toBeGreaterThan(0);
  });

  it('says so for an unknown article, and for an administrator article to a viewer', async () => {
    page('/docs/nope');
    expect(await screen.findByRole('heading', { name: 'No such article' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('link', { name: 'Go to the documentation' }));
    expect(await screen.findByRole('heading', { name: 'Getting started', level: 2 })).toBeInTheDocument();
  });

  it('hides administrator articles from a viewer', async () => {
    page('/docs/admin', VIEWER);
    expect(await screen.findByRole('heading', { name: 'No such article' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Modules and sources' })).not.toBeInTheDocument();
  });
});
