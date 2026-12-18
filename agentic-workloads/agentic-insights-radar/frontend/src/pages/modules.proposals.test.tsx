// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// Readers propose sources; managers approve or reject them and can let proposals in without approval (CTR /sources).

import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Route, Routes, useNavigate } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import type { ProposalsState, Source } from '@/api/types';
import { module } from '@/test/data';
import { fakeApi, VIEWER, wrap } from '@/test/session';

import { ModulePage } from './ModulesPage';

const page = <Routes><Route path="/modules/:slug" element={<ModulePage />} /></Routes>;
const scout = (proposals?: ProposalsState) =>
  module({ slug: 'scout', name: 'Scout', template: 'scout', output_kind: undefined, grants: ['sources'], proposals });
const src = (id: string, more: Partial<Source> = {}): Source => ({
  id, module: 'scout', name: `Source ${id}`, type: 'rss', address: `https://${id}.example.com/feed`, enabled: true, ...more,
});

const routes = (items: Source[], proposals?: ProposalsState, more: Record<string, unknown> = {}) => ({
  'GET /api/modules/scout': scout(proposals),
  'GET /api/models': { items: [] },
  'GET /api/products': { items: [] },
  'GET /api/modules/scout/runs': { items: [], cursor: null },
  'GET /api/modules/scout/sources': { items },
  ...more,
});

const fill = (container: HTMLElement, name: string, address: string) => {
  const modal = createWrapper(container.ownerDocument.body).findModal()!;
  const fields = modal.findContent().findAllFormFields();
  const field = (label: string) => fields.find((f) => f.findLabel()?.getElement().textContent === label)!;
  field('Name').findControl()!.findInput()!.setInputValue(name);
  field('Address').findControl()!.findInput()!.setInputValue(address);
  return modal;
};

