import { Exchange, relayOrigin, type Connection, type Contact } from './noise';
import { readChat, sendChat, type PairSession, type PairSnapshot } from './chat';
import { recall, remember } from './vault';

export type LinkStatus = '连接中' | '正在重连' | '等待另一端上线' | '正在验证' | '等待电脑确认' | '已连接' | '已停止';
export interface LinkView {
  status: LinkStatus;
  error?: string;
  verification?: string;
  canSend?: boolean;
  pending?: boolean;
  snapshot?: PairSnapshot;
  sent?: number;
}

// A link belongs to a single window. Never carry authorization or pending
// requests from an old socket over to a new Noise channel.
export class Link {
  private socket?: WebSocket;
  private exchange?: Exchange;
  private timer?: number;
  private retry?: number;
  private backoff = 1000;
  private lastPong = 0;
  private lastRead = 0;
  private lastWrite = 0;
  private stopped = false;
  private state: LinkView = { status: '连接中' };
  private inFlight?: Exchange;
  private permissionVersion = 0;
  private saving = false;
  private sendingAt = 0;
  private uncertain = false;

  constructor(private connection: Connection, readonly session: PairSession | null,
              private changed: (state: LinkView) => void, private paired: (contact: Contact) => void) {}

  private update(next: LinkView) {
    this.state = next;
    this.changed(next);
  }
  private reset(status: LinkStatus, error?: string) {
    this.exchange = undefined;
    this.lastRead = 0;
    this.sendingAt = 0;
    if (this.state.pending) this.uncertain = true;
    this.update({ status, error: error || this.sendWarning() });
  }
  private sendWarning() {
    return this.uncertain ? '发送结果未知，请检查记录，消息不会自动重发。' : undefined;
  }
  private expired() { return !!this.connection.invite && Date.now() >= this.connection.invite.expires; }
  private current = (exchange: Exchange) => !this.stopped && this.exchange === exchange && this.socket?.readyState === WebSocket.OPEN;

  start() {
    const { contact } = this.connection;
    if (!!this.session !== (contact.role === 'host') || !/^[\w-]{43}$/.test(contact.room)) throw new Error('无效设备。');
    relayOrigin(contact.relay);
    this.connect();
    this.timer = window.setInterval(this.tick, 1000);
    window.addEventListener('online', this.wake);
    document.addEventListener('visibilitychange', this.wake);
  }

  private wake = () => { if (!document.hidden) this.tick(); };
  private tick = () => {
    if (this.expired()) return this.stop('邀请已过期，请重新生成。');
    const ws = this.socket;
    if (!ws) return;
    const age = Date.now() - this.lastPong;
    if (age > 65_000) { this.retryConnection(ws); return; }
    if (ws.readyState !== WebSocket.OPEN) return;
    if (age > 25_000) ws.send('ping');
    if (this.state.pending && Date.now() - this.sendingAt > 30_000) { this.retryConnection(ws); return; }
    if (this.session && this.exchange && this.lastRead && this.state.status === '已连接' && Date.now() - this.lastRead >= 5000) {
      void this.refresh(this.exchange);
    }
  };
  private retryConnection(ws: WebSocket) {
    if (ws !== this.socket || this.stopped) return;
    this.socket = undefined;
    ws.close();
    this.reset('正在重连');
    this.retry = window.setTimeout(() => this.connect(), this.backoff);
    this.backoff = Math.min(20000, this.backoff * 2);
  }
  private connect() {
    if (this.stopped) return;
    const { relay, room, role } = this.connection.contact;
    const ws = new WebSocket(`${relayOrigin(relay)}/v1/link/${room}/${role}`);
    this.lastPong = Date.now();
    this.socket = ws;
    ws.binaryType = 'arraybuffer';
    ws.onclose = event => {
      if (this.socket !== ws) return;
      if (event.code === 4001 && !this.session) return this.stop('等待电脑超时，请确认电脑已开启共享。');
      this.retryConnection(ws);
    };
    ws.onmessage = ({ data }) => {
      if (this.stopped || this.socket !== ws) return;
      try {
        if (this.expired()) return this.stop('邀请已过期。');
        if (data === 'pong') { this.lastPong = Date.now(); return; }
        if (data === 'waiting') { this.reset('等待另一端上线'); return; }
        if (data === 'ready' && !this.exchange && !this.saving) {
          this.reset('正在验证');
          this.exchange = new Exchange(this.connection);
          const first = this.exchange.start();
          if (first) ws.send(first);
          return;
        }
        const exchange = this.exchange;
        if (!(data instanceof ArrayBuffer) || !exchange) throw new Error();
        const frame = new Uint8Array(data);
        if (exchange.authenticated) {
          this.receive(exchange, exchange.open(frame));
          return;
        }
        const response = exchange.advance(frame);
        if (response) ws.send(response);
        if (!exchange.authenticated) return;
        this.backoff = 1000;
        this.update({ status: '等待电脑确认', verification: exchange.verification });
        if (this.session && !this.connection.invite) void this.allow(exchange);
      } catch { this.stop('设备验证失败或消息无效，连接已关闭。'); }
    };
  }

  private write(message: object) {
    if (!this.exchange || !this.current(this.exchange) || this.socket!.bufferedAmount > 256 * 1024) {
      throw new Error('设备连接不可用。');
    }
    this.socket!.send(this.exchange.seal(message));
  }

