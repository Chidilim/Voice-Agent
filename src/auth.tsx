import { useEffect, useRef, useState, type ReactNode } from 'react';
import { request, invalidateRequests, setLoginContext } from './api';
import type { VoiceController } from './voice-controller';

export type User = { userId: string; role: 'driver' | 'manager'; loginId: string; expiresAt: number };
const CHANGE = 'warehouse-auth-change';
const TAB_ID = crypto.randomUUID();
function announce() {
  // Store only a random notification, never credentials or conversation content.
  try { localStorage.setItem(CHANGE, crypto.randomUUID()); } catch { /* BroadcastChannel remains available. */ }
  if (typeof BroadcastChannel !== 'undefined') { const channel = new BroadcastChannel(CHANGE); channel.postMessage({ source: TAB_ID }); channel.close(); }
}

export function SignInGate({ voice, children }: { voice: VoiceController; children: (user: User, logout: () => void) => ReactNode }) {
  const [user, setUser] = useState<User>();
  const [checking, setChecking] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [userId, setUserId] = useState('');
  const [password, setPassword] = useState('');
  const current = useRef<User | undefined>(undefined);
  const revision = useRef(0);
  const mounted = useRef(true);
  const clear = () => { invalidateRequests(); setLoginContext(); ++revision.current; voice.reset(); current.current = undefined; setUser(undefined); setPassword(''); };
  const refresh = async () => {
    const run = revision.current;
    try {
      const next = await request<User>('/api/auth/me');
      if (!mounted.current || run !== revision.current) return;
      if (current.current?.loginId !== next.loginId) voice.reset();
      setLoginContext(next.loginId); current.current = next; setUser(next); setError('');
    } catch {
      if (mounted.current && run === revision.current) clear();
    } finally { if (mounted.current) setChecking(false); }
  };
  useEffect(() => {
    mounted.current = true;
    void refresh();
    const changed = () => { clear(); void refresh(); };
    const lost = () => { clear(); setChecking(false); setError('Your session ended. Sign in to continue.'); };
    const storage = (event: StorageEvent) => { if (event.key === CHANGE) changed(); };
    const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(CHANGE) : undefined;
    if (channel) channel.onmessage = event => { if (event.data?.source !== TAB_ID) changed(); };
    const timer = setInterval(() => { if (current.current) void refresh(); }, 1000);
    window.addEventListener('storage', storage);
    window.addEventListener('warehouse-auth-lost', lost);
    const focused = () => { void refresh(); };
    window.addEventListener('focus', focused);
    return () => {
      mounted.current = false; ++revision.current; clearInterval(timer); channel?.close();
      window.removeEventListener('storage', storage); window.removeEventListener('warehouse-auth-lost', lost); window.removeEventListener('focus', focused);
    };
  }, [voice]);
  const logout = async () => {
    clear(); setBusy(true);
    try { await request('/api/auth/logout', {}); setError(''); }
    catch { setError('Could not confirm logout with the server. Retry Logout.'); }
    finally { if (mounted.current) { setBusy(false); announce(); } }
  };
  if (user) return children(user, () => { void logout(); });
  return <main className="login-page"><form className="login-card" onSubmit={async event => {
    event.preventDefault(); if (busy) return;
    clear(); setBusy(true); setError('');
    const run = revision.current;
    try {
      const next = await request<User>('/api/auth/login', { userId, password });
      if (!mounted.current || run !== revision.current) return;
      setLoginContext(next.loginId); current.current = next; setUser(next); announce();
    } catch (cause) { if (mounted.current && run === revision.current) setError(cause instanceof Error ? cause.message : 'Sign-in failed.'); }
    finally { if (mounted.current) { setPassword(''); setBusy(false); } }
  }}>
    <span className="eyebrow">FrUIT DISTRUBITION · LOCAL DEMO</span>
    <h1>Sign in to your warehouse</h1><p>Use your assigned ID and password. Your account determines access.</p>
    <label htmlFor="user-id">User ID</label><input id="user-id" autoComplete="username" value={userId} maxLength={100} onChange={event => setUserId(event.target.value)} required/>
    <label htmlFor="password">Password</label><input id="password" type="password" autoComplete="current-password" value={password} maxLength={1024} onChange={event => setPassword(event.target.value)} required/>
    {error && <div className="alert" role="alert">{error}{error.includes('Retry Logout') && <button type="button" onClick={() => void logout()}>Retry Logout</button>}</div>}
    <button className="start-button" type="submit" disabled={busy || checking}>{checking ? 'Checking sign-in…' : busy ? 'Please wait…' : 'Sign in'}</button>
    <p className="stock-caption">Drivers can check inventory and report pickups or drop-offs. Managers approve requests and can also ask for stored profit margins. Both can edit their questions; assistant answers are read-only.</p>
  </form></main>;
}
