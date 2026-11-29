// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MovementPanel, type Movement } from '../src/movements';

class FakeSocket {
  static instances: FakeSocket[] = [];
  onmessage?: (event: { data: string }) => void;
  onclose?: () => void;
  onerror?: () => void;
  close = vi.fn(() => { this.onclose?.(); });
  constructor(readonly url: string) { FakeSocket.instances.push(this); }
  push(data: unknown) { this.onmessage?.({ data: JSON.stringify(data) }); }
}
const inventory = { company: 'FrUIT DISTRUBITION', unit: 'individual fruits', demo: true, checkedAt: new Date().toISOString(), items: [{ fruit: 'apples', quantity: 120 }] };
const pending: Movement = { id: 'request-one', driverId: 'driver001', kind: 'pickup', fruit: 'apples', quantity: 10, status: 'pending', createdAt: new Date().toISOString(), decidedAt: null, decidedBy: null, reason: null, stockBefore: null, stockAfter: null, availableStock: 120, insufficientStock: false };
function setup(role: 'driver' | 'manager') {
  FakeSocket.instances = [];
  vi.stubGlobal('WebSocket', FakeSocket);
  const fetch = vi.fn().mockResolvedValue(Response.json({ ok: true }));
  vi.stubGlobal('fetch', fetch);
  const onInventory = vi.fn();
  const result = render(<MovementPanel user={{ userId: role+'001', role, loginId: 'login', expiresAt: Date.now()/1000 + 1000 }} onInventory={onInventory}/>);
  const socket = FakeSocket.instances[0];
  const push = (requests: Movement[]) => act(() => socket.push({ type: 'movements', requests, inventory }));
  return { ...result, fetch, socket, push, onInventory };
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); });
it('blocks manager approval for a shortage but allows explicit rejection with a note', async () => {
  const f = setup('manager');
  f.push([{ ...pending, quantity: 121, insufficientStock: true }]);
  expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Approve' }).disabled).toBe(true);
  expect(screen.getByText(/Insufficient stock — approval blocked/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText(/Decision note/), { target: { value: 'Not enough stock today' } });
  fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
  await waitFor(() => expect(f.fetch).toHaveBeenCalledOnce());
  expect(f.fetch.mock.calls[0][0]).toBe('/api/movements/request-one/decision');
  expect(JSON.parse(f.fetch.mock.calls[0][1].body)).toEqual({ decision: 'reject', reason: 'Not enough stock today' });
});
it('shows a driver the live approval and updated stock without manager controls', () => {
  const f = setup('driver'); f.push([pending]);
  expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Reject' })).toBeNull();
  expect(screen.getByRole('button', { name: 'Cancel pending request' })).toBeTruthy();
  f.push([{ ...pending, status: 'approved', decidedBy: 'manager001', stockBefore: 120, stockAfter: 110 }]);
  expect(screen.getByText(/Latest decision:/).textContent).toContain('approved');
  expect(screen.queryByRole('button', { name: 'Cancel pending request' })).toBeNull();
  expect(f.onInventory).toHaveBeenCalledWith(inventory);
});
it('disables decisions on disconnect and discards messages after account teardown', () => {
  const f = setup('manager'); f.push([pending]);
  act(() => f.socket.onclose?.());
  expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Approve' }).disabled).toBe(true);
  const calls = f.onInventory.mock.calls.length;
  f.unmount();
  f.socket.push({ type: 'movements', requests: [], inventory });
  expect(f.onInventory).toHaveBeenCalledTimes(calls);
  expect(f.socket.close).toHaveBeenCalled();
});
it('reconnects and requests a fresh snapshot after an approval conflict', async () => {
  const f = setup('manager'); f.push([pending]);
  f.fetch.mockResolvedValueOnce(Response.json({ error: 'Insufficient stock at approval time.' }, { status: 409 }));
  fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
  await screen.findByText('Insufficient stock at approval time.');
  expect(f.socket.close).toHaveBeenCalled();
  expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Approve' }).disabled).toBe(true);
});
