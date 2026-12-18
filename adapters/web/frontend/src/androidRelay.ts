// Separate APK asset: never mounted in a chat page and no access to its login.
import { openWorkerRelay } from './api/instance';

declare const WorkerPort: { postMessage: (text: string) => void };
const emit = (event: string, data?: object) => WorkerPort.postMessage(JSON.stringify({ event, data }));
let socket: Awaited<ReturnType<typeof openWorkerRelay>>;
export async function start(origin: string, token: string) {
  try {
    socket = await openWorkerRelay(origin, token, {
      open: () => emit('open'), frame: data => emit('frame', data), close: () => emit('close'),
    });
    if (!socket) emit('denied');
  } catch { emit('close'); }
}
export function send(frame: object) { socket?.send(frame); }
export function close() { socket?.close(); }
