import type { TranscriptEvent } from '../shared/contracts';
import { request } from './api';

export class TranscriptWriter {
  private pending: TranscriptEvent[] = [];
  private timer?: ReturnType<typeof setTimeout>;
  private running?: Promise<void>;
  constructor(readonly sessionId: string, private notify: (pending: number, error?: string) => void,
    private send = (events: TranscriptEvent[]) => request(`/api/sessions/${sessionId}/events`, { events })) {}
  add(event: TranscriptEvent) {
    this.pending.push(event);
    this.notify(this.pending.length);
    if (!this.timer) this.timer = setTimeout(() => { this.timer = undefined; void this.flush().catch(() => {}); }, 500);
  }
  dispose() { clearTimeout(this.timer); this.timer = undefined; this.pending = []; this.notify = () => {}; }
  get pendingCount() { return this.pending.length; }
  flush(): Promise<void> {
    clearTimeout(this.timer); this.timer = undefined;
    if (this.running) return this.running;
    this.running = this.drain().finally(() => { this.running = undefined; });
    return this.running;
  }
  private async drain() {
    try {
      while (this.pending.length) {
        const batch = this.pending.slice(0, 5);
        await this.send(batch);
        this.pending.splice(0, batch.length);
        this.notify(this.pending.length);
      }
    } catch {
      this.notify(this.pending.length, 'Transcript saving failed. Keep this page open and select Retry saving.');
      throw new Error('Transcript saving failed');
    }
  }
  // Best effort on navigation. Normal End waits for acknowledged writes.
  beacon() {
    clearTimeout(this.timer);
    const payload = JSON.stringify({ events: this.pending.slice(0, 2) });
    if (this.pending.length && new Blob([payload]).size < 60000) {
      navigator.sendBeacon(`/api/sessions/${this.sessionId}/events`, new Blob([payload], { type: 'application/json' }));
    }
  }
}
