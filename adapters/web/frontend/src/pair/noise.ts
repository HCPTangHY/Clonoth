import { Handshake, Noise_25519_ChaChaPoly_BLAKE2s as profile, X25519, randomBytes, type TransportState } from 'salty-crypto';

const encoder = new TextEncoder();
const decoder = new TextDecoder('utf-8', { fatal: true });
const empty = new Uint8Array();
export type Role = 'phone' | 'host';
export type Contact = {
  role: Role; relay: string; room: string; own: string; secret: string; peer: string;
};
export type Invite = { code: string; expires: number; psk: string };
export type Connection = { contact: Contact; invite?: Invite };

function encode(bytes: Uint8Array) {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}
function key(text: string) {
  if (typeof text !== 'string' || !/^[\w-]{43}$/.test(text)) throw new Error('设备密钥格式不正确。');
  const decoded = Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/') + '='), c => c.charCodeAt(0));
  if (encode(decoded) !== text) throw new Error('设备密钥格式不正确。');
  return decoded;
}

export function relayOrigin(value: string): string {
  // Cleartext is only for the two local test clients talking to local workerd.
  const url = new URL(value.trim());
  if (url.pathname !== '/' || url.username || url.password || url.search || url.hash ||
      !(url.protocol === 'wss:' || (url.protocol === 'ws:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)))) {
    throw new Error('请填写 wss:// 开头的中继地址，不含路径和登录信息。');
  }
  return url.origin;
}

function identity() {
  const keys = X25519.generateKeypair();
  return { own: encode(keys.public), secret: encode(keys.secret) };
}

export function createInvite(address: string): Connection {
  const relay = relayOrigin(address);
  if (relay.length > 240) throw new Error('中继地址太长。');
  const room = encode(randomBytes(32));
  const contact: Contact = { role: 'host', room, relay, ...identity(), peer: '' };
  const psk = encode(randomBytes(32));
  const expires = Date.now() + 120_000;
  const code = ['CL1', relay, room, contact.own, psk, expires].join('|');
  return { contact, invite: { code, expires, psk } };
}

export function joinInvite(input: string): Connection {
  const code = input.trim();
  const [version, relay, room, peer, psk, deadline, extra] = code.split('|');
  if (version !== 'CL1' || extra !== undefined || code.length > 512 || !/^\d{13}$/.test(deadline)
      || relayOrigin(relay) !== relay) throw new Error('配对内容无效。');
  const expires = Number(deadline);
  if (expires <= Date.now() || expires > Date.now() + 180_000) throw new Error('配对码已过期或两端时间不一致。');
  key(room); key(peer); key(psk);
  return { contact: { role: 'phone', room, relay, ...identity(), peer }, invite: { code, expires, psk } };
}

// Require a contributory X25519 exchange even where the JS implementation
// returns an all-zero shared value for a low-order public key.
const suite = { ...profile, dh: { ...X25519, dh(...args: Parameters<typeof X25519.dh>) {
  const shared = X25519.dh(...args);
  if (!shared.some(Boolean)) throw new Error('无效的设备公钥。');
  return shared;
} } };

// The phone learns the host key out of band. The final XK flight authenticates
// the phone after a fresh host challenge. No commands in handshake payloads.
export class Exchange {
  private handshake: Handshake;
  private channel: TransportState | null = null;
  private readonly phone: boolean;
  private readonly pinned: string;
  constructor({ contact, invite }: Connection) {
    this.phone = contact.role === 'phone';
    this.pinned = contact.peer;
    if (!invite && !this.pinned) throw new Error('缺少可信设备。');
    this.handshake = new Handshake(suite, invite ? 'XKpsk0' : 'XK', this.phone ? 'initiator' : 'responder', {
      staticKeypair: { public: key(contact.own), secret: key(contact.secret) },
      remoteStaticPublicKey: this.phone ? key(contact.peer) : undefined,
      prologue: encoder.encode(`clonoth/v1|${contact.relay}|${contact.room}|${invite?.expires ?? 0}`),
      preSharedKeys: invite ? [key(invite.psk)] : undefined,
    });
  }
  start() { return this.phone ? this.handshake.writeMessage(empty).packet : undefined; }
  advance(frame: Uint8Array) {
    if (this.channel || frame.length > 128) throw new Error('无效的握手。');
    const input = this.handshake.readMessage(frame);
    if (input.message.length) throw new Error('握手不能携带指令。');
    const output = input.finished ? undefined : this.handshake.writeMessage(empty);
    const finished = input.finished || output?.finished;
    if (finished) {
      const remote = this.handshake.remoteStaticPublicKey;
      if (remote?.length !== 32 || (this.pinned && encode(remote) !== this.pinned)) throw new Error('设备身份不匹配。');
      this.channel = finished;
    }
    return output?.packet;
  }
  get authenticated() { return !!this.channel; }
  get peer() { return this.channel ? encode(this.handshake.remoteStaticPublicKey!) : ''; }
  get verification() { return encode(this.handshake.handshakeHash).slice(0, 8); }
  seal(message: object) {
    const bytes = encoder.encode(JSON.stringify(message));
    if (!this.channel || bytes.length > 60_000) throw new Error('无法加密消息。');
    return this.channel.send.encrypt(bytes);
  }
  open(frame: Uint8Array) {
    if (!this.channel || frame.length < 16 || frame.length > 60_016) throw new Error('无效的消息。');
    const value = JSON.parse(decoder.decode(this.channel.recv.decrypt(frame)));
    if (!value || typeof value.type !== 'string') throw new Error('无效的消息类型。');
    return value as Record<string, unknown>;
  }
}
