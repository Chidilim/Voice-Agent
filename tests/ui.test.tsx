// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App } from '../src/App';
import { VoiceController, type VoiceHandlers, type VoiceConnection } from '../src/voice-controller';
import { TranscriptWriter } from '../src/transcript-writer';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
it.each(['driver', 'manager'] as const)('lets a %s edit only finalized questions, keeping assistant replies read-only', async role => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(url.includes('/auth/me') ? {userId: role + '001', role, loginId: 'login1', expiresAt: Date.now()/1000 + 3600} : url.includes('health') ? { voiceConfigured: true } : { company: 'FrUIT DISTRUBITION', unit: 'individual fruits', demo: true, checkedAt: new Date().toISOString(), items: [{ fruit: 'apples', quantity: 120 }, { fruit: 'bananas', quantity: 80 }, { fruit: 'durians', quantity: 40 }] }), { status: 200 })));
  let handlers!: VoiceHandlers;
  const stop = vi.fn();
  const connection: VoiceConnection = { connect: vi.fn().mockResolvedValue(undefined), mute: vi.fn(), suspendOutput: vi.fn(), interrupt: vi.fn(), sendCorrection: vi.fn().mockResolvedValue(undefined), close: vi.fn() };
  const voice = new VoiceController({
    getMedia: async () => ({ getTracks: () => [{ stop }] } as unknown as MediaStream),
    createSession: async () => ({ id: 'test' }),
    createConnection: (_info, _stream, callbacks) => { handlers = callbacks; return connection; },
    writer: (id, notify) => new TranscriptWriter(id, notify, async () => {}),
  });
  render(<App voice={voice}/>);
  await screen.findByText('120');
  fireEvent.click(screen.getByRole('button', { name: /Start voice session/ }));
  await screen.findByText('Listening to you');
  act(() => handlers.message({ itemId: 'q1', role: 'user', text: 'How many apples?', status: 'provisional' }));
  expect(screen.getByText('Transcribing…')).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Edit question/ })).toBeNull();
  act(() => {
    handlers.message({ itemId: 'q1', role: 'user', text: 'How many apples?', status: 'final' });
    handlers.message({ itemId: 'a1', role: 'assistant', text: 'There are 120 apples in the demo inventory.', status: 'final' });
  });
  expect(screen.getAllByRole('button', { name: /Edit question/ })).toHaveLength(1);
  fireEvent.click(screen.getByRole('button', { name: /Edit question/ }));
  expect(screen.getByText('Microphone paused for editing')).toBeTruthy();
  fireEvent.change(screen.getByLabelText('Correct your question'), { target: { value: 'How many bananas?' } });
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Send correction' })); });
  expect(screen.getByText('How many apples?')).toBeTruthy();
  expect(screen.getByText('How many bananas?')).toBeTruthy();
  expect(screen.getAllByText('Superseded by correction')).toHaveLength(2);
  expect(connection.interrupt).toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: /End session/ }));
  await screen.findByText('Session ended');
  await waitFor(() => expect(screen.getByText('Text transcript saved locally')).toBeTruthy());
  expect(stop).toHaveBeenCalledOnce();
});
