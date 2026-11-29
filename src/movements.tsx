import { useEffect, useRef, useState } from 'react';
import { request } from './api';
import type { User } from './auth';
import type { Inventory } from '../shared/contracts';

export type Movement = {
  id: string; driverId: string; kind: 'pickup' | 'dropoff'; fruit: string; quantity: number;
  status: 'pending' | 'approved' | 'rejected' | 'cancelled'; createdAt: string;
  decidedAt: string | null; decidedBy: string | null; reason: string | null;
  availableStock: number; insufficientStock: boolean; stockBefore: number | null; stockAfter: number | null;
};
type Snapshot = { type: 'movements'; requests: Movement[]; inventory: Inventory };

export function MovementPanel({ user, onInventory }: { user: User; onInventory: (stock: Inventory) => void }) {
  const [items, setItems] = useState<Movement[]>([]);
  const [connection, setConnection] = useState<'connecting' | 'live' | 'reconnecting'>('connecting');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState<string>();
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const inventoryHandler = useRef(onInventory);
  inventoryHandler.current = onInventory;
  const lifetime = useRef(0);
  const socketRef = useRef<WebSocket | undefined>(undefined);
  const manager = user.role === 'manager';
  useEffect(() => {
    const run = ++lifetime.current;
    let socket: WebSocket | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let lastMessage = Date.now();
    const live = () => run === lifetime.current;
    const connect = () => {
      if (!live()) return;
      lastMessage = Date.now();
      socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/movements/live?login_id=${encodeURIComponent(user.loginId)}`);
      socketRef.current = socket;
      socket.onmessage = event => {
        if (!live()) return;
        lastMessage = Date.now();
        try {
          const data = JSON.parse(event.data);
          if (data.type === 'auth_expired') { window.dispatchEvent(new Event('warehouse-auth-lost')); return; }
          if (data.type === 'movements') {
            const snapshot = data as Snapshot;
            setItems(snapshot.requests); inventoryHandler.current(snapshot.inventory); setConnection('live');
          } else if (data.type === 'error') { setError(data.message); setConnection('reconnecting'); socket?.close(); }
        } catch { setError('Could not read live requests. Reconnecting.'); socket?.close(); }
      };
      socket.onerror = () => { if (live()) { setConnection('reconnecting'); socket?.close(); } };
      socket.onclose = () => {
        if (live()) { setConnection('reconnecting'); retry = setTimeout(connect, 1000); }
      };
    };
    connect();
    const watchdog = setInterval(() => {
      if (Date.now() - lastMessage > 5000) { setConnection('reconnecting'); socket?.close(); }
    }, 2000);
    return () => { ++lifetime.current; clearTimeout(retry); clearInterval(watchdog); socket?.close(); socketRef.current = undefined; };
  }, [user.loginId]);

  const act = async (item: Movement, action: 'approve' | 'reject' | 'cancel') => {
    if (connection !== 'live' || busy) return;
    const run = lifetime.current;
    setBusy(item.id); setError('');
    try {
      await request(`/api/movements/${item.id}/${action === 'cancel' ? 'cancel' : 'decision'}`,
        action === 'cancel' ? {} : { decision: action, reason: reasons[item.id]?.trim() ?? '' });
      // The committed result is pushed to all authorized browsers by the server.
    } catch (cause) {
      if (run === lifetime.current) {
        setError(cause instanceof Error ? cause.message : 'Could not confirm the decision. Check the request status before retrying.');
        setConnection('reconnecting'); socketRef.current?.close(); // Refresh after conflicts or unknown delivery.
      }
    } finally { if (run === lifetime.current) setBusy(undefined); }
  };
  const pending = items.filter(item => item.status === 'pending');
  const history = items.filter(item => item.status !== 'pending');
  const card = (item: Movement) => <article className={`movement-card ${item.status}`} key={item.id} aria-label={`${item.kind === 'pickup' ? 'Pickup' : 'Drop-off'} ${item.quantity} ${item.fruit}`}>
    <div className="movement-title"><h3>{item.kind === 'pickup' ? 'Pickup' : 'Drop-off'} · {item.quantity.toLocaleString()} {item.fruit}</h3><span className={`movement-status ${item.status}`}>{item.status}</span></div>
    <p className="movement-meta">{manager ? `${item.driverId} · ` : ''}{new Date(item.createdAt).toLocaleString()} · Request {item.id.slice(0, 8)}</p>
    {item.status === 'pending' ? <>
      <p>{item.kind === 'pickup' ? 'Subtracts' : 'Adds'} {item.quantity.toLocaleString()} individual fruits only after approval. Current stock: {item.availableStock.toLocaleString()}.</p>
      {item.insufficientStock && <p className="shortage" role="status">Insufficient stock — approval blocked. Requested {item.quantity}; available {item.availableStock}.</p>}
      {manager ? <div className="movement-actions">
        <label>Decision note (optional)<input aria-label={`Decision note for ${item.id.slice(0, 8)}`} maxLength={300} value={reasons[item.id] ?? ''} onChange={event => setReasons(prior => ({ ...prior, [item.id]: event.target.value }))}/></label>
        <div><button className="primary small" disabled={connection !== 'live' || Boolean(busy) || item.insufficientStock} onClick={() => void act(item, 'approve')}>{busy === item.id ? 'Saving…' : 'Approve'}</button><button className="secondary" disabled={connection !== 'live' || Boolean(busy)} onClick={() => void act(item, 'reject')}>Reject</button></div>
      </div> : <button className="text-button" disabled={connection !== 'live' || Boolean(busy)} onClick={() => void act(item, 'cancel')}>{busy === item.id ? 'Cancelling…' : 'Cancel pending request'}</button>}
    </> : <>
      <p>{item.status === 'approved' ? `Stock updated: ${item.stockBefore} → ${item.stockAfter} ${item.fruit}.` : 'Stock unchanged.'}{item.decidedBy ? ` Decision by ${item.decidedBy}.` : ''}</p>
      {item.reason && <p>{item.reason}</p>}
    </>}
  </article>;
  return <section className="movements-panel" aria-labelledby="movements-title">
    <div className="section-heading"><h2 id="movements-title">{manager ? 'Pickup & drop-off approvals' : 'Your pickup & drop-off requests'} <span>{pending.length} pending</span></h2><span className={`status-pill ${connection === 'live' ? 'live' : ''}`} role="status">{connection === 'live' ? 'Live updates' : connection === 'connecting' ? 'Connecting live updates…' : 'Reconnecting — decisions disabled'}</span></div>
    <p className="stock-caption">{manager ? 'Review the fruit, quantity and driver before deciding. Stock is checked again when you approve. This queue works while a driver is using voice.' : 'Report a pickup or drop-off by voice, then confirm the fruit and quantity. Wait for manager approval before proceeding. You can cancel a pending request here.'}</p>
    {error && <div className="alert" role="alert">{error}</div>}
    <div aria-live="polite" aria-relevant="additions text" className="movement-list">{pending.map(card)}{connection === 'live' && !pending.length && <p className="movement-empty">No pending requests.</p>}</div>
    {history.length > 0 && <p className="movement-decision" role="status">Latest decision: {history[0].kind === 'pickup' ? 'Pickup' : 'Drop-off'} of {history[0].quantity} {history[0].fruit} — <strong>{history[0].status}</strong>. {history[0].status === 'approved' ? `Stock updated to ${history[0].stockAfter}.` : 'Stock unchanged.'}</p>}
    {history.length > 0 && <details className="movement-history"><summary>Recent decisions ({history.length})</summary><div className="movement-list">{history.map(card)}</div></details>}
    <p className="stock-caption">Editing a question does not change a submitted request. Cancel a pending request before reporting a replacement. Approved stock changes cannot be undone by editing text.</p>
  </section>;
}
