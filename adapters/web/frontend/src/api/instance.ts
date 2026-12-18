import type { TransportState } from 'salty-crypto';

export const DEFAULT_RELAY = 'wss://relay.clonoth.workers.dev';

const maxMessage = 32 * 1024 * 1024;
const authLimit = 16_384;
const chunkSize = 59_999;
const encoder = new TextEncoder();
const connections = new Map<string, Instance>();

// Virtual origins are storage keys. Never resolve them in DNS, including when
// an address is damaged, has credentials, or has lost its .invalid suffix.
function target(origin: string) {
  const match = /^https:\/\/cln3-([a-z2-7]{51}[aq])\.([a-z0-9.-]+)\.invalid(:[1-9]\d{0,4})?$/.exec(origin);
  if (!match) return;
  const [, id, host, port = ''] = match;
  const local = host === '127.0.0.1' || host === 'localhost';
  if (port && (Number(port.slice(1)) > 65535 || port === ':443')) return;
  if (!local && (host.length > 253 || /(?:^|\.)(?:invalid|\d+|0x[\da-f]+)$/.test(host) ||
      host.split('.').some(label => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)))) return;
  const relay = local ? 'ws://127.0.0.1' : `wss://${host}`;
  const base = `${relay}${port}/v3/instance/${id}`;
  return { id, endpoint: `${base}/client`, auth: `${base.replace(/^ws/, 'http')}/auth` };
}

export function isInstance(origin: string): boolean {
  return !!target(origin);
}

function fingerprint(id: string) {
  const key = new Uint8Array(32);
  let buffer = 0, bits = 0, index = 0;
  for (const char of id) {
    buffer = (buffer << 5) | 'abcdefghijklmnopqrstuvwxyz234567'.indexOf(char);
    bits += 5;
    if (bits >= 8) {
      bits -= 8;
      key[index++] = buffer >> bits;
    }
  }
  return key;
}

function base64(bytes: Uint8Array) {
  // Split at a multiple of three to avoid interior padding and large spreads.
  const parts: string[] = [];
  for (let i = 0; i < bytes.length; i += 24576) {
    parts.push(btoa(String.fromCharCode(...bytes.subarray(i, i + 24576))));
  }
  return parts.join('');
}

function unbase64(text: string) {
  const raw = atob(text);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return bytes;
}

type Address = NonNullable<ReturnType<typeof target>>;
type Grant = { ticket: string; channel: TransportState };
const checkPath = '/v1/admin/auth/check';
const loginPath = '/v1/admin/auth/login';

// No cookies, authorization headers or URL parameters reach the relay. Keep
// the credential out of the first Noise message, which can be replayed.
async function handshake(address: Address, message: object, signal: AbortSignal) {
  async function post(packet: Uint8Array) {
    const response = await fetch(address.auth, {
      method: 'POST', body: packet, credentials: 'omit', redirect: 'error',
      cache: 'no-store', referrerPolicy: 'no-referrer', signal,
    });
    // An outer HTTP error is not an authenticated rejection of a saved JWT.
    if (response.status === 429) throw new RangeError('中继请求过多，请稍后重试。');
    if (response.status !== 200 || !response.body) throw new TypeError('无法连接到实例。');
    return readBody(response.body, signal, authLimit);
  }
  const [{ Handshake, Noise_25519_ChaChaPoly_BLAKE2s, X25519 }, { ml_kem768 }, { ml_dsa65 }] = await Promise.all([
    import('salty-crypto'), import('@noble/post-quantum/ml-kem.js'), import('@noble/post-quantum/ml-dsa.js'),
  ]);
  const suite = { ...Noise_25519_ChaChaPoly_BLAKE2s, dh: { ...X25519, dh(...args: Parameters<typeof X25519.dh>) {
    const shared = X25519.dh(...args);
    if (!shared.some(Boolean)) throw new Error('无效的实例公钥。');
    return shared;
  } } };
  const kem = ml_kem768.keygen();
  const hello = new Uint8Array([1, ...kem.publicKey]);
  // Header = challenge, ML-DSA-65 verification key, ML-KEM-768 ciphertext.
  // Only the host may initiate Noise, and it signs both handshake flights.
  const start = async () => {
    const reply = await post(hello);
    const keyEnd = 16 + 1952, headerEnd = keyEnd + 1088, firstEnd = headerEnd + 48;
    if (reply.length !== firstEnd + 3309) throw new TypeError('实例握手失败。');
    const key = reply.subarray(16, keyEnd);
    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', key));
    const expected = fingerprint(address.id);
    const protocol = encoder.encode('clonoth/instance/v3');
    const signed = new Uint8Array([...protocol, ...hello, ...reply.subarray(0, firstEnd)]);
    if (!digest.every((value, i) => value === expected[i]) ||
        !ml_dsa65.verify(reply.subarray(firstEnd), signed, key)) {
      throw new TypeError('实例身份验证失败。请重新核对连接地址。');
    }
    const psk = ml_kem768.decapsulate(reply.subarray(keyEnd, headerEnd), kem.secretKey);
    try {
      const handshake = new Handshake(suite, 'NNpsk0', 'responder', {
        prologue: signed.subarray(0, signed.length - 48), preSharedKeys: [psk],
      });
      const first = handshake.readMessage(reply.subarray(headerEnd, firstEnd));
      if (first.message.length || first.finished) throw new TypeError('无效的握手数据。');
      const { packet, finished } = handshake.writeMessage(new Uint8Array());
      if (!finished || packet.length !== 48) throw new TypeError('实例握手未完成。');
      return { challenge: reply.subarray(0, 16), second: packet, channel: finished };
    } finally { psk.fill(0); }
  };
  const { challenge, second, channel } = await start().finally(() => kem.secretKey.fill(0));
  signal.throwIfAborted();
  const ciphertext = channel.send.encrypt(encoder.encode(JSON.stringify(message)));
  const packet = new Uint8Array(17 + second.length + ciphertext.length);
  if (packet.length > authLimit) throw new TypeError('认证请求过大。');
  packet[0] = 2;
  packet.set(challenge, 1);
  packet.set(second, 17);
  packet.set(ciphertext, 17 + second.length);
  const sealed = await post(packet);
  const reply = JSON.parse(new TextDecoder().decode(channel.recv.decrypt(sealed)));
  return { reply, channel };
}

