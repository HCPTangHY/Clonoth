import { DurableObject } from 'cloudflare:workers';
export { Instance } from './instance.js';

// Unpadded Base32 of the 32-byte identity digest has one bit in its final character.
const instance = /^\/v3\/instance\/([a-z2-7]{51}[aq])\/(host|client|auth)$/;
const authHeaders = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'POST',
  'Access-Control-Allow-Headers': 'Content-Type',
  'Cache-Control': 'no-store',
  'Content-Type': 'application/octet-stream',
};

async function authenticate(request, rooms, room) {
  const reply = (status, body = null) => new Response(body, { status, headers: authHeaders });
  if (request.method === 'OPTIONS') return reply(204);
  if (request.method !== 'POST') return reply(405);
  if (request.headers.has('Authorization') || request.headers.has('Cookie') ||
      request.headers.has('Upgrade') || request.headers.has('Content-Encoding')) return reply(400);
  // A Uint8Array body has a known length. Reject unbounded uploads before
  // buffering any data or allocating time on the instance's Durable Object.
  const length = Number(request.headers.get('Content-Length'));
  if (length > 16_384) return reply(413);
  // Step 2 carries a challenge (16), Noise response (48) and ciphertext (>=17).
  if (!Number.isInteger(length) || length < 82) return reply(400);
  const data = await request.arrayBuffer();
  const step = new Uint8Array(data)[0];
  // Step 1 carries exactly one 1184-byte ML-KEM-768 public key.
  if (data.byteLength !== length || (step !== 2 && !(step === 1 && length === 1185))) return reply(400);
  // The public relay uses HTTPS at Cloudflare's edge. Local workerd and
  // same-zone Worker subrequests can supply their own CF-Connecting-IP.
  const edge = request.url.startsWith('https://') && !request.headers.has('CF-Worker');
  const ip = edge ? request.headers.get('CF-Connecting-IP') : null;
  const result = await rooms.getByName(room).fetch('https://room/auth', {
    method: 'POST', body: data, headers: { 'X-Relay-IP': ip || 'unknown' },
  });
  return reply(result.status, result.body);
}

// Room names are random routing identifiers. Both endpoints authenticate each
// other inside the encrypted channel. No caller can select a network target.
const link = /^\/v1\/link\/([A-Za-z0-9_-]{43})\/(host|phone)$/;
const opposite = { host: 'phone', phone: 'host' };
const phoneWaitMs = 60_000;

export default {
  fetch(request, env) {
    const url = new URL(request.url);
    const target = instance.exec(url.pathname);
    const match = target || link.exec(url.pathname);
    if (!match || url.search) return new Response(null, { status: 404 });
    const [, id, role] = match;
    // Isolate existing v2 socket attachments and tickets across deployments.
    const room = target ? `v3:${id}` : id;
    if (role === 'auth') return authenticate(request, env.INSTANCES, room);
    if (request.method !== 'GET') return new Response(null, { status: 405 });
    if (request.headers.get('Upgrade')?.toLowerCase() !== 'websocket') {
      return new Response(null, { status: 426 });
    }
    const rooms = target ? env.INSTANCES : env.ROOMS;
    const headers = { Upgrade: 'websocket' };
    if (role === 'client') headers['Sec-WebSocket-Protocol'] = request.headers.get('Sec-WebSocket-Protocol') || '';
    return rooms.getByName(room).fetch(`https://room/${role}`, { headers });
  },
};

export class Room extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair('ping', 'pong'));
  }

  member(role) {
    return this.ctx.getWebSockets(role).find(ws => ws.readyState === WebSocket.OPEN);
  }

  fetch(request) {
    const role = new URL(request.url).pathname.slice(1);
    if (this.member(role)) return new Response(null, { status: 409 });
    const [client, ws] = Object.values(new WebSocketPair());
    const state = { role, id: crypto.randomUUID(), peer: null, start: Date.now(), bytes: 0, frames: 0 };
    this.ctx.acceptWebSocket(ws, [role]);
    const peer = this.member(opposite[role]);
    if (peer) {
      const other = peer.deserializeAttachment();
      // A previous close event can arrive after its replacement connects.
      if (other.peer) peer.send('waiting');
      state.peer = other.id;
      other.peer = state.id;
      peer.serializeAttachment(other);
      ws.serializeAttachment(state);
      ws.send('ready');
      peer.send('ready');
    } else {
      this.wait(ws, state);
    }
    return new Response(null, { status: 101, webSocket: client });
  }

  wait(ws, state) {
    state.peer = null;
    if (state.role === 'phone') {
      state.deadline = Date.now() + phoneWaitMs;
      this.ctx.waitUntil(this.ctx.storage.setAlarm(state.deadline));
    }
    ws.serializeAttachment(state);
    ws.send('waiting');
  }

  async alarm() {
    const phone = this.member('phone');
    const state = phone?.deserializeAttachment();
    if (!state || state.peer) return;
    if (state.deadline > Date.now()) return this.ctx.storage.setAlarm(state.deadline);
    phone.close(4001, 'Host offline');
  }

  webSocketMessage(ws, data) {
    if (ws.readyState !== WebSocket.OPEN) return;
    if (typeof data === 'string' || !data.byteLength) return ws.close(1003, 'Binary frames only');
    if (data.byteLength > 65_535) return ws.close(1009, 'Frame too large');
    const state = ws.deserializeAttachment();
    const now = Date.now();
    if (now - state.start >= 1000) {
      state.start = now;
      state.frames = state.bytes = 0;
    }
    state.bytes += data.byteLength;
    if (++state.frames > 256 || state.bytes > 4 * 1024 * 1024) return ws.close(1008, 'Rate exceeded');
    ws.serializeAttachment(state);
    // Never buffer frames for a future peer. Both links must name the exact
    // socket generation, including after the object wakes from hibernation.
    const peer = this.member(opposite[state.role]);
    const other = peer?.deserializeAttachment();
    if (other && other.id === state.peer && other.peer === state.id) peer.send(data);
  }

  webSocketClose(ws) {
    const state = ws.deserializeAttachment();
    if (!state?.peer) return;
    const peer = this.member(opposite[state.role]);
    const other = peer?.deserializeAttachment();
    if (other && other.id === state.peer && other.peer === state.id) this.wait(peer, other);
  }

  webSocketError(ws) {
    this.webSocketClose(ws);
    if (ws.readyState === WebSocket.OPEN) ws.close(1011, 'Connection error');
  }
}
