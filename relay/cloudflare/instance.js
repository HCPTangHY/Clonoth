import { DurableObject } from 'cloudflare:workers';

const maxClients = 12;
const frameLimit = 60_016;
const authBit = 0x8000_0000;
const ticketPattern = /^clonoth\.v3,[ \t]*ticket\.([a-f0-9]{64})$/;

// IDs are unique for the entire lifetime of a host connection. Persist the
// counter and generation in its WebSocket attachment across hibernation.
function prefix(id, data) {
  const packet = new Uint8Array(4 + (data?.byteLength ?? 0));
  new DataView(packet.buffer).setUint32(0, id);
  if (data) packet.set(new Uint8Array(data), 4);
  return packet;
}

export class Instance extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.pending = new Map();
    this.bySource = new Map();
    this.windowStart = Date.now();
    this.attempts = 0;
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair('ping', 'pong'));
  }

  host() {
    return this.ctx.getWebSockets('host').find(ws => ws.readyState === WebSocket.OPEN);
  }

  // Only outstanding HTTP calls live in memory. Ticket consumption and ID
  // assignment stay synchronous, even when the object wakes from hibernation.
  async authenticate(request) {
    const data = await request.arrayBuffer();
    const host = this.host();
    if (!host) return new Response(null, { status: 503 });
    const state = host.deserializeAttachment();
    const now = Date.now();
    if (now - this.windowStart >= 1000) {
      this.windowStart = now;
      this.attempts = 0;
      this.bySource.clear();
    }
    const ip = request.headers.get('X-Relay-IP');
    const count = this.bySource.get(ip) || 0;
    let active = 0;
    for (const [key, call] of this.pending) {
      if (call.expires <= now) {
        this.pending.delete(key);
        call.resolve([504]);
      } else if (call.ip === ip) active++;
    }
    // The global window also bounds the number of distinct IP entries.
    if (this.attempts >= 96 || count >= 48 || this.pending.size >= 24 || active >= 12 ||
        state.lastId >= authBit - 1) return new Response(null, { status: 429 });
    this.attempts++;
    this.bySource.set(ip, count + 1);
    const tag = authBit + ++state.lastId;
    const key = `${state.generation}:${tag}`;
    host.serializeAttachment(state);
    let timer;
    try {
      const [status, body] = await new Promise(resolve => {
        this.pending.set(key, { resolve, ip, generation: state.generation, step: new Uint8Array(data)[0], expires: now + 10_000 });
        timer = setTimeout(() => resolve([504]), 10_000);
        host.send(prefix(tag, data));
      });
      return new Response(body, { status });
    } finally {
      clearTimeout(timer);
      this.pending.delete(key);
    }
  }

  authReply(host, state, tag, data) {
    const key = `${state.generation}:${tag}`;
    const call = this.pending.get(key);
    if (!call) return; // Timed out or already answered.
    this.pending.delete(key);
    if (Date.now() >= call.expires) return call.resolve([504]);
    const result = new Uint8Array(data)[4];
    if (result === 2) return call.resolve([400]);
    if (result === 3) return call.resolve([429]);
    // Drop malformed host replies before releasing ciphertext or recording a ticket.
    // The signed v3 challenge is 6413 bytes after the tag and result code.
    const bodySize = data.byteLength - 5 - (result === 1 ? 32 : 0);
    if (bodySize > 16_384) return call.resolve([502]);
    if (result === 0 && (call.step === 1 ? bodySize === 6413 : bodySize >= 16)) {
      return call.resolve([200, data.slice(5)]);
    }
    if (result !== 1 || call.step !== 2 || bodySize < 16) return call.resolve([502]);
    const token = Array.from(new Uint8Array(data, 5, 32), n => n.toString(16).padStart(2, '0')).join('');
    const now = Date.now();
    state.tickets = state.tickets.filter(t => t.expires > now);
    if (state.tickets.length >= 32 || state.tickets.some(t => t.token === token)) return call.resolve([429]);
    state.tickets.push({ token, id: tag - authBit, expires: now + 30_000 });
    host.serializeAttachment(state);
    call.resolve([200, data.slice(37)]);
  }

  fetch(request) {
    const role = new URL(request.url).pathname.slice(1);
    if (role === 'auth') return this.authenticate(request);
    const host = this.host();
    const now = Date.now();
    let state;
    if (role === 'host') {
      if (host) return new Response(null, { status: 409 });
      state = { generation: crypto.randomUUID(), id: 0, lastId: 0, since: now, joins: 0, tickets: [] };
    } else {
      if (!host) return new Response(null, { status: 503 });
      const parent = host.deserializeAttachment();
      const match = ticketPattern.exec(request.headers.get('Sec-WebSocket-Protocol') || '');
      const index = match ? parent.tickets.findIndex(t => t.token === match[1] && t.expires > now) : -1;
      if (index < 0) return new Response(null, { status: 401 });
      const live = this.ctx.getWebSockets('client').filter(ws =>
        ws.readyState === WebSocket.OPEN && ws.deserializeAttachment().generation === parent.generation);
      if (now - parent.since >= 1000) {
        parent.since = now;
        parent.joins = 0;
      }
      if (live.length >= maxClients || parent.joins >= 24) {
        return new Response(null, { status: 429 });
      }
      parent.joins++;
      const [ticket] = parent.tickets.splice(index, 1);
      state = { generation: parent.generation, id: ticket.id };
      host.serializeAttachment(parent);
    }
    const [client, ws] = Object.values(new WebSocketPair());
    this.ctx.acceptWebSocket(ws, [role]);
    ws.serializeAttachment({ ...state, start: now, frames: 0, bytes: 0 });
    const headers = role === 'client' ? { 'Sec-WebSocket-Protocol': 'clonoth.v3' } : {};
    return new Response(null, { status: 101, webSocket: client, headers });
  }

  webSocketMessage(ws, data) {
    if (ws.readyState !== WebSocket.OPEN) return;
    const state = ws.deserializeAttachment();
    const fromHost = state.id === 0;
    const overhead = fromHost ? 4 : 0;
    if (typeof data === 'string' || !data.byteLength || data.byteLength < overhead) return ws.close(1003);
    if (data.byteLength > frameLimit + overhead) return ws.close(1009);
    const now = Date.now();
    if (now - state.start >= 1000) {
      state.start = now;
      state.frames = state.bytes = 0;
    }
    state.bytes += data.byteLength;
    const scale = fromHost ? maxClients : 1;
    if (++state.frames > scale * 512 || state.bytes > scale * 8 * 1024 * 1024) return ws.close(1008);
    ws.serializeAttachment(state);
    if (!fromHost) {
      const host = this.host();
      if (host?.deserializeAttachment().generation !== state.generation) return ws.close(1001);
      host.send(prefix(state.id, data));
      return;
    }
    const id = new DataView(data).getUint32(0);
    if (!id) return ws.close(1003);
    if (id >= authBit) return this.authReply(ws, state, id, data);
    // Late replies to disconnected clients are discarded, including after
    // the host reconnects with a new generation and restarts its counter.
    const client = this.ctx.getWebSockets('client').find(peer => {
      const child = peer.deserializeAttachment();
      return peer.readyState === WebSocket.OPEN && child.id === id && child.generation === state.generation;
    });
    if (!client) return;
    if (data.byteLength === 4) return client.close(1000);
    client.send(data.slice(4));
  }

  webSocketClose(ws) {
    // Complete the closing handshake for peer-initiated closes. Hibernating
    // sockets can otherwise leave the client waiting in CLOSING.
    if (ws.readyState === WebSocket.CLOSING) ws.close(1000);
    const state = ws.deserializeAttachment();
    if (!state || state.detached) return;
    state.detached = true;
    ws.serializeAttachment(state);
    if (state.id) {
      const host = this.host();
      if (host?.deserializeAttachment().generation === state.generation) host.send(prefix(state.id));
      return;
    }
    for (const [key, call] of this.pending) {
      if (call.generation !== state.generation) continue;
      this.pending.delete(key);
      call.resolve([503]);
    }
    for (const client of this.ctx.getWebSockets('client')) {
      if (client.readyState === WebSocket.OPEN && client.deserializeAttachment().generation === state.generation) {
        client.close(1001);
      }
    }
  }

  webSocketError(ws) {
    this.webSocketClose(ws);
    if (ws.readyState === WebSocket.OPEN) ws.close(1011);
  }
}