async function authenticate(address: Address, message: object, signal: AbortSignal) {
  const { reply, channel } = await handshake(address, message, signal);
  const response = new Response(unbase64(reply.body), { status: reply.status, headers: reply.headers });
  const grant = response.ok && typeof reply.ticket === 'string' && /^[0-9a-f]{64}$/.test(reply.ticket)
    ? { ticket: reply.ticket, channel } : undefined;
  return { response, grant };
}

export function disconnectInstance(origin: string) {
  connections.get(origin)?.close();
}

function connect(origin: string, authorization: string, grant?: Grant) {
  const address = target(origin);
  if (!address) throw new TypeError('Clonoth 实例地址无效。');
  let connection = connections.get(origin);
  if (!connection) {
    connection = new Instance(origin, address, authorization, grant);
    connections.set(origin, connection);
  }
  return connection;
}

export async function instanceFetch(input: string, init?: RequestInit): Promise<Response> {
  const url = new URL(input, 'https://localhost/');
  const hostname = url.hostname.replace(/\.+$/, '');
  if (url.username || url.password) throw new TypeError('地址中不能包含登录凭据。');
  if (!/^cln\d+-/.test(hostname) && !hostname.endsWith('.invalid') && !/^\s*cln\d+-/i.test(input)) {
    return fetch(input, init);
  }
  const address = target(url.origin);
  if (!address || !input.startsWith(`${url.origin}/v1/`) || !url.pathname.startsWith('/v1/') || url.hash) {
    throw new TypeError('Clonoth 实例地址或接口路径无效。');
  }
  // Request supplies browser-compatible Content-Type parameters and multipart
  // boundaries. It never goes to the network.
  const request = new Request(input, init);
  request.signal.throwIfAborted();
  let body: string | undefined;
  if (request.body) {
    const bytes = await readBody(request.body, request.signal);
    request.signal.throwIfAborted();
    body = base64(bytes);
  }
  const path = url.pathname + url.search;
  const authorization = request.headers.get('authorization') || '';
  const login = path === loginPath && request.method === 'POST';
  const probe = request.method === 'GET' && (path === '/v1/health' || path === '/v1/admin/auth/status');
  const check = path === checkPath && request.method === 'GET';
  // An independent desktop status poll may already be checking a stale JWT.
  // Never queue login probes behind that connection or send credentials with them.
  if (login || check || (probe && !authorization)) {
    const headers = check ? { authorization } : login ? { 'content-type': 'application/json' } : {};
    try {
      const result = await authenticate(address, { path, method: request.method, headers, body },
        init?.signal || AbortSignal.timeout(15_000));
      request.signal.throwIfAborted();
      if (result.grant && (login || check)) connect(url.origin, authorization, result.grant);
      return result.response;
    } catch (error) {
      if (error instanceof RangeError) return new Response(null, { status: 429 });
      throw error;
    }
  }
  if (!authorization.startsWith('Bearer ')) return new Response(null, { status: 401 });
  return connect(url.origin, authorization).request(request, path, body);
}

