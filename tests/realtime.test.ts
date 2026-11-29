// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { createRealtimeConnection } from '../src/realtime';
import type { VoiceHandlers } from '../src/voice-controller';

class FakePeer {
  static last: FakePeer;
  connectionState = 'new';
  onconnectionstatechange?: () => void;
  ontrack?: (event: unknown) => void;
  createOffer = vi.fn(async () => ({ type: 'offer', sdp: 'v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n' }));
  setLocalDescription = vi.fn(async () => {});
  setRemoteDescription = vi.fn(async () => { this.connectionState = 'connected'; this.onconnectionstatechange?.(); });
  addTrack = vi.fn();
  close = vi.fn();
  constructor() { FakePeer.last = this; }
}
class FakeSocket {
  static OPEN = 1; static CONNECTING = 0; static CLOSED = 3;
  static last: FakeSocket;
  readyState = 0;
  onopen?: () => void;
  onmessage?: (event: { data: string }) => Promise<void>;
  onclose?: () => void;
  onerror?: () => void;
  sent: Record<string, unknown>[] = [];
  constructor(readonly url: string) { FakeSocket.last = this; }
  send(raw: string) { this.sent.push(JSON.parse(raw)); }
  close() { if (this.readyState === 3) return; this.readyState = 3; this.onclose?.(); }
  async open() { this.readyState = 1; await this.onopen?.(); }
  async receive(data: unknown) { await this.onmessage?.({ data: JSON.stringify(data) }); }
}
function setup() {
  vi.stubGlobal('RTCPeerConnection', FakePeer);
  vi.stubGlobal('WebSocket', FakeSocket);
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  const handlers: VoiceHandlers = { message: vi.fn(), inventory: vi.fn(), saveError: vi.fn(), activity: vi.fn(), speechStopped: vi.fn(), audioStarted: vi.fn(), interrupted: vi.fn(), error: vi.fn(), disconnected: vi.fn() };
  const track = { enabled: true };
  const stream = { getTracks: () => [track] } as unknown as MediaStream;
  const connection = createRealtimeConnection({ id: 'session1' }, stream, handlers);
  return { connection, handlers, track };
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

it('negotiates audio-only WebRTC via Python and projects transcripts and inventory', async () => {
  const f = setup();
  const connecting = f.connection.connect();
  const socket = FakeSocket.last;
  await socket.open();
  expect(socket.sent[0]).toEqual({ type: 'offer', sdp: expect.stringContaining('m=audio') });
  expect(socket.sent[0].sdp).not.toContain('m=application');
  await socket.receive({ type: 'answer', sdp: 'answer' }); await connecting;
  expect(FakePeer.last.setRemoteDescription).toHaveBeenCalledWith({ type: 'answer', sdp: 'answer' });
  const message = { itemId: 'q1', role: 'user', text: 'Apples?', status: 'final' };
  await socket.receive({ type: 'message', message });
  expect(f.handlers.message).toHaveBeenCalledWith(message);
  await socket.receive({ type: 'inventory', inventory: { demo: true }, durationMs: 12 });
  expect(f.handlers.inventory).toHaveBeenCalledWith({ demo: true }, 12);
  f.connection.mute(true); expect(f.track.enabled).toBe(false);
  f.connection.mute(false); expect(f.track.enabled).toBe(true);
  const closing = f.connection.close();
  expect(FakePeer.last.close).toHaveBeenCalledOnce();
  expect(socket.sent.at(-1)).toEqual({ type: 'end' });
  await socket.receive({ type: 'ended' }); await closing;
  expect(f.handlers.saveError).not.toHaveBeenCalled();
});

it('waits for correction acknowledgment and sends only allowed application commands', async () => {
  const f = setup(); const starting = f.connection.connect(); const socket = FakeSocket.last;
  await socket.open(); await socket.receive({ type: 'answer', sdp: 'answer' }); await starting;
  f.connection.suspendOutput(true); f.connection.interrupt();
  const resolved = vi.fn();
  const correction = f.connection.sendCorrection('Bananas?', 'correction_123', 'q1').then(resolved);
  expect(resolved).not.toHaveBeenCalled();
  expect(socket.sent.slice(-3)).toEqual([{ type: 'pause', value: true }, { type: 'interrupt' }, { type: 'correction', text: 'Bananas?', itemId: 'correction_123', originalItemId: 'q1' }]);
  await socket.receive({ type: 'correction_saved', itemId: 'correction_123' }); await correction;
  expect(resolved).toHaveBeenCalledOnce();
  const rejected = f.connection.sendCorrection('Durians?', 'correction_456', 'q1');
  const assertion = expect(rejected).rejects.toThrow('already corrected');
  await socket.receive({ type: 'correction_error', itemId: 'correction_456', message: 'already corrected' }); await assertion;
  const closing = f.connection.close(); await socket.receive({ type: 'ended' }); await closing;
});

it('surfaces unconfirmed shutdown instead of claiming the final transcript was saved', async () => {
  const f = setup(); const starting = f.connection.connect(); const socket = FakeSocket.last;
  await socket.open(); await socket.receive({ type: 'answer', sdp: 'answer' }); await starting;
  const closing = f.connection.close(); socket.close(); await closing;
  expect(f.handlers.saveError).toHaveBeenCalledWith(expect.stringContaining('before final transcript saving was confirmed'));
});

it('cleans up a cancelled setup and ignores late answers', async () => {
  const f = setup(); const starting = f.connection.connect(); const socket = FakeSocket.last;
  const assertion = expect(starting).rejects.toThrow('cancelled');
  await f.connection.close(); await assertion;
  await socket.receive({ type: 'answer', sdp: 'late answer' });
  expect(FakePeer.last.setRemoteDescription).not.toHaveBeenCalled();
  expect(FakePeer.last.close).toHaveBeenCalledOnce();
});
