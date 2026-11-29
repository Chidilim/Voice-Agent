import type { Inventory, Message, SessionInfo, TranscriptEvent } from '../shared/contracts';
import { TranscriptWriter } from './transcript-writer';

export type IncomingMessage = Omit<Message, 'timestamp'>;
export type VoiceHandlers = {
  message: (message: IncomingMessage) => void;
  inventory: (inventory: Inventory | undefined, durationMs?: number) => void;
  saveError: (message: string) => void;
  activity: (activity: 'listening' | 'thinking' | 'speaking') => void;
  speechStopped: () => void;
  audioStarted: () => void;
  interrupted: () => void;
  error: (message: string) => void;
  disconnected: () => void;
};
export interface VoiceConnection {
  connect(): Promise<void>;
  mute(value: boolean): void;
  interrupt(): void;
  suspendOutput(value: boolean): void;
  sendCorrection(text: string, itemId: string, originalItemId: string): Promise<void>;
  close(): void | Promise<void>;
}
export type VoiceDeps = {
  getMedia(): Promise<MediaStream>;
  createSession(signal: AbortSignal): Promise<SessionInfo>;
  createConnection(info: SessionInfo, stream: MediaStream, handlers: VoiceHandlers): VoiceConnection;
  writer?(sessionId: string, notify: (pending: number, error?: string) => void): TranscriptWriter;
};
export type VoiceState = {
  status: 'idle' | 'connecting' | 'connected' | 'ending' | 'ended';
  activity: 'listening' | 'thinking' | 'speaking';
  messages: Message[]; muted: boolean; editing?: string; error?: string; saveError?: string;
  pendingSaves: number; sessionId?: string; lastLookup?: Inventory; responseMs?: number; lookupMs?: number;
};
export class VoiceController {
  private state: VoiceState = { status: 'idle', activity: 'listening', messages: [], muted: false, pendingSaves: 0 };
  private listeners = new Set<() => void>();
  private connection?: VoiceConnection;
  private stream?: MediaStream;
  private writer?: TranscriptWriter;
  private abort?: AbortController;
  private generation = 0;
  private writerGeneration = 0;
  private questionEndedAt?: number;
  private mutedBeforeEdit = false;
  private interruptionIds = new Set<string>();
  private supersededIds = new Set<string>();
  private correctionLinks = new Map<string, string>();
  private correctingIds = new Set<string>();
  private submitting = false;
  private serverSaveError?: string;
  constructor(private deps: VoiceDeps) {}
  getSnapshot = () => this.state;
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener); }; };
  private update(change: Partial<VoiceState>) { this.state = { ...this.state, ...change }; this.listeners.forEach(fn => fn()); }
  private record(event: Omit<Extract<TranscriptEvent, {type:'metric'}>, 'id' | 'at'>) {
    this.writer?.add({ ...event, id: crypto.randomUUID(), at: new Date().toISOString() } as TranscriptEvent);
  }
  async start() {
    if (['connecting', 'connected', 'ending'].includes(this.state.status)) return;
    if (this.writer?.pendingCount) { this.update({ saveError: 'Retry saving the previous transcript before starting another session.' }); return; }
    const run = ++this.generation;
    const writerRun = ++this.writerGeneration;
    this.abort = new AbortController();
    this.interruptionIds.clear(); this.supersededIds.clear(); this.correctionLinks.clear(); this.correctingIds.clear(); this.submitting = false;
    this.questionEndedAt = undefined;
    this.serverSaveError = undefined;
    this.update({ status: 'connecting', messages: [], error: undefined, saveError: undefined, editing: undefined, muted: false, activity: 'listening', sessionId: undefined, lastLookup: undefined, responseMs: undefined, lookupMs: undefined });
    const start = performance.now();
    try {
      const stream = await this.deps.getMedia();
      if (run !== this.generation) { stream.getTracks().forEach(track => track.stop()); return; }
      this.stream = stream;
      const info = await this.deps.createSession(this.abort.signal);
      if (run !== this.generation) return;
      this.writer = (this.deps.writer ?? ((id, notify) => new TranscriptWriter(id, notify)))(info.id, (pendingSaves, saveError) => { if (writerRun === this.writerGeneration) this.update({ pendingSaves, saveError: saveError ?? this.serverSaveError }); });
      this.update({ sessionId: info.id });
      const alive = () => run === this.generation;
      this.connection = this.deps.createConnection(info, stream, {
        message: message => { if (alive()) this.receive(message); },
        inventory: (inventory, lookupMs) => { if (alive()) this.update({ lastLookup: inventory, lookupMs }); },
        saveError: saveError => { if (writerRun === this.writerGeneration) { this.serverSaveError = saveError; this.update({ saveError }); } },
        activity: activity => { if (alive() && !this.state.editing) this.update({ activity }); },
        speechStopped: () => { if (alive()) this.questionEndedAt = performance.now(); },
        audioStarted: () => { if (alive() && this.questionEndedAt !== undefined) {
          const responseMs = Math.round(performance.now() - this.questionEndedAt); this.questionEndedAt = undefined;
          this.record({ type: 'metric', name: 'response_start_ms', value: responseMs }); this.update({ responseMs });
        } },
        interrupted: () => { if (alive()) this.markInterrupted(); },
        error: message => { if (alive()) this.fail(message); },
        disconnected: () => { if (alive()) this.fail('Voice disconnected. Check your connection and start a new session.'); },

      });
      await this.connection.connect();
      if (!alive()) return;
      this.record({ type: 'metric', name: 'connection_ms', value: Math.round(performance.now() - start) });
      this.update({ status: 'connected' });
    } catch (error) {
      if (run !== this.generation) return;
      const name = error instanceof Error ? error.name : '';
      const message = name === 'NotAllowedError' ? 'Microphone access was denied. Allow microphone access in your browser and try again.' : name === 'NotFoundError' ? 'No microphone was found. Connect your headset and try again.' : name === 'NotReadableError' ? 'The microphone is busy. Close other apps using it and try again.' : error instanceof Error ? error.message : 'Could not connect voice. Please try again.';
      this.fail(message);
    }
  }
  private receive(incoming: IncomingMessage) {
    const prior = this.state.messages.find(message => message.itemId === incoming.itemId);
    // Preserve visible transcript text after the provider truncates interrupted audio.
    const text = this.correctingIds.has(incoming.itemId) ? prior?.text ?? incoming.text : incoming.text || prior?.text || '';
    const message: Message = { ...incoming, text, timestamp: prior?.timestamp ?? new Date().toISOString(),
      status: this.interruptionIds.has(incoming.itemId) ? 'interrupted' : incoming.status,
      superseded: incoming.superseded || this.supersededIds.has(incoming.itemId), correctedFrom: incoming.correctedFrom ?? this.correctionLinks.get(incoming.itemId),
    };
    if (JSON.stringify(prior) === JSON.stringify(message)) return;
    const messages = prior ? this.state.messages.map(item => item.itemId === message.itemId ? message : item) : [...this.state.messages, message];
    this.update({ messages });
    // Python persists authoritative text before sending this projection to the GUI.
  }
  private markInterrupted() {
    const lastAssistant = [...this.state.messages].reverse().find(item => item.role === 'assistant' && !item.superseded);
    if (lastAssistant) { this.interruptionIds.add(lastAssistant.itemId); this.receive({ ...lastAssistant, status: 'interrupted' }); }
    this.update({ activity: 'listening' });
  }
  toggleMute() {
    if (this.state.status !== 'connected' || this.state.editing) return;
    const muted = !this.state.muted;
    this.connection?.mute(muted); this.update({ muted });
  }
  beginEdit(itemId: string) {
    const message = this.state.messages.find(item => item.itemId === itemId);
    if (this.state.status !== 'connected' || this.state.editing || message?.role !== 'user' || message.status !== 'final' || message.superseded) return;
    this.mutedBeforeEdit = this.state.muted;
    this.connection?.suspendOutput(true);
    this.update({ editing: itemId, muted: true });
    this.connection?.mute(true); this.connection?.interrupt();
  }
  cancelEdit() {
    if (!this.state.editing || this.submitting) return;
    this.connection?.suspendOutput(false);
    this.connection?.mute(this.mutedBeforeEdit);
    this.update({ editing: undefined, muted: this.mutedBeforeEdit, activity: 'listening' });
  }
  async submitCorrection(text: string) {
    const original = this.state.messages.find(message => message.itemId === this.state.editing);
    const correctedText = text.trim();
    if (!original || !this.connection || !correctedText || correctedText.length > 4000 || this.submitting) return;
    this.submitting = true;
    const run = this.generation;
    const itemId = `correction_${crypto.randomUUID().replaceAll('-', '').slice(0, 20)}`;
    try {
      await this.connection.sendCorrection(correctedText, itemId, original.itemId);
    } catch {
      if (run === this.generation) this.update({ error: 'Could not confirm your correction. Check the transcript before retrying or end the session.' });
      return;
    } finally { this.submitting = false; }
    if (run !== this.generation || !this.connection) return;
    const index = this.state.messages.findIndex(message => message.itemId === original.itemId);
    for (let i = index; i < this.state.messages.length; i++) {
      const message = this.state.messages[i];
      if (i > index && message.role === 'user') break;
      this.supersededIds.add(message.itemId);
    }
    this.state.messages.filter(message => this.supersededIds.has(message.itemId)).forEach(message => this.receive({ ...message }));
    this.correctingIds.add(itemId); this.correctionLinks.set(itemId, original.itemId);
    this.receive({ itemId, role: 'user', text: correctedText, status: 'final', correctedFrom: original.itemId });
    this.questionEndedAt = performance.now();
    this.connection.suspendOutput(false);
    this.connection.mute(this.mutedBeforeEdit);
    this.update({ editing: undefined, muted: this.mutedBeforeEdit, activity: 'thinking', error: undefined });
  }
  private cleanup(): Promise<void> {
    const closingGeneration = ++this.generation; this.abort?.abort();
    const connection = this.connection; this.connection = undefined;
    let closing: void | Promise<void> = undefined;
    try { closing = connection?.close(); } catch { /* Still release owned microphone tracks. */ }
    this.stream?.getTracks().forEach(track => track.stop()); this.stream = undefined;
    for (const message of this.state.messages) if (message.status === 'provisional' && message.text) {
      this.interruptionIds.add(message.itemId); this.receive({ ...message, status: 'interrupted' });
    }
    return Promise.resolve(closing).catch(() => { if (this.generation === closingGeneration) this.update({ saveError: 'Could not confirm server cleanup. Check the local session log.' }); });
  }
  private fail(message: string) {
    this.record({ type: 'metric', name: 'error', value: 1, detail: message.slice(0, 300) });
    void this.cleanup();
    this.update({ status: 'ended', error: message, editing: undefined, muted: false, activity: 'listening' });
    void this.writer?.flush().catch(() => {});
  }
  async end() {
    if (!['connected', 'connecting'].includes(this.state.status)) return;
    this.update({ status: 'ending' }); const closing = this.cleanup(); const run = this.generation; await closing;
    if (run !== this.generation) return;
    try { await this.writer?.flush(); } catch { /* Surface retry in saveError. */ }
    if (run !== this.generation) return;
    this.update({ status: 'ended', editing: undefined, muted: false, activity: 'listening' });
  }
  reset = () => {
    void this.cleanup();
    ++this.writerGeneration;
    ++this.generation; // Invalidate late cleanup, correction, provider and writer callbacks.
    this.writer?.dispose(); this.writer = undefined;
    this.serverSaveError = undefined; this.submitting = false;
    this.state = { status: 'idle', activity: 'listening', messages: [], muted: false, pendingSaves: 0 };
    this.listeners.forEach(fn => fn());
  };
  retrySaving = async () => { try { await this.writer?.flush(); } catch {} };
  leave = () => { void this.cleanup(); this.writer?.beacon(); };
}