// Bound uploads before allocating the base64 representation. Request.arrayBuffer()
// alone does not observe an AbortSignal while reading a multipart upload.
async function readBody(body: ReadableStream<Uint8Array>, signal: AbortSignal, limit = maxMessage * 3 / 4) {
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let length = 0;
  const abort = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', abort, { once: true });
  try {
    while (true) {
      const { done, value } = await reader.read();
      signal.throwIfAborted();
      if (done) break;
      length += value.length;
      if (length > limit) {
        abort();
        throw new RangeError('请求超过中继大小限制。');
      }
      chunks.push(value);
    }
    if (chunks.length === 1) return chunks[0];
    const bytes = new Uint8Array(length);
    let offset = 0;
    for (const part of chunks) { bytes.set(part, offset); offset += part.length; }
    return bytes;
  } finally {
    signal.removeEventListener('abort', abort);
    reader.releaseLock();
  }
}

export function instanceSocket(origin: string, token: string) {
  return connect(origin, `Bearer ${token}`).events();
}

// Only the global Supervisor event stream is exposed as a logical socket.
class Events {
  readyState: number = WebSocket.CONNECTING;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(private connection: Instance) {}

  open() {
    if (this.readyState !== WebSocket.CONNECTING) return;
    this.readyState = WebSocket.OPEN;
    this.onopen?.();
  }
  send(data: string) {
    if (this.readyState !== WebSocket.OPEN) throw new Error('事件连接未打开。');
    this.connection.send({ type: 'ws', data });
  }
  close() { this.connection.closeEvents(this); }
}

type Pending = {
  start: () => void;
  resolve: (response: Response) => void;
  reject: (error: unknown) => void;
  method: string;
};

// The APK bundles this entry separately. It never joins the browser session map,
// exchanges a JWT, dispatches login events or interprets worker frames as HTTP.
type WorkerEvents = { open: () => void; frame: (data: object) => void; close: () => void };
export async function openWorkerRelay(origin: string, token: string, events: WorkerEvents) {
  const address = target(origin);
  if (!address) throw new TypeError('无效的中继地址');
  const { reply, channel } = await handshake(address, { type: 'worker_auth', token }, AbortSignal.timeout(15000));
  if (reply.ok !== true || typeof reply.ticket !== 'string' || !/^[0-9a-f]{64}$/.test(reply.ticket)) return null;
  const connection = new Instance(origin, address, '', { ticket: reply.ticket, channel }, events);
  return { send: (frame: object) => connection.send(frame), close: () => connection.close() };
}

class Instance {
  private wire?: WebSocket;
  private readonly controller = new AbortController();
  private channel?: TransportState;
  private stream?: Events;
  private readonly pending = new Map<number, Pending>();
  private nextId = 1;
  private readonly timer: ReturnType<typeof setInterval>;
  private lastReceived = Date.now();
  private readonly decoder = new TextDecoder('utf-8', { fatal: true });
  private message = '';
  private size = 0;

  constructor(private origin: string, address: Address, authorization: string, grant?: Grant, private worker?: WorkerEvents) {
    this.timer = setInterval(() => {
      const age = Date.now() - this.lastReceived;
      if (age >= (this.channel ? 65_000 : 15_000) || (!this.worker && !this.stream && !this.pending.size && age >= 15_000)) {
        this.close();
      } else if (age >= 25_000 && this.wire?.readyState === WebSocket.OPEN) this.wire.send('ping');
    }, 5000);
    void this.begin(address, authorization, grant).catch(() => this.close());
  }

  private async begin(address: Address, authorization: string, grant?: Grant) {
    if (!grant) {
      const result = await authenticate(address, {
        method: 'GET', path: checkPath, headers: { authorization },
      }, this.controller.signal);
      if (result.response.status === 401) return this.expired();
      grant = result.grant;
    }
    if (!grant) throw new Error('请重新登录。');
    this.controller.signal.throwIfAborted();
    const wire = this.wire = new WebSocket(address.endpoint, ['clonoth.v3', `ticket.${grant.ticket}`]);
    wire.binaryType = 'arraybuffer';
    const channel = grant.channel;
    wire.onopen = () => {
      if (wire.protocol !== 'clonoth.v3') return this.close();
      this.channel = channel;
      this.lastReceived = Date.now();
      this.worker?.open();
      for (const pending of this.pending.values()) pending.start();
      this.stream?.open();
    };
    wire.onclose = wire.onerror = () => this.close();
    wire.onmessage = ({ data }) => {
      try {
        if (data !== 'pong') {
          if (!(data instanceof ArrayBuffer)) throw new Error();
          this.receive(new Uint8Array(data));
        }
        this.lastReceived = Date.now();
      } catch { this.close(); }
    };
  }

