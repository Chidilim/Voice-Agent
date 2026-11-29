import { afterEach, describe, expect, it, vi } from 'vitest';
import { VoiceController, type VoiceConnection, type VoiceDeps, type VoiceHandlers } from '../src/voice-controller';
import { TranscriptWriter } from '../src/transcript-writer';
import type { Inventory, TranscriptEvent } from '../shared/contracts';
const inventory: Inventory = { company: 'FrUIT DISTRUBITION', unit: 'individual fruits', demo: true, items: [{ fruit: 'apples', quantity: 120 }], checkedAt: new Date().toISOString() };
export function fixture(overrides: Partial<VoiceDeps> = {}) {
  let handlers!: VoiceHandlers;
  const stop = vi.fn();
  const connection: VoiceConnection = { connect: vi.fn().mockResolvedValue(undefined), mute: vi.fn(), suspendOutput: vi.fn(), interrupt: vi.fn(), sendCorrection: vi.fn().mockResolvedValue(undefined), close: vi.fn() };
  const events: TranscriptEvent[] = [];
  const deps: VoiceDeps = {
    getMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop }] }),
    createSession: vi.fn().mockResolvedValue({ id: 'test-session' }),
    createConnection: (_info, _stream, callbacks) => { handlers = callbacks; return connection; },
    writer: (id, notify) => new TranscriptWriter(id, notify, async batch => { events.push(...batch); }), ...overrides,
  };
  const voice = new VoiceController(deps);
  return { voice, connection, stop, deps, events, handlers: () => handlers };
}
afterEach(() => { vi.useRealTimers(); });

describe('session and correction flow', () => {
  it('waits for Python finalization while releasing the microphone immediately', async () => {
    const f = fixture(); await f.voice.start();
    let finish!: () => void;
    vi.mocked(f.connection.close).mockImplementation(() => new Promise<void>(resolve => { finish = resolve; }));
    const ending = f.voice.end();
    expect(f.stop).toHaveBeenCalledOnce();
    expect(f.voice.getSnapshot().status).toBe('ending');
    finish(); await ending;
    expect(f.voice.getSnapshot().status).toBe('ended');
  });

  it('pauses input and output while editing, preserves original text, and supersedes only the associated answer', async () => {
    const f = fixture(); await f.voice.start();
    f.handlers().message({ itemId: 'q1', role: 'user', text: 'How many apples?', status: 'final' });
    f.handlers().message({ itemId: 'a1', role: 'assistant', text: '120 apples.', status: 'final' });
    f.voice.beginEdit('q1');
    expect(f.connection.mute).toHaveBeenLastCalledWith(true);
    expect(f.connection.suspendOutput).toHaveBeenLastCalledWith(true);
    expect(f.connection.interrupt).toHaveBeenCalled();
    await f.voice.submitCorrection('How many bananas?');
    expect(f.connection.sendCorrection).toHaveBeenCalledWith('How many bananas?', expect.stringContaining('correction_'), 'q1');
    const messages = f.voice.getSnapshot().messages;
    expect(messages[0]).toMatchObject({ text: 'How many apples?', superseded: true });
    expect(messages[1].superseded).toBe(true);
    expect(messages[2]).toMatchObject({ text: 'How many bananas?', correctedFrom: 'q1', status: 'final' });
    f.handlers().message({ itemId: messages[2].itemId, role: 'user', text: 'SDK correction envelope', status: 'final' });
    expect(f.voice.getSnapshot().messages[2].text).toBe('How many bananas?');
    expect(f.connection.mute).toHaveBeenLastCalledWith(false);
    await f.voice.end();
    expect(f.events.every(event => event.type === 'metric')).toBe(true); // Agent logs belong to Python.
    expect(f.stop).toHaveBeenCalledOnce(); expect(f.connection.close).toHaveBeenCalledOnce();
  });
  it('does not allow editing provisional text; cancelling restores the previous mute preference', async () => {
    const f = fixture(); await f.voice.start();
    f.handlers().message({ itemId: 'q1', role: 'user', text: 'How many', status: 'provisional' });
    f.voice.beginEdit('q1'); expect(f.voice.getSnapshot().editing).toBeUndefined();
    f.handlers().message({ itemId: 'q1', role: 'user', text: 'How many apples?', status: 'final' });
    f.voice.toggleMute(); f.voice.beginEdit('q1'); f.voice.cancelEdit();
    expect(f.voice.getSnapshot().muted).toBe(true);
    expect(f.connection.sendCorrection).not.toHaveBeenCalled(); await f.voice.end();
  });
  it('keeps editing available when sending a correction fails', async () => {
    const f = fixture(); await f.voice.start();
    f.handlers().message({ itemId: 'q1', role: 'user', text: 'Apples?', status: 'final' });
    vi.mocked(f.connection.sendCorrection).mockImplementation(() => { throw new Error('network'); });
    f.voice.beginEdit('q1'); await f.voice.submitCorrection('Bananas?');
    expect(f.voice.getSnapshot().editing).toBe('q1');
    expect(f.voice.getSnapshot().messages[0].superseded).toBe(false);
    expect(f.voice.getSnapshot().error).toContain('Could not confirm'); await f.voice.end();
  });
  it('shows Python lookup results and clears them on tool failure', async () => {
    const f = fixture(); await f.voice.start();
    f.handlers().inventory(inventory, 12);
    expect(f.voice.getSnapshot().lastLookup).toEqual(inventory);
    expect(f.voice.getSnapshot().lookupMs).toBe(12);
    f.handlers().inventory(undefined);
    expect(f.voice.getSnapshot().lastLookup).toBeUndefined();
    await f.voice.end();
  });
  it('does not resume the microphone after a late correction acknowledgement', async () => {
    const f = fixture(); await f.voice.start();
    f.handlers().message({ itemId: 'q1', role: 'user', text: 'Apples?', status: 'final' });
    let finish!: () => void;
    vi.mocked(f.connection.sendCorrection).mockImplementation(() => new Promise<void>(resolve => { finish = resolve; }));
    f.voice.beginEdit('q1');
    const correcting = f.voice.submitCorrection('Bananas?');
    await f.voice.end(); finish(); await correcting;
    expect(f.voice.getSnapshot().status).toBe('ended');
    expect(f.connection.mute).toHaveBeenLastCalledWith(true);
  });
  it('marks interrupted partial replies and preserves their text when the SDK truncates history', async () => {
    const f = fixture(); await f.voice.start();
    f.handlers().message({ itemId: 'a1', role: 'assistant', text: 'There are', status: 'provisional' });
    f.handlers().interrupted();
    f.handlers().message({ itemId: 'a1', role: 'assistant', text: '', status: 'interrupted' });
    expect(f.voice.getSnapshot().messages[0]).toMatchObject({ text: 'There are', status: 'interrupted' }); await f.voice.end();
  });
  it('handles microphone denial before issuing a provider credential', async () => {
    const f = fixture({ getMedia: vi.fn().mockRejectedValue(new DOMException('Denied', 'NotAllowedError')) }); await f.voice.start();
    expect(f.deps.createSession).not.toHaveBeenCalled(); expect(f.voice.getSnapshot().error).toContain('Microphone access was denied');
  });
  it('releases a microphone that arrives after the user cancels connection setup', async () => {
    let resolve!: (value: MediaStream) => void;
    const f = fixture({ getMedia: () => new Promise(done => { resolve = done; }) });
    const starting = f.voice.start(); await f.voice.end();
    resolve({ getTracks: () => [{ stop: f.stop }] } as unknown as MediaStream); await starting;
    expect(f.stop).toHaveBeenCalledOnce(); expect(f.deps.createSession).not.toHaveBeenCalled(); expect(f.voice.getSnapshot().status).toBe('ended');
  });
  it('cleans up on connection failure and ignores late events from the old session', async () => {
    const f = fixture(); await f.voice.start(); const old = f.handlers();
    old.disconnected(); await f.voice.retrySaving();
    expect(f.stop).toHaveBeenCalledOnce(); expect(f.connection.close).toHaveBeenCalledOnce();
    old.message({ itemId: 'late', role: 'assistant', text: 'Late answer', status: 'final' });
    expect(f.voice.getSnapshot().messages).toHaveLength(0); expect(f.voice.getSnapshot().error).toContain('disconnected');
  });
});

