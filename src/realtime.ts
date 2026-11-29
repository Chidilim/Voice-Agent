import type { SessionInfo } from '../shared/contracts';
import type { VoiceConnection, VoiceHandlers } from './voice-controller';

/** Browser owns microphone/playback only. Python owns all agent commands and tools. */
export function createRealtimeConnection(info: SessionInfo, stream: MediaStream, handlers: VoiceHandlers): VoiceConnection {
  const audio = document.createElement('audio');
  audio.autoplay = true;
  const peer = new RTCPeerConnection();
  stream.getTracks().forEach(track => peer.addTrack(track, stream));
  peer.ontrack = event => { audio.srcObject = event.streams[0]; };
  let socket: WebSocket | undefined;
  let closed = false;
  let connected = false;
  let finalized = false;
  let closing: Promise<void> | undefined;
  let finishClose: (() => void) | undefined;
  let rejectConnect: ((error: Error) => void) | undefined;
  const corrections = new Map<string, { resolve: () => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> }>();
  const send = (value: unknown) => {
    if (closed || socket?.readyState !== WebSocket.OPEN) throw new Error('The voice control connection is unavailable.');
    socket.send(JSON.stringify(value));
  };
  const dispose = () => {
    peer.close(); audio.pause(); audio.srcObject = null; audio.remove();
  };
  const fail = (message: string) => {
    if (closed) return;
    rejectConnect?.(new Error(message));
    if (connected) handlers.error(message);
  };
  return {
    async connect() {
      if (closed) throw new Error('Voice connection was cancelled.');
      await new Promise<void>((resolve, reject) => {
        rejectConnect = reject;
        const timeout = setTimeout(() => fail('Voice connection timed out. Check your network and try again.'), 45000);
        const finish = () => { clearTimeout(timeout); rejectConnect = undefined; };
        const failSetup = (error: Error) => { finish(); reject(error); };
        rejectConnect = failSetup;
        peer.onconnectionstatechange = () => {
          if (closed) return;
          if (peer.connectionState === 'connected') { connected = true; finish(); resolve(); }
          if (['failed', 'disconnected', 'closed'].includes(peer.connectionState)) fail('Voice disconnected. Check your connection and start a new session.');
        };
        socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/sessions/${info.id}/live`);
        socket.onopen = async () => {
          try {
            const offer = await peer.createOffer();
            if (closed) return;
            await peer.setLocalDescription(offer);
            if (!closed) send({ type: 'offer', sdp: offer.sdp });
          } catch { fail('Could not prepare your microphone connection. End and try again.'); }
        };
        socket.onmessage = async event => {
          try {
            const data = JSON.parse(event.data);
            if (data.type === 'ended') { finalized = true; finishClose?.(); return; }
            if (closed) {
              if (data.type === 'error') handlers.saveError(data.message);
              return;
            }
            switch (data.type) {
              case 'auth_expired': window.dispatchEvent(new Event('warehouse-auth-lost')); fail('Your sign-in has ended.'); break;
              case 'answer': await peer.setRemoteDescription({ type: 'answer', sdp: data.sdp }); break;
              case 'message': handlers.message(data.message); break;
              case 'activity': handlers.activity(data.activity); break;
              case 'speech_stopped': handlers.speechStopped(); break;
              case 'audio_started': handlers.audioStarted(); break;
              case 'interrupted': handlers.interrupted(); break;
              case 'inventory': handlers.inventory(data.inventory ?? undefined, data.durationMs); break;
              case 'correction_saved':
              case 'correction_error': {
                const pending = corrections.get(data.itemId);
                if (pending) {
                  clearTimeout(pending.timer); corrections.delete(data.itemId);
                  if (data.type === 'correction_saved') pending.resolve();
                  else pending.reject(new Error(data.message));
                }
                break;
              }
              case 'error': fail(data.message); break;
            }
          } catch { fail('Could not process the voice connection. End and restart your session.'); }
        };
        socket.onerror = () => fail('Cannot reach the Python voice server. Restart it and refresh this page.');
        socket.onclose = () => {
          if (closed) {
            if (!finalized) handlers.saveError('The server connection closed before final transcript saving was confirmed. Check the local session log.');
            finishClose?.(); return;
          }
          fail('Voice disconnected. Check the local Python server and start a new session.');
        };
      });
    },
    mute(value) { stream.getTracks().forEach(track => { track.enabled = !value; }); },
    suspendOutput(value) { audio.muted = value; send({ type: 'pause', value }); },
    interrupt() { send({ type: 'interrupt' }); },
    sendCorrection(text, itemId, originalItemId) {
      return new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => { corrections.delete(itemId); reject(new Error('Correction acknowledgement timed out.')); }, 10000);
        corrections.set(itemId, { resolve, reject, timer });
        try { send({ type: 'correction', text, itemId, originalItemId }); }
        catch (error) { clearTimeout(timer); corrections.delete(itemId); reject(error); }
      });
    },
    close() {
      if (closing) return closing;
      if (closed) return Promise.resolve();
      const activeSocket = socket;
      if (activeSocket?.readyState === WebSocket.OPEN) send({ type: 'end' });
      closed = true;
      rejectConnect?.(new Error('Voice connection was cancelled.'));
      for (const pending of corrections.values()) { clearTimeout(pending.timer); pending.reject(new Error('Session ended.')); }
      corrections.clear();
      // Release browser audio immediately; await Python log finalization separately.
      dispose();
      closing = new Promise<void>(resolve => {
        const timeout = setTimeout(() => {
          handlers.saveError('The server did not confirm final transcript saving. Check the local server and session log.');
          finishClose?.();
        }, 8000);
        finishClose = () => { clearTimeout(timeout); activeSocket?.close(); resolve(); };
        if (!activeSocket || activeSocket.readyState === WebSocket.CLOSED || activeSocket.readyState === WebSocket.CONNECTING) finishClose();
      });
      return closing;
    },
  };
}