  events() {
    if (this.stream) this.closeEvents(this.stream);
    const stream = this.stream = new Events(this);
    if (this.channel) queueMicrotask(() => stream.open());
    return stream;
  }

  closeEvents(stream: Events, notify = true) {
    if (this.stream !== stream) return;
    this.stream = undefined;
    const opened = stream.readyState === WebSocket.OPEN;
    stream.readyState = WebSocket.CLOSED;
    if (notify && opened) this.send({ type: 'ws-close' });
    queueMicrotask(() => stream.onclose?.());
  }

  request(request: Request, path: string, body?: string) {
    const id = this.nextId++;
    const { method, signal } = request;
    let sent = false;
    const cancel = (reason: unknown) => {
      const pending = this.pending.get(id);
      if (!pending) return;
      this.pending.delete(id);
      pending.reject(reason);
      if (sent) this.send({ type: 'cancel', id });
    };
    const abort = () => cancel(signal.reason);
    const timer = setTimeout(() => cancel(new DOMException('实例请求超时。', 'TimeoutError')), 120_000);
    return new Promise<Response>((resolve, reject) => {
      const start = () => {
        try {
          this.send({ type: 'request', id, method, path, headers: Object.fromEntries(request.headers), body });
          sent = true;
        } catch (error) { cancel(error); }
      };
      this.pending.set(id, { start, resolve, reject, method });
      signal.addEventListener('abort', abort, { once: true });
      if (signal.aborted) abort();
      else if (this.channel) start();
    }).finally(() => {
      clearTimeout(timer);
      signal.removeEventListener('abort', abort);
    });
  }

  send(value: object) {
    const bytes = encoder.encode(JSON.stringify(value));
    if (bytes.length > maxMessage) throw new RangeError('请求超过中继大小限制。');
    // Send whole messages synchronously so fragments and cipher nonces stay in order.
    try {
      if (!this.channel || this.wire?.readyState !== WebSocket.OPEN) throw new Error();
      for (let i = 0; i < bytes.length; i += chunkSize) {
        const part = bytes.subarray(i, i + chunkSize);
        const frame = new Uint8Array(1 + part.length);
        frame[0] = Number(i + part.length === bytes.length);
        frame.set(part, 1);
        this.wire.send(this.channel.send.encrypt(frame));
      }
    } catch { this.close(); }
  }

  private receive(packet: Uint8Array) {
    if (!this.channel || packet.length < 18 || packet.length > chunkSize + 17) throw new Error();
    const frame = this.channel.recv.decrypt(packet);
    this.size += frame.length - 1;
    if (this.size > maxMessage || frame[0] > 1) throw new Error();
    this.message += this.decoder.decode(frame.subarray(1), { stream: frame[0] === 0 });
    if (!frame[0]) return;
    const msg = JSON.parse(this.message);
    this.message = '';
    this.size = 0;
    if (this.worker) return this.worker.frame(msg);
    if (msg.type === 'ws' && typeof msg.data === 'string') {
      this.stream?.onmessage?.(new MessageEvent('message', { data: msg.data }));
    } else if (msg.type === 'auth-expired') {
      this.expired();
    } else if (msg.type === 'ws-close') {
      if (this.stream) this.closeEvents(this.stream, false);
    } else if (msg.type === 'response' && Number.isSafeInteger(msg.id)) {
      const pending = this.pending.get(msg.id);
      if (!pending) return; // Response raced cancellation.
      if (typeof msg.body !== 'string' || !Number.isInteger(msg.status)) throw new Error();
      const empty = pending.method === 'HEAD' || [204, 205, 304].includes(msg.status);
      const response = new Response(empty ? null : unbase64(msg.body), { status: msg.status, headers: msg.headers });
      this.pending.delete(msg.id);
      pending.resolve(response);
    } else throw new Error();
  }

  private expired() {
    if (connections.get(this.origin) !== this) return;
    this.close();
    // Only a decrypted rejection from the host can trigger the login gate.
    window.dispatchEvent(new Event('clonoth:instance-login-required'));
  }

  close() {
    if (this.controller.signal.aborted) return;
    if (!this.worker) {
      if (connections.get(this.origin) !== this) return;
      connections.delete(this.origin);
    }
    clearInterval(this.timer);
    this.controller.abort();
    this.worker?.close();
    if (this.wire) {
      this.wire.onmessage = this.wire.onopen = null;
      this.wire.close();
    }
    const error = new TypeError('实例连接已断开或验证失败，请检查实例和中继状态。');
    for (const pending of this.pending.values()) pending.reject(error);
    this.pending.clear();
    if (this.stream) {
      const stream = this.stream;
      this.closeEvents(stream, false);
      stream.onerror?.();
    }
  }
}