  approve(verification: string) {
    const exchange = this.exchange;
    if (this.session && exchange?.authenticated && this.state.status === '等待电脑确认' &&
        verification === exchange.verification && this.connection.invite) void this.allow(exchange);
  }
  private async allow(exchange: Exchange) {
    if (this.saving || this.expired() || !this.current(exchange)) return;
    this.saving = true;
    try {
      const contact = { ...this.connection.contact, peer: exchange.peer };
      if (this.connection.invite) {
        await remember(contact, () => this.current(exchange) && !this.expired());
        this.connection = { contact };
        this.paired(contact);
      } else {
        const saved = await recall(contact.role);
        if (saved?.room !== contact.room || saved.peer !== contact.peer) throw new Error();
      }
      if (!this.current(exchange)) return;
      if (this.session) {
        this.write({ type: 'accepted' });
      } else {
        this.update({ status: '已连接', canSend: false, error: this.sendWarning() });
        this.write({ type: 'listening' });
      }
    } catch {
      if (this.current(exchange)) this.stop('设备记录无法保存或已经撤销，请重新配对。');
    } finally { this.saving = false; }
  }
  permission(canSend: boolean) {
    if (!this.session || this.state.status !== '已连接') return;
    this.permissionVersion++;
    this.update({ ...this.state, canSend });
    try { this.write({ type: 'permission', canSend }); }
    catch { this.stop('权限同步失败，连接已停止。'); }
  }
  private async refresh(exchange: Exchange) {
    if (this.inFlight === exchange || !this.session || !this.current(exchange)) return;
    this.inFlight = exchange;
    this.lastRead = Date.now();
    try {
      const snapshot = await readChat(this.session);
      if (!this.current(exchange)) return;
      if (JSON.stringify(snapshot) !== JSON.stringify(this.state.snapshot)) {
        this.write({ type: 'snapshot', snapshot });
        this.update({ ...this.state, snapshot });
      }
    } catch { if (this.current(exchange)) this.stop('无法读取指定会话，请检查电脑登录状态和会话。'); }
    finally { if (this.inFlight === exchange) this.inFlight = undefined; }
  }
  private async submit(exchange: Exchange, text: string) {
    if (!this.session) return;
    const version = this.permissionVersion;
    const authorized = () => this.current(exchange) && this.state.canSend === true && version === this.permissionVersion;
    let ok = false;
    if (authorized() && Date.now() - this.lastWrite > 2000) {
      this.lastWrite = Date.now();
      try { await sendChat(this.session, text, authorized); ok = true; }
      catch { /* Do not expose host errors or attempt a second submission. */ }
    }
    if (!this.current(exchange)) return;
    try { this.write({ type: 'receipt', ok }); }
    catch { this.stop('连接已中断。'); return; }
    if (ok) void this.refresh(exchange);
  }
  private receive(exchange: Exchange, msg: Record<string, unknown>) {
    if (msg.type === 'closed') return this.stop('另一端已停止共享。');
    if (!this.session && msg.type === 'accepted' && this.state.status === '等待电脑确认') {
      void this.allow(exchange);
      return;
    }
    if (this.session) {
      if (msg.type === 'listening' && this.state.status === '等待电脑确认' && !this.connection.invite && !this.saving) {
        this.update({ status: '已连接', canSend: false });
        void this.refresh(exchange);
        return;
      }
      if (this.state.status !== '已连接' || msg.type !== 'send' || typeof msg.text !== 'string') throw new Error();
      void this.submit(exchange, msg.text);
      return;
    }
    if (msg.type === 'snapshot' && this.state.status === '已连接') {
      const s = msg.snapshot as PairSnapshot;
      if (typeof s?.title !== 'string' || typeof s.busy !== 'boolean' || !Array.isArray(s.messages) ||
          s.messages.length > 20 || s.messages.some(m => typeof m.text !== 'string' || !['user', 'assistant'].includes(m.role))) throw new Error();
      this.update({ ...this.state, snapshot: s });
    } else if (msg.type === 'permission' && typeof msg.canSend === 'boolean' && this.state.status === '已连接') {
      this.update({ ...this.state, canSend: msg.canSend });
    } else if (msg.type === 'receipt' && this.state.pending) {
      this.update({ ...this.state, pending: false, sent: msg.ok === true ? Date.now() : undefined,
        error: msg.ok === true ? undefined : '未确认发送，请检查会话、权限和消息内容。' });
    } else throw new Error();
  }
  send(text: string) {
    if (this.session || this.state.status !== '已连接' || !this.state.canSend || this.state.pending || this.state.snapshot?.busy) return;
    try {
      this.write({ type: 'send', text });
      this.uncertain = false;
      this.sendingAt = Date.now();
      this.update({ ...this.state, pending: true, error: undefined });
    } catch { this.stop('设备已断开，发送结果未知。'); }
  }
  stop(error?: string, notify = false) {
    if (this.stopped) return;
    if (notify && this.exchange?.authenticated) {
      try { this.write({ type: 'closed' }); } catch { /* already offline */ }
    }
    this.stopped = true;
    window.clearTimeout(this.retry);
    window.clearInterval(this.timer);
    window.removeEventListener('online', this.wake);
    document.removeEventListener('visibilitychange', this.wake);
    this.socket?.close();
    this.reset('已停止', error);
  }
}
