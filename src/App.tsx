import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { VoiceController } from './voice-controller';
import { request } from './api';
import { SignInGate, type User } from './auth';
import type { Inventory, SessionInfo } from '../shared/contracts';
import { MovementPanel } from './movements';
import { createRealtimeConnection } from './realtime';

const controller = new VoiceController({
  getMedia: () => {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('Microphone access requires a supported browser on localhost. Open this app in Chrome or Edge.');
    return navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
  },
  createSession: signal => request<SessionInfo>('/api/sessions', {}, signal),
  createConnection: createRealtimeConnection,
});

function Mic({ off = false }: { off?: boolean }) {
  return <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3M8 22h8"/>{off && <path d="M3 3l18 18"/>}</svg>;
}
function Fruit({ kind }: { kind: string }) {
  return <div className={`fruit-art ${kind}`} aria-hidden="true">{kind === 'apples' ? '🍎' : kind === 'bananas' ? '🍌' : '✳'}</div>;
}
const time = (value: string) => new Date(value).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

export function App({ voice = controller }: { voice?: VoiceController }) {
  return <SignInGate voice={voice}>{(user, logout) => <Workspace key={user.loginId} voice={voice} user={user} logout={logout}/>}</SignInGate>;
}

function Workspace({ voice, user, logout }: { voice: VoiceController; user: User; logout: () => void }) {
  const state = useSyncExternalStore(voice.subscribe, voice.getSnapshot);
  const [inventory, setInventory] = useState<Inventory>();
  const [inventoryError, setInventoryError] = useState('');
  const [health, setHealth] = useState<{ voiceConfigured: boolean }>();
  const [draft, setDraft] = useState('');
  const bottom = useRef<HTMLDivElement>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const active = state.status === 'connected';
  const busy = state.status === 'connecting' || state.status === 'ending';
  const loadInventory = async () => {
    try { const result = await request<Inventory>('/api/inventory/query', { fruit: 'all' }); if (mounted.current) { setInventory(result); setInventoryError(''); } }
    catch (error) { if (!mounted.current) return; setInventory(undefined); setInventoryError(error instanceof Error ? error.message : 'Inventory unavailable.'); }
  };
  useEffect(() => {
    void loadInventory();
    request<{ voiceConfigured: boolean }>('/api/health').then(setHealth).catch(() => setInventoryError('Cannot reach the local server. Restart it and refresh this page.'));
  }, []);
  useEffect(() => {
    if (!state.lastLookup) return;
    const latest = state.lastLookup;
    setInventory(prior => prior && prior.checkedAt > latest.checkedAt ? prior : prior ? { ...prior, checkedAt: latest.checkedAt, items: prior.items.map(item => latest.items.find(value => value.fruit === item.fruit) ?? item) } : latest);
  }, [state.lastLookup]);
  useEffect(() => { const panel = bottom.current?.parentElement; if (state.messages.length && !state.editing && panel) panel.scrollTop = panel.scrollHeight; }, [state.messages, state.editing]);
  useEffect(() => {
    const beforeUnload = (event: BeforeUnloadEvent) => {
      const snapshot = voice.getSnapshot();
      if (snapshot.pendingSaves > 0 || ['connected', 'connecting'].includes(snapshot.status)) { event.preventDefault(); event.returnValue = ''; }
    };
    window.addEventListener('pagehide', voice.leave);
    window.addEventListener('beforeunload', beforeUnload);
    return () => { window.removeEventListener('pagehide', voice.leave); window.removeEventListener('beforeunload', beforeUnload); };
  }, [voice]);
  const label = state.editing ? 'Microphone paused for editing' : active ? state.muted ? 'Microphone muted' : state.activity === 'speaking' ? 'Assistant speaking' : state.activity === 'thinking' ? 'Checking your question' : 'Listening to you' : state.status === 'connecting' ? 'Connecting your headset' : state.status === 'ending' ? 'Saving your conversation' : state.status === 'ended' ? 'Session ended' : 'Ready when you are';
  return <div className="app-shell">
    <aside className="sidebar">
      <a className="brand" href="/" aria-label="FrUIT DISTRUBITION home"><span className="brand-icon">f<span>•</span></span><span>FrUIT<span className="brand-small">DISTRUBITION</span></span></a>
      <div className="workspace-label">WAREHOUSE WORKSPACE</div>
      <div className="nav-item"><Mic/><span>Voice inventory</span><span className="nav-dot"/></div>
      <div className="sidebar-note"><span className="tiny-dot"/> LOCAL DEMO<p>One warehouse.<br/>Three fruits.<br/>Just ask.</p><span className="sidebar-note-small">Built for the people<br/>who keep things moving.</span></div>
      <div className="staff"><span className="staff-avatar">FD</span><span>{user.userId}<small>{user.role === 'manager' ? 'Manager' : 'Driver'}</small></span></div>
    </aside>
    <div className="workspace">
      <header className="topbar"><span>Warehouse <span className="slash">/</span> <strong>Voice inventory</strong></span><div className="account-actions"><span className="verified-user">{user.userId}<small>{user.role === 'manager' ? 'Manager' : 'Driver'}</small></span><span className="demo-badge"><span/>Sample data</span><button className="text-button" onClick={logout}>Logout</button></div></header>
      <main>
        <div className="heading"><div><div className="eyebrow">YOUR INVENTORY, IN CONVERSATION</div><h1>A stock check. Just a word away.</h1><p>{user.role === 'manager' ? 'Check inventory and margins, and approve driver requests below.' : 'Check inventory or report a pickup or drop-off for manager approval.'}</p></div><div className="headset-tag"><Mic/> Headset recommended</div></div>
        <section aria-labelledby="stock-title" className="stock-section">
          <div className="section-heading"><h2 id="stock-title">On the warehouse floor <span>3 fruits</span></h2><button className="text-button" onClick={() => void loadInventory()}>Refresh stock <span aria-hidden="true">↻</span></button></div>
          {inventoryError && <div className="alert" role="alert">{inventoryError}</div>}
          <div className="stock-grid">{['apples', 'bananas', 'durians'].map((fruit, index) => {
            const item = inventory?.items.find(item => item.fruit === fruit);
            return <article className="stock-card" key={fruit}><div><span className="stock-code">FRUIT / 0{index + 1}</span><h3>{fruit}</h3><div className="stock-number">{item ? item.quantity.toLocaleString() : '—'}<span>individual fruits</span></div></div><Fruit kind={fruit}/><div className="stock-foot"><span><i/> {item ? 'Available in demo' : 'Awaiting stock data'}</span><span>Manager-approved changes</span></div></article>;
          })}</div>
          <p className="stock-caption">Sample counts · All counted stock is considered available. Reserved and damaged stock are not deducted.</p>
        </section>
        <MovementPanel user={user} onInventory={setInventory}/>
        <div className="conversation-grid">
          <section className="voice-panel" aria-labelledby="voice-title">
            <div className="panel-heading"><div><span className="eyebrow">LET’S TALK STOCK</span><h2 id="voice-title">Your warehouse assistant</h2></div><span className={`status-pill ${active ? 'live' : ''}`}><i/>{active ? 'Live' : busy ? 'Connecting' : 'Standby'}</span></div>
            <div className={`voice-visual ${active && !state.muted && !state.editing ? 'is-active' : ''}`}><div className="orbit orbit-one"/><div className="orbit orbit-two"/><div className="mic-core"><Mic off={state.muted}/></div><div className="wave-bars">{Array.from({ length: 23 }, (_, index) => <i key={index} style={{ '--i': index, height: `${8 + ((index * 17) % 31)}px` } as React.CSSProperties}/>)}</div></div>
            <h3 className="voice-state" aria-live="polite">{label}</h3><p className="voice-help">{active ? 'Speak naturally. You can interrupt at any time.' : 'Start a session and ask a question in English.'}</p>
            <div className="voice-controls">{active || busy ? <><button className="secondary" disabled={!active || Boolean(state.editing)} onClick={() => voice.toggleMute()}><Mic off={state.muted}/>{state.muted ? 'Unmute' : 'Mute'}</button><button className="end-button" disabled={state.status === 'ending'} onClick={() => void voice.end()}><span aria-hidden="true">■</span> End session</button></> : <button className="primary" disabled={health?.voiceConfigured === false || Boolean(state.pendingSaves)} onClick={() => void voice.start()}><Mic/> Start voice session <span aria-hidden="true">↗</span></button>}</div>
            {health?.voiceConfigured === false && <div className="setup-note"><strong>One setup step before you speak</strong><p>Add your OpenAI API key to the server’s <code>.env</code> file, restart, then refresh this page. Sample inventory is ready to explore.</p></div>}
            {state.error && <div role="alert" className="alert">{state.error}</div>}
            <div className="try-asking"><span className="eyebrow">TRY ASKING</span><p>“How many apples do we have?”</p><p>“What about bananas?”</p><p>{user.role === 'driver' ? '“Report a pickup of 10 apples.”' : '“Show the pending pickup requests.”'}</p></div>
            <div className="voice-foot"><span>✦ Stock changes need approval</span><span>English · AI voice</span></div>
          </section>
          <section className="transcript-panel" aria-labelledby="transcript-title">
            <div className="panel-heading"><div><h2 id="transcript-title">Live transcript</h2><p>Your conversation, as it happens.</p></div><span className="transcript-icon" aria-hidden="true">≡</span></div>
            <div className="transcript-content" role="log" aria-label="Conversation transcript" aria-live="polite" aria-relevant="additions text">
              {state.messages.length === 0 ? <div className="empty-transcript"><span className="empty-icon" aria-hidden="true">“</span><h3>A clear record of every question.</h3><p>Your words and the assistant’s answers will appear here. Misheard something? Edit your question and ask again.</p><div className="empty-example"><span>YOU</span>How many apples are available?<div className="example-line"/><div className="example-line short"/></div></div> : state.messages.map(message => <article className={`message ${message.role} ${message.superseded ? 'superseded' : ''}`} key={message.itemId}>
                <div className="message-meta"><strong>{message.role === 'user' ? 'You' : 'Warehouse assistant'}</strong><time>{time(message.timestamp)}</time>{message.status === 'provisional' && <span className="provisional">Transcribing…</span>}{message.status === 'interrupted' && <span>Interrupted</span>}</div>
                {message.superseded && <span className="superseded-label">Superseded by correction</span>}{message.correctedFrom && <span className="corrected-label">Corrected question</span>}
                {state.editing === message.itemId ? <form className="correction-form" onSubmit={event => { event.preventDefault(); void voice.submitCorrection(draft); }}><label htmlFor="correction">Correct your question</label><textarea id="correction" autoFocus value={draft} maxLength={4000} onChange={event => setDraft(event.target.value)}/><p>Microphone and reply paused. Your original wording stays in the record. Editing does not change submitted requests; cancel a pending request before replacing it.</p><div><button type="button" className="text-button" onClick={() => voice.cancelEdit()}>Cancel</button><button className="primary small" disabled={!draft.trim()} type="submit">Send correction</button></div></form> : <><p>{message.text || 'Listening…'}</p>{message.role === 'user' && message.status === 'final' && !message.superseded && active && <button className="edit-button" disabled={Boolean(state.editing)} onClick={() => { setDraft(message.text); voice.beginEdit(message.itemId); }}>Edit question <span aria-hidden="true">↗</span></button>}</>}
              </article>)}<div ref={bottom}/>
            </div>
            <div className="transcript-foot"><span><i className={state.saveError ? 'save-dot error' : 'save-dot'}/>{state.saveError ? 'Saving needs attention' : state.pendingSaves ? 'Saving transcript…' : state.sessionId ? 'Text transcript saved locally' : 'Text saved locally during sessions'}</span><span>No audio recording</span></div>
            {state.saveError && <div className="alert" role="alert">{state.saveError}<button className="text-button" onClick={() => void voice.retrySaving()}>Retry saving</button></div>}
          </section>
        </div>
        <footer className="page-footer"><span>FrUIT DISTRUBITION <span className="footer-dot">·</span> Local warehouse demo</span><span>{state.lookupMs !== undefined ? `Last lookup ${state.lookupMs} ms` : 'Live stock lookups'}<span className="footer-dot">·</span>{state.responseMs !== undefined ? `Response start ${(state.responseMs / 1000).toFixed(1)} s` : 'English · Headset ready'}</span></footer>
      </main>
    </div>
  </div>;
}