describe('transcript save retries', () => {
  it('retains failed events and retries the same IDs without losing corrections', async () => {
    const send = vi.fn().mockRejectedValueOnce(new Error('disk full')).mockResolvedValue(undefined);
    const notify = vi.fn(); const writer = new TranscriptWriter('session', notify, send);
    const event: TranscriptEvent = { id: crypto.randomUUID(), at: new Date().toISOString(), type: 'session', state: 'ended' };
    writer.add(event); await expect(writer.flush()).rejects.toThrow();
    expect(writer.pendingCount).toBe(1); expect(notify).toHaveBeenLastCalledWith(1, expect.stringContaining('Retry saving'));
    await writer.flush(); expect(writer.pendingCount).toBe(0); expect(send.mock.calls[0][0]).toEqual(send.mock.calls[1][0]);
  });
});

it('account reset clears private content and rejects late correction, lookup, and cleanup callbacks', async () => {
  const f = fixture(); await f.voice.start();
  const old = f.handlers();
  old.message({ itemId: 'q1', role: 'user', text: 'Apple margins?', status: 'final' });
  old.message({ itemId: 'a1', role: 'assistant', text: '20% demo margin.', status: 'final' });
  let ack!: () => void;
  vi.mocked(f.connection.sendCorrection).mockImplementation(() => new Promise<void>(resolve => { ack = resolve; }));
  f.voice.beginEdit('q1');
  const correction = f.voice.submitCorrection('Banana margins?');
  f.voice.reset();
  expect(f.stop).toHaveBeenCalledOnce();
  expect(f.connection.close).toHaveBeenCalledOnce();
  ack(); await correction;
  old.message({ itemId: 'late', role: 'assistant', text: '25%', status: 'final' });
  old.inventory(inventory, 42); old.saveError('old user save error');
  expect(f.voice.getSnapshot()).toEqual({ status: 'idle', activity: 'listening', messages: [], muted: false, pendingSaves: 0 });
  expect(f.connection.mute).not.toHaveBeenCalledWith(false);
  await f.voice.start();
  old.message({ itemId: 'late2', role: 'assistant', text: '30%', status: 'final' });
  expect(f.voice.getSnapshot().messages).toEqual([]);
  await f.voice.end();
});
