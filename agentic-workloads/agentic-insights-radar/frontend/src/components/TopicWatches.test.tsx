// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import type { TopicWatch } from '@/api/types';
import { fakeApi, wrap } from '@/test/session';

import TopicWatches, { thresholdError, topicError, TOPIC_MAX, TOPIC_TYPES } from './TopicWatches';

const watch = (id: string, topic: string, extra: Partial<TopicWatch> = {}): TopicWatch => ({
  id,
  topic,
  threshold: 0.3,
  types: [],
  label: '',
  at: '2026-12-10T00:00:00.000Z',
  ...extra,
});

const preview = (items: unknown[] = []) => ({
  topic: 'port congestion',
  threshold: 0.3,
  types: [],
  since: '2026-12-10T00:00:00.000Z',
  count: items.length,
  items,
  judged: false,
  note: 'The relevance judge runs only when a delivery is built; these are the similarity matches.',
});

const typeInto = (name: RegExp, value: string) => fireEvent.change(screen.getByRole('textbox', { name }), { target: { value } });

describe('topic watches (CTR topic subscriptions)', () => {
  it('checks the topic and threshold text', () => {
    expect(topicError('')).toMatch(/Describe the topic/);
    expect(topicError('   ')).toMatch(/Describe the topic/);
    expect(topicError('x'.repeat(TOPIC_MAX + 1))).toMatch(/500 characters/);
    expect(topicError('x'.repeat(TOPIC_MAX))).toBeNull();
    expect(thresholdError('')).toBeNull();
    for (const ok of ['0', '1', '0.45']) expect(thresholdError(ok)).toBeNull();
    for (const bad of ['-0.1', '1.5', 'abc', 'NaN', 'Infinity']) expect(thresholdError(bad)).not.toBeNull();
  });

  it('lists topics, previews one and watches it', async () => {
    let items = [watch('0123456789abcdef', 'tariffs', { threshold: 0.5, types: ['signal', 'trend'] })];
    const { api, calls } = fakeApi({
      'GET /api/me/watches/topics': () => ({ items, max: 20 }),
      'POST /api/me/watches/topics/simulate': () =>
        preview([{ id: 'signal/s1', type: 'signal', title: 'Port queues grow', summary: 'Longer waits', updated_at: '2026-12-15T00:00:00.000Z', similarity: 0.812 }]),
      'POST /api/me/watches/topics': (body: unknown) => {
        const w = watch('fedcba9876543210', (body as { topic: string }).topic);
        items = [...items, w];
        return w;
      },
    });
    render(wrap(<TopicWatches />, { api }));
    expect(await screen.findByText('tariffs')).toBeInTheDocument();
    expect(screen.getByText('0.50')).toBeInTheDocument();
    expect(screen.getByText('Signals, Trends')).toBeInTheDocument();
    expect(screen.getByText('(1/20)')).toBeInTheDocument();
    typeInto(/^Topic/, '  port congestion ');
    typeInto(/Threshold/, '0.4');
    fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));
    expect(await screen.findByText('Port queues grow')).toBeInTheDocument();
    expect(screen.getByText(/similarity 0.81/)).toBeInTheDocument();
    expect(screen.getByText(/1 match for "port congestion"/)).toBeInTheDocument();
    expect(screen.getByText(/relevance judge runs only/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Watch topic' }));
    expect(await screen.findByText(/Watching "port congestion"/)).toBeInTheDocument();
    expect(await screen.findByText('(2/20)')).toBeInTheDocument();
    expect(screen.queryByText('Port queues grow')).not.toBeInTheDocument(); // the preview is cleared
    const posts = calls.filter((c) => c.method === 'POST');
    expect(posts.map((c) => c.body)).toEqual([
      { topic: 'port congestion', threshold: 0.4 },
      { topic: 'port congestion', threshold: 0.4 },
    ]);
  });

  it('refuses bad input before calling the API', async () => {
    const { api, calls } = fakeApi({ 'GET /api/me/watches/topics': { items: [], max: 20 } });
    render(wrap(<TopicWatches />, { api }));
    expect(await screen.findByText('You watch no topics yet.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Watch topic' }));
    expect(await screen.findByText(/Describe the topic/)).toBeInTheDocument();
    typeInto(/^Topic/, 'ports');
    typeInto(/Threshold/, '2');
    fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));
    expect(await screen.findByText(/number from 0 to 1/)).toBeInTheDocument();
    expect(calls.filter((c) => c.method === 'POST')).toEqual([]);
  });

  it('shows an empty preview and an API refusal', async () => {
    const { api } = fakeApi({
      'GET /api/me/watches/topics': { items: [], max: 20 },
      'POST /api/me/watches/topics/simulate': () => preview([]),
      'POST /api/me/watches/topics': () => {
        throw { status: 400, code: 'invalid', message: 'you already watch this topic' };
      },
    });
    render(wrap(<TopicWatches />, { api }));
    await screen.findByText('You watch no topics yet.');
    typeInto(/^Topic/, 'ports');
    fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));
    expect(await screen.findByText(/No records are that close yet/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Watch topic' }));
    expect(await screen.findByText(/you already watch this topic/)).toBeInTheDocument();
  });

  it('names every type as such, drops a stale preview and tells the page after a change', async () => {
    let items = [watch('0123456789abcdef', 'tariffs', { types: TOPIC_TYPES.map(([v]) => v) })];
    const { api } = fakeApi({
      'GET /api/me/watches/topics': () => ({ items, max: 20 }),
      'POST /api/me/watches/topics/simulate': () =>
        preview([{ id: 'signal/s1', type: 'signal', title: 'Port queues grow', summary: 'x', updated_at: '2026-12-15T00:00:00.000Z', similarity: 0.5 }]),
      'POST /api/me/watches/topics': (body: unknown) => {
        const w = watch('fedcba9876543210', (body as { topic: string }).topic);
        items = [...items, w];
        return w;
      },
      'DELETE /api/me/watches/topics/0123456789abcdef': () => {
        items = items.filter((w) => w.id !== '0123456789abcdef');
        return { id: '0123456789abcdef', watching: false };
      },
    });
    const onChange = vi.fn();
    render(wrap(<TopicWatches onChange={onChange} />, { api }));
    await screen.findByText('tariffs');
    expect(within(screen.getByRole('table')).getByText('Every type')).toBeInTheDocument(); // the API stores "every type" as the full list
    typeInto(/^Topic/, 'port congestion');
    fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));
    expect(await screen.findByText('Port queues grow')).toBeInTheDocument();
    typeInto(/Threshold/, '0.6'); // the preview was for 0.3
    expect(screen.queryByText('Port queues grow')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));
    expect(await screen.findByText('Port queues grow')).toBeInTheDocument();
    typeInto(/^Topic/, 'port delays');
    expect(screen.queryByText('Port queues grow')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));
    expect(await screen.findByText('Port queues grow')).toBeInTheDocument();
    createWrapper(document.body).findMultiselect()!.openDropdown();
    createWrapper(document.body).findMultiselect()!.selectOptionByValue('gap');
    expect(screen.queryByText('Port queues grow')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Watch topic' }));
    await screen.findByText(/Watching "port delays"/);
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: 'Stop watching tariffs' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete' }));
    await screen.findByText(/Stopped watching "tariffs"/);
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(2));
  });

  it('stops watching after a confirmation, and says when the list is full', async () => {
    let items = [watch('0123456789abcdef', 'tariffs')];
    const { api, calls } = fakeApi({
      'GET /api/me/watches/topics': () => ({ items, max: 1 }),
      'DELETE /api/me/watches/topics/0123456789abcdef': () => {
        items = [];
        return { id: '0123456789abcdef', watching: false };
      },
    });
    render(wrap(<TopicWatches />, { api }));
    await screen.findByText('tariffs');
    expect(screen.getByRole('button', { name: 'Watch topic' })).toBeDisabled();
    expect(screen.getByText(/most topics allowed/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Stop watching tariffs' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    expect(await screen.findByText(/Stopped watching "tariffs"/)).toBeInTheDocument();
    expect(await screen.findByText('You watch no topics yet.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Watch topic' })).not.toBeDisabled();
    expect(calls.filter((c) => c.method === 'DELETE')).toHaveLength(1);
  });

  it('sends the chosen types, and Cancel keeps the topic', async () => {
    const { api, calls } = fakeApi({
      'GET /api/me/watches/topics': { items: [watch('0123456789abcdef', 'tariffs', { types: ['custom'] })], max: 20 },
      'POST /api/me/watches/topics/simulate': () => preview([]),
    });
    const { container } = render(wrap(<TopicWatches />, { api }));
    await screen.findByText('tariffs');
    expect(screen.getByText('custom')).toBeInTheDocument(); // a type this page does not name shows as sent
    typeInto(/^Topic/, 'ports');
    const field = createWrapper(container).findAllFormFields().find((f) => f.findLabel()?.getElement().textContent === 'Types (optional)')!;
    const select = field.findControl()!.findMultiselect()!;
    select.openDropdown();
    select.selectOptionByValue('gap');
    fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));
    await waitFor(() => expect(calls.find((c) => c.method === 'POST')?.body).toEqual({ topic: 'ports', types: ['gap'] }));
    fireEvent.click(screen.getByRole('button', { name: 'Stop watching tariffs' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(calls.filter((c) => c.method === 'DELETE')).toEqual([]);
  });

  it('drops a preview that lands after the form changed', async () => {
    const { api } = fakeApi({ 'GET /api/me/watches/topics': () => ({ items: [], max: 20 }) });
    let land: (p: ReturnType<typeof preview>) => void = () => undefined;
    vi.spyOn(api, 'simulateTopic').mockImplementation(() => new Promise((resolve) => (land = resolve as typeof land)));
    render(wrap(<TopicWatches />, { api }));
    typeInto(/^Topic/, 'port congestion');
    fireEvent.click(await screen.findByRole('button', { name: 'Preview matches' }));
    typeInto(/^Topic/, 'port strikes'); // code review a98dfa5b N6: the answer below is for the old words
    land(preview([{ id: 'signal/s1', type: 'signal', title: 'Port queues grow', summary: '', updated_at: '2026-12-15T00:00:00.000Z', similarity: 0.8 }]));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Preview matches' })).not.toHaveAttribute('aria-disabled', 'true'));
    expect(screen.queryByText('Port queues grow')).toBeNull();
    expect(screen.queryByText(/match.* for "port congestion"/)).toBeNull();
  });

  it('reports a failed removal and a failed load', async () => {
    const { api } = fakeApi({
      'GET /api/me/watches/topics': { items: [watch('0123456789abcdef', 'tariffs')], max: 20 },
      'DELETE /api/me/watches/topics/0123456789abcdef': () => {
        throw { status: 404, code: 'not_found', message: 'no such topic watch' };
      },
    });
    render(wrap(<TopicWatches />, { api }));
    await screen.findByText('tariffs');
    fireEvent.click(screen.getByRole('button', { name: 'Stop watching tariffs' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete' }));
    expect(await screen.findByText(/no such topic watch/)).toBeInTheDocument();
    const broken = fakeApi({});
    render(wrap(<TopicWatches />, { api: broken.api }));
    expect(await screen.findByText(/Your topics could not be loaded/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(broken.calls.filter((c) => c.path === '/api/me/watches/topics')).toHaveLength(2));
  });
});
