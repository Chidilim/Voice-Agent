// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App } from '../src/App';
import { VoiceController } from '../src/voice-controller';

const driver = { userId: 'driver001', role: 'driver', loginId: 'driver-login', expiresAt: Date.now()/1000 + 3600 };
const manager = { userId: 'manager001', role: 'manager', loginId: 'manager-login', expiresAt: Date.now()/1000 + 3600 };
const stock = { company: 'FrUIT DISTRUBITION', unit: 'individual fruits', demo: true, checkedAt: new Date().toISOString(), items: [{ fruit: 'apples', quantity: 120 }] };
function setup(initial?: typeof driver) {
  let user = initial;
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url === '/api/auth/login') { const body = JSON.parse(options?.body as string); user = body.userId === 'manager001' ? manager : driver; }
    if (url === '/api/auth/logout') { user = undefined; return Response.json({ ok: true }); }
    if (url.startsWith('/api/auth/')) return user ? Response.json(user) : Response.json({ error: 'Sign in' }, { status: 401 });
    return Response.json(url.includes('health') ? { voiceConfigured: true } : stock);
  });
  vi.stubGlobal('fetch', fetch);
  const voice = new VoiceController({ getMedia: vi.fn(), createSession: vi.fn(), createConnection: vi.fn() });
  const reset = vi.spyOn(voice, 'reset');
  render(<App voice={voice}/>);
  return { fetch, reset, switchUser: (next?: typeof driver) => { user = next; } };
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
it('does not load or display inventory before sign-in; shows the verified role and logs out', async () => {
  const f = setup();
  const button = await screen.findByRole('button', { name: 'Sign in' });
  expect(f.fetch.mock.calls.some(([url]) => url.includes('/inventory'))).toBe(false);
  expect(screen.queryByText('120')).toBeNull();
  fireEvent.change(screen.getByLabelText('User ID'), { target: { value: 'manager001' } });
  fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'manager123' } });
  fireEvent.click(button);
  await screen.findAllByText('manager001');
  expect(screen.getAllByText('Manager')).toBeTruthy();
  await screen.findByText('120');
  fireEvent.click(screen.getByRole('button', { name: 'Logout' }));
  await screen.findByRole('button', { name: 'Sign in' });
  expect(screen.queryByText('120')).toBeNull();
  expect(screen.queryAllByText('manager001')).toHaveLength(0);
  expect(f.reset).toHaveBeenCalled();
});
it('clears the old workspace when another tab switches accounts or signs out', async () => {
  const f = setup(manager);
  await screen.findAllByText('manager001');
  f.switchUser(driver);
  act(() => window.dispatchEvent(new StorageEvent('storage', { key: 'warehouse-auth-change', newValue: 'changed' })));
  expect(screen.queryAllByText('manager001')).toHaveLength(0);
  await screen.findAllByText('driver001');
  f.switchUser();
  act(() => window.dispatchEvent(new Event('warehouse-auth-lost')));
  await waitFor(() => expect(screen.queryAllByText('driver001')).toHaveLength(0));
  expect(screen.queryByText('120')).toBeNull();
});

it('ignores its own account-change broadcast so protected requests retain the login context', async () => {
  const channels: Channel[] = [];
  class Channel {
    onmessage?: (event: { data: unknown }) => void;
    constructor(_name: string) { channels.push(this); }
    postMessage(data: unknown) { for (const other of channels) if (other !== this) other.onmessage?.({ data }); }
    close() { const at = channels.indexOf(this); if (at >= 0) channels.splice(at, 1); }
  }
  vi.stubGlobal('BroadcastChannel', Channel);
  const f = setup();
  await screen.findByRole('button', { name: 'Sign in' });
  fireEvent.change(screen.getByLabelText('User ID'), { target: { value: 'driver001' } });
  fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'driver123' } });
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
  await screen.findByText('120');
  const stockCalls = f.fetch.mock.calls.filter(([url]) => url.includes('/inventory'));
  expect(stockCalls.length).toBeGreaterThan(0);
  for (const [, options] of stockCalls) expect((options?.headers as Record<string, string>)['X-Warehouse-Login']).toBe(driver.loginId);
  expect(screen.queryByText('Your session ended. Sign in to continue.')).toBeNull();
});