describe('proposing a source', () => {
  it('lets a viewer propose a source, which waits for approval', async () => {
    const proposed = src('p', { enabled: false, pending: true, name: 'Tariff feed', address: 'https://tariffs.example.com/feed' });
    const fake = fakeApi(routes([src('a', { address: undefined })], undefined, { 'POST /api/modules/scout/sources/proposals': proposed }));
    const { container } = render(wrap(page, { api: fake.api, path: '/modules/scout', me: VIEWER }));
    fireEvent.click(await screen.findByRole('button', { name: 'Propose a source' }, { timeout: 5000 }));
    expect(screen.getByText(/A module manager approves it before the module reads it/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add source' })).toBeNull();
    const modal = fill(container, 'Tariff feed', 'https://tariffs.example.com/feed');
    fireEvent.click(modal.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Propose')!.getElement());
    expect(await screen.findByText(/"Tariff feed" waits for a module manager to approve it/)).toBeInTheDocument();
    const call = fake.calls.find((c) => c.path === '/api/modules/scout/sources/proposals');
    // No instruction: a reader's text would reach the module as its manager's note (security review 517f84b0 #1).
    expect(call?.body).toEqual({ type: 'rss', name: 'Tariff feed', address: 'https://tariffs.example.com/feed' });
  });

  it('tells a viewer when the module adds proposals straight away', async () => {
    const added = src('p', { name: 'Tariff feed', pending: false });
    const fake = fakeApi(routes([], { auto_approve: true, paused: false }, { 'POST /api/modules/scout/sources/proposals': added }));
    const { container } = render(wrap(page, { api: fake.api, path: '/modules/scout', me: VIEWER }));
    fireEvent.click(await screen.findByRole('button', { name: 'Propose a source' }, { timeout: 5000 }));
    expect(screen.getByText('This module usually adds proposed sources straight away.')).toBeInTheDocument();
    const modal = fill(container, 'Tariff feed', 'https://tariffs.example.com/feed');
    fireEvent.click(modal.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Propose')!.getElement());
    expect(await screen.findByText('"Tariff feed" is added and is read from the next check.')).toBeInTheDocument();
  });

  it('says proposals wait once the module has taken as many as it takes', async () => {
    const paused = { auto_approve: true, paused: true };
    render(wrap(page, { api: fakeApi(routes([], paused)).api, path: '/modules/scout', me: VIEWER }));
    fireEvent.click(await screen.findByRole('button', { name: 'Propose a source' }, { timeout: 5000 }));
    // Code review ce635929 #5: the form no longer promises "straight away" past the module's share.
    expect(screen.getByText(/A module manager approves it before the module reads it/)).toBeInTheDocument();
    expect(screen.queryByText(/Paused:/)).toBeNull(); // the manager's note
  });

  it('shows a viewer their own waiting proposal without a switch', async () => {
    const mine = src('p', { enabled: false, pending: true, name: 'My feed' });
    render(wrap(page, { api: fakeApi(routes([mine])).api, path: '/modules/scout', me: VIEWER }));
    expect(await screen.findByText('My feed', {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByText('Waiting')).toBeInTheDocument();
    expect(screen.queryByRole('switch', { name: 'Read My feed' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Approve My feed' })).toBeNull();
  });
});

describe('deciding on proposals', () => {
  const waiting = src('p', { enabled: false, pending: true, name: 'Their feed', proposed_by: 'u-viewer' });

  it('shows a manager who proposed it, and approves it', async () => {
    const fake = fakeApi(routes([waiting, src('a')], undefined, {
      'POST /api/modules/scout/sources/p/decision': { ...waiting, enabled: true, pending: false },
    }));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    expect(await screen.findByText('Proposed by u-viewer', {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByText('1 waiting for approval')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Approve Their feed' }));
    expect(await screen.findByText('"Their feed" is approved and switched on.')).toBeInTheDocument();
    expect(fake.calls.find((c) => c.path === '/api/modules/scout/sources/p/decision')?.body).toEqual({ approve: true });
  });

  it('rejects a proposal', async () => {
    const fake = fakeApi(routes([waiting], undefined, { 'POST /api/modules/scout/sources/p/decision': { rejected: true } }));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Reject Their feed' }, { timeout: 5000 }));
    // It asks first, as Delete does, and nothing is sent before the answer.
    expect(await screen.findByText(/Reject "Their feed"\? The proposal is removed/)).toBeInTheDocument();
    expect(fake.calls.some((c) => c.path === '/api/modules/scout/sources/p/decision')).toBe(false);
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Reject')!.getElement());
    expect(await screen.findByText('"Their feed" is rejected and removed.')).toBeInTheDocument();
    expect(fake.calls.find((c) => c.path === '/api/modules/scout/sources/p/decision')?.body).toEqual({ approve: false });
  });

  it('closes a failed Reject and shows the list as it now is', async () => {
    const conflict = Object.assign(new Error('this source is not waiting for approval'), { status: 409, code: 'conflict' });
    const fake = fakeApi(routes([waiting], undefined, {
      'POST /api/modules/scout/sources/p/decision': () => { throw conflict; },
    }));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Reject Their feed' }, { timeout: 5000 }));
    const dialog = createWrapper(document.body).findModal()!;
    const lists = () => fake.calls.filter((c) => c.method === 'GET' && c.path === '/api/modules/scout/sources').length;
    const before = lists();
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Reject')!.getElement());
    expect(await screen.findByText(/this source is not waiting for approval/)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/Reject "Their feed"\?/)).toBeNull());
    await waitFor(() => expect(lists()).toBeGreaterThan(before));
  });

  it('shows the server message when a decision fails', async () => {
    const conflict = Object.assign(new Error('this source is not waiting for approval'), { status: 409, code: 'conflict' });
    const fake = fakeApi(routes([waiting], undefined, {
      'POST /api/modules/scout/sources/p/decision': () => { throw conflict; },
    }));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Approve Their feed' }, { timeout: 5000 }));
    expect(await screen.findByText(/this source is not waiting for approval/)).toBeInTheDocument();
  });

  it('switches adding proposals without approval on and off', async () => {
    let on = false;
    const fake = fakeApi(routes([], undefined, {
      'PUT /api/modules/scout/sources/auto-approve': (body: unknown) => {
        on = (body as { on: boolean }).on;
        return { auto_approve: on, paused: false };
      },
    }));
    const { container } = render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    await screen.findByRole('button', { name: 'Add source' }, { timeout: 5000 });
    const toggle = () => createWrapper(container).findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Add proposed sources without approval'))!;
    expect(toggle().findNativeInput().getElement().checked).toBe(false);
    toggle().findNativeInput().click();
    await waitFor(() => expect(toggle().findNativeInput().getElement().checked).toBe(true));
    expect(on).toBe(true);
    toggle().findNativeInput().click();
    await waitFor(() => expect(toggle().findNativeInput().getElement().checked).toBe(false));
    expect(on).toBe(false);
  });

  it('shows the proposer by email, and a cancelled Reject sends nothing', async () => {
    const fake = fakeApi(routes([{ ...waiting, proposer_email: 'ana@example.com' }]));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    expect(await screen.findByText('Proposed by ana@example.com', {}, { timeout: 5000 })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Reject Their feed' }));
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Cancel')!.getElement());
    await waitFor(() => expect(screen.queryByText(/Reject "Their feed"\?/)).toBeNull());
    expect(fake.calls.some((c) => c.path.endsWith('/decision'))).toBe(false);
  });

  it('shows each module its own switch after moving between modules', async () => {
    const other = module({ slug: 'desk', name: 'Desk', template: 'scout', output_kind: undefined, grants: ['sources'] });
    const fake = fakeApi({
      ...routes([]),
      'GET /api/modules/desk': other,
      'GET /api/modules/desk/runs': { items: [], cursor: null },
      'GET /api/modules/desk/sources': { items: [] },
      'PUT /api/modules/scout/sources/auto-approve': { auto_approve: true, paused: false },
    });
    const Go = () => {
      const navigate = useNavigate();
      return <button onClick={() => navigate('/modules/desk')}>go to desk</button>;
    };
    const ui = <><Go />{page}</>;
    const { container } = render(wrap(ui, { api: fake.api, path: '/modules/scout' }));
    await screen.findByRole('button', { name: 'Add source' }, { timeout: 5000 });
    const toggle = () => createWrapper(container).findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Add proposed sources without approval'))!;
    toggle().findNativeInput().click();
    await waitFor(() => expect(toggle().findNativeInput().getElement().checked).toBe(true));
    fireEvent.click(screen.getByRole('button', { name: 'go to desk' }));
    await waitFor(() => expect(fake.calls.some((c) => c.path === '/api/modules/desk/sources')).toBe(true));
    await waitFor(() => expect(toggle().findNativeInput().getElement().checked).toBe(false));
  });

  it('tells a manager when the switch is on but paused', async () => {
    const fake = fakeApi(routes([], { auto_approve: true, paused: true }, {
      'PUT /api/modules/scout/sources/auto-approve': { auto_approve: false, paused: false },
    }));
    const { container } = render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    expect(await screen.findByText(/Paused: 50 sources were added without approval. New proposals wait until you delete some./, {}, { timeout: 5000 })).toBeInTheDocument();
    createWrapper(container).findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Add proposed sources without approval'))!
      .findNativeInput().click();
    await waitFor(() => expect(screen.queryByText(/Paused:/)).toBeNull());
  });

  it('clears Paused after deleting a source auto-approval added', async () => {
    // Code review 6615dcd7 #6: deleting one frees a place, and the note went stale until a reload.
    let paused = true;
    const added = src('a', { name: 'Auto feed', proposed_by: 'u-viewer', auto_approved: true });
    const fake = fakeApi({
      ...routes([added]),
      'GET /api/modules/scout': () => scout({ auto_approve: true, paused }),
      'DELETE /api/modules/scout/sources/a': () => { paused = false; return {}; },
    });
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    expect(await screen.findByText(/Paused: 50 sources/, {}, { timeout: 5000 })).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: 'Delete Auto feed' }, { timeout: 5000 }));
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Delete')!.getElement());
    await waitFor(() => expect(screen.queryByText(/Paused:/)).toBeNull());
  });

  it('keeps the page and its notice when the re-read after a delete fails', async () => {
    let deleted = false;
    const added = src('a', { name: 'Auto feed', proposed_by: 'u-viewer', auto_approved: true });
    const fake = fakeApi({
      ...routes([added]),
      'GET /api/modules/scout': () => {
        if (deleted) throw Object.assign(new Error('network down'), { status: 503 });
        return scout({ auto_approve: true, paused: true });
      },
      'DELETE /api/modules/scout/sources/a': () => { deleted = true; return {}; },
    });
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    expect(await screen.findByText(/Paused: 50 sources/, {}, { timeout: 5000 })).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: 'Delete Auto feed' }, { timeout: 5000 }));
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Delete')!.getElement());
    await waitFor(() => expect(fake.calls.filter((c) => c.method === 'GET' && c.path === '/api/modules/scout').length).toBeGreaterThan(1));
    // The note stays as it was until a reload, and the failed re-read shows no error of its own.
    expect(screen.getByText(/Paused: 50 sources/)).toBeInTheDocument();
    expect(screen.queryByText(/network down/)).toBeNull();
  });

  it('keeps Paused after deleting a source a manager added', async () => {
    const fake = fakeApi({
      ...routes([src('m', { name: 'Desk feed' })], { auto_approve: true, paused: true }),
      'DELETE /api/modules/scout/sources/m': {},
    });
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    expect(await screen.findByText(/Paused: 50 sources/, {}, { timeout: 5000 })).toBeInTheDocument();
    const reads = () => fake.calls.filter((c) => c.method === 'GET' && c.path === '/api/modules/scout').length;
    const before = reads();
    fireEvent.click(await screen.findByRole('button', { name: 'Delete Desk feed' }, { timeout: 5000 }));
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Delete')!.getElement());
    await waitFor(() => expect(fake.calls.some((c) => c.method === 'DELETE')).toBe(true));
    expect(reads()).toBe(before); // nothing freed, nothing to re-read
    expect(screen.getByText(/Paused: 50 sources/)).toBeInTheDocument();
  });

  it('rejects every proposal waiting from one person at once', async () => {
    // Security review 6615dcd7 #1: a few readers could fill the waiting places, one Reject at a time to clear.
    const mine = (id: string) => src(id, { enabled: false, pending: true, name: `Junk ${id}`, proposed_by: 'u-x', proposer_email: 'x@example.com' });
    const other = src('o', { enabled: false, pending: true, name: 'Fine feed', proposed_by: 'u-y' });
    const fake = fakeApi(routes([mine('1'), mine('2'), other], undefined, {
      'POST /api/modules/scout/sources/proposals/reject': { rejected: 2 },
    }));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    const buttons = await screen.findAllByRole('button', { name: 'Reject all from x@example.com' }, { timeout: 5000 });
    expect(buttons).toHaveLength(2); // one per waiting row of that person
    expect(screen.queryByRole('button', { name: 'Reject all from u-y' })).toBeNull(); // one proposal: plain Reject
    fireEvent.click(buttons[0]!);
    expect(await screen.findByText(/Reject all 2 proposals waiting from x@example.com\?/)).toBeInTheDocument();
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Reject all')!.getElement());
    expect(await screen.findByText('2 proposals are rejected and removed.')).toBeInTheDocument();
    expect(fake.calls.find((c) => c.path === '/api/modules/scout/sources/proposals/reject')?.body).toEqual({ proposed_by: 'u-x' });
  });

  it('says how many went when another manager decided some first', async () => {
    const mine = (id: string) => src(id, { enabled: false, pending: true, name: `Junk ${id}`, proposed_by: 'u-x' });
    const fake = fakeApi(routes([mine('1'), mine('2')], undefined, {
      'POST /api/modules/scout/sources/proposals/reject': { rejected: 1 },
    }));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    fireEvent.click((await screen.findAllByRole('button', { name: 'Reject all from u-x' }, { timeout: 5000 }))[0]!);
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Reject all')!.getElement());
    expect(await screen.findByText('1 proposal is rejected and removed.')).toBeInTheDocument();
  });

  it('closes a failed Reject all and reloads the list', async () => {
    const mine = (id: string) => src(id, { enabled: false, pending: true, name: `Junk ${id}`, proposed_by: 'u-x' });
    const fake = fakeApi(routes([mine('1'), mine('2')], undefined, {
      'POST /api/modules/scout/sources/proposals/reject': () => { throw Object.assign(new Error('module not found'), { status: 404 }); },
    }));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    fireEvent.click((await screen.findAllByRole('button', { name: 'Reject all from u-x' }, { timeout: 5000 }))[0]!);
    const lists = () => fake.calls.filter((c) => c.method === 'GET' && c.path === '/api/modules/scout/sources').length;
    const before = lists();
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Reject all')!.getElement());
    expect(await screen.findByText(/module not found/)).toBeInTheDocument();
    await waitFor(() => expect(lists()).toBeGreaterThan(before));
    await waitFor(() => expect(screen.queryByText(/Reject all 2 proposals/)).toBeNull());
  });

  it('rejects nothing when Reject all is cancelled', async () => {
    const mine = (id: string) => src(id, { enabled: false, pending: true, name: `Junk ${id}`, proposed_by: 'u-x' });
    const fake = fakeApi(routes([mine('1'), mine('2')]));
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    fireEvent.click((await screen.findAllByRole('button', { name: 'Reject all from u-x' }, { timeout: 5000 }))[0]!);
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Cancel')!.getElement());
    await waitFor(() => expect(screen.queryByText(/Reject all 2 proposals/)).toBeNull());
    expect(fake.calls.some((c) => c.path === '/api/modules/scout/sources/proposals/reject')).toBe(false);
    expect(screen.getByRole('button', { name: 'Approve Junk 1' })).not.toBeDisabled();
  });

  it('holds the rows\' own Approve and Reject while Reject all runs', async () => {
    // Code review 71cddecc nit 2: a row could be approved while the bulk call was about to reject it.
    const mine = (id: string) => src(id, { enabled: false, pending: true, name: `Junk ${id}`, proposed_by: 'u-x' });
    let release: (v: { rejected: number }) => void = () => {};
    const fake = fakeApi(routes([mine('1'), mine('2')]));
    fake.api.rejectProposalsFrom = () => new Promise((r) => { release = r; });
    render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    fireEvent.click((await screen.findAllByRole('button', { name: 'Reject all from u-x' }, { timeout: 5000 }))[0]!);
    const dialog = createWrapper(document.body).findModal()!;
    fireEvent.click(dialog.findFooter()!.findAllButtons().find((b) => b.getElement().textContent === 'Reject all')!.getElement());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Approve Junk 1' })).toBeDisabled());
    release({ rejected: 2 });
    expect(await screen.findByText('2 proposals are rejected and removed.')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Approve Junk 1' })).not.toBeDisabled());
  });

  it('keeps the switch where it was when the change fails', async () => {
    const fake = fakeApi(routes([], { auto_approve: true, paused: false }, {
      'PUT /api/modules/scout/sources/auto-approve': () => { throw Object.assign(new Error('module changed'), { status: 409 }); },
    }));
    const { container } = render(wrap(page, { api: fake.api, path: '/modules/scout' }));
    await screen.findByRole('button', { name: 'Add source' }, { timeout: 5000 });
    const toggle = createWrapper(container).findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Add proposed sources without approval'))!;
    expect(toggle.findNativeInput().getElement().checked).toBe(true);
    toggle.findNativeInput().click();
    expect(await screen.findByText(/module changed/)).toBeInTheDocument();
    expect(toggle.findNativeInput().getElement().checked).toBe(true);
  });
});
