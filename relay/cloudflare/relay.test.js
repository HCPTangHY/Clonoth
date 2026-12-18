// Run with the local workerd instance started by `npm run dev`.
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { on, once } from 'node:events';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';
import WebSocket from 'ws';

const room = () => randomBytes(32).toString('base64url');
const base = 'ws://127.0.0.1:8791/v1/link/';

async function connect(t, url, protocols = []) {
  const socket = new WebSocket(url, protocols, { handshakeTimeout: 3000 });
  const incoming = on(socket, 'message');
  await once(socket, 'open');
  t.after(() => socket.terminate());
  const next = async () => {
    const { value: [data, binary] } = await incoming.next();
    return binary ? data : data.toString();
  };
  return { socket, next };
}

async function join(t, id, role, greeting) {
  const peer = await connect(t, `${base}${id}/${role}`);
  assert.equal(await peer.next(), greeting);
  return peer;
}

async function rejectUpgrade(path, status, root = base, protocols = []) {
  const ws = new WebSocket(`${root}${path}`, protocols, { handshakeTimeout: 3000 });
  await assert.rejects(once(ws, 'open'), new RegExp(`server response: ${status}`));
}

test('strict routing and no replacement of active sockets', { timeout: 5000 }, async t => {
  const id = room();
  for (const path of [`${id}/observer`, `${id}/host?url=test`, `${id}0/host`, 'abc/phone']) {
    await rejectUpgrade(path, 404);
  }
  const r = await fetch(`http://127.0.0.1:8791/v1/link/${id}/phone`);
  assert.equal(r.status, 426);
  const phone = await join(t, id, 'phone', 'waiting');
  await rejectUpgrade(`${id}/phone`, 409);
  const host = await join(t, id, 'host', 'ready');
  assert.equal(await phone.next(), 'ready');
  await rejectUpgrade(`${id}/host`, 409);
  phone.socket.send('ping');
  assert.equal(await phone.next(), 'pong');
  const ciphertext = randomBytes(65_535);
  phone.socket.send(ciphertext);
  assert.deepEqual(await host.next(), ciphertext);
});

test('separate rooms, disconnects and no replay into a new pairing', { timeout: 5000 }, async t => {
  const id = room(), different = room();
  const host = await join(t, id, 'host', 'waiting');
  const other = await join(t, different, 'phone', 'waiting');
  let phone = await join(t, id, 'phone', 'ready');
  assert.equal(await host.next(), 'ready');
  for (let i = 0; i < 4; i++) {
    phone.socket.close();
    assert.equal(await host.next(), 'waiting');
    host.socket.send(randomBytes(32));
    host.socket.send('ping');
    assert.equal(await host.next(), 'pong');
    phone = await join(t, id, 'phone', 'ready');
    assert.equal(await host.next(), 'ready');
    const payload = randomBytes(32);
    host.socket.send(payload);
    assert.deepEqual(await phone.next(), payload);
  }
  host.socket.terminate();
  assert.equal(await phone.next(), 'waiting');
  other.socket.send('ping');
  assert.equal(await other.next(), 'pong');
});

test('invalid frames and rate violations disconnect only the sender', { timeout: 6000 }, async t => {
  const id = room();
  const host = await join(t, id, 'host', 'waiting');
  for (const [frame, code, count] of [['ready', 1003, 1], [Buffer.alloc(0), 1003, 1],
    [Buffer.alloc(65_536), 1009, 1], [Buffer.alloc(1), 1008, 257]]) {
    const phone = await join(t, id, 'phone', 'ready');
    assert.equal(await host.next(), 'ready');
    const closed = once(phone.socket, 'close');
    for (let i = 0; i < count; i++) phone.socket.send(frame);
    assert.equal((await closed)[0], code);
    for (let i = 1; i < count; i++) assert.deepEqual(await host.next(), frame);
    assert.equal(await host.next(), 'waiting');
  }
});

test('idle unpaired phone expires', { skip: !process.env.TEST_EXPIRY, timeout: 75_000 }, async t => {
  const phone = await join(t, room(), 'phone', 'waiting');
  const closed = once(phone.socket, 'close');
  await sleep(1000);
  assert.equal(phone.socket.readyState, WebSocket.OPEN);
  assert.equal((await closed)[0], 4001);
});

const instanceBase = 'ws://127.0.0.1:8791/v3/instance/';
const instance = () => instanceBase + Array.from(randomBytes(51), n => 'abcdefghijklmnopqrstuvwxyz234567'[n % 32]).join('') + (randomBytes(1)[0] % 2 ? 'a/' : 'q/');

const authUrl = url => url.replace('ws:', 'http:') + 'auth';
const packet = (step, size = step === 1 ? 1185 : 82) => Buffer.concat([Buffer.from([step]), randomBytes(size - 1)]);
const auth = (url, body, headers) => fetch(authUrl(url), { method: 'POST', body, headers });
const reply = (host, frame, status, ...data) => host.socket.send(Buffer.concat([
  frame.subarray(0, 4), Buffer.from([status]), ...data,
]));

// A mock host accepts the encrypted second step and supplies its ticket to
// both peers. The relay must remove the clear copy from the HTTP body.
async function issue(url, host) {
  const data = packet(2);
  const result = auth(url, data);
  const frame = await host.next();
  assert.deepEqual(frame.subarray(4), data);
  const tag = frame.readUInt32BE();
  assert.ok(tag > 0x8000_0000);
  const ticket = randomBytes(32), encrypted = randomBytes(210);
  reply(host, frame, 1, ticket, encrypted);
  const response = await result;
  assert.equal(response.status, 200);
  assert.deepEqual(Buffer.from(await response.arrayBuffer()), encrypted);
  return { id: tag - 0x8000_0000, protocols: ['clonoth.v3', 'ticket.' + ticket.toString('hex')] };
}

async function admit(t, url, host) {
  const { id, protocols } = await issue(url, host);
  const client = await connect(t, url + 'client', protocols);
  assert.equal(client.socket.protocol, 'clonoth.v3');
  return { ...client, id };
}

test('v3 rejects prior instance routes and noncanonical fingerprint padding', async () => {
  for (const old of ['v1', 'v2']) {
    const url = instance().replace('/v3/', `/${old}/`);
    await rejectUpgrade('host', 404, url);
    await rejectUpgrade('client', 404, url);
    assert.equal((await auth(url, packet(1))).status, 404);
  }
  await rejectUpgrade('b'.repeat(52) + '/host', 404, instanceBase);
});

test('auth POST validates binary messages, headers, responses and request tags', { timeout: 7000 }, async t => {
  const url = instance();
  assert.equal((await auth(url, packet(1))).status, 503);
  const host = await connect(t, url + 'host');
  assert.equal((await fetch(authUrl(url))).status, 405);
  const preflight = await fetch(authUrl(url), { method: 'OPTIONS' });
  assert.equal(preflight.status, 204);
  assert.equal(preflight.headers.get('access-control-allow-methods'), 'POST');
  for (const data of [packet(1, 49), packet(1, 1184), packet(1, 1186), packet(2, 34), packet(2, 81), packet(3)]) {
    assert.equal((await auth(url, data)).status, 400);
  }
  assert.equal((await auth(url, packet(2, 16_385))).status, 413);
  for (const name of ['Authorization', 'Cookie']) {
    assert.equal((await auth(url, packet(1), { [name]: 'unexpected' })).status, 400);
  }
  let previous = 0x8000_0000;
  for (const [data, code, status, size] of [
    [packet(1), 0, 200, 6413], [packet(1), 0, 502, 64], [packet(1), 0, 502, 6412], [packet(1), 0, 502, 6414],
    [packet(2), 0, 200, 49], [packet(2), 0, 502, 16_385], [packet(2), 1, 502, 32 + 16_385],
    [packet(2, 16_384), 2, 400, 0], [packet(1), 3, 429, 0], [packet(1), 1, 502, 96],
  ]) {
    const request = auth(url, data);
    const frame = await host.next();
    assert.deepEqual(frame.subarray(4), data);
    assert.equal(frame.readUInt32BE(), ++previous);
    const answer = randomBytes(size);
    reply(host, frame, code, answer);
    const response = await request;
    assert.equal(response.status, status);
    assert.equal(response.headers.get('cache-control'), 'no-store');
    assert.equal(response.headers.get('access-control-allow-origin'), '*');
    assert.equal(response.headers.has('access-control-allow-credentials'), false);
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), status === 200 ? answer : Buffer.alloc(0));
    if (code === 1) await rejectUpgrade('client', 401, url, ['clonoth.v3', 'ticket.' + answer.subarray(0, 32).toString('hex')]);
  }
});

test('only one concurrent upgrade can consume a ticket and it stays bound to the host', { timeout: 7000 }, async t => {
  const url = instance(), other = instance();
  const host = await connect(t, url + 'host');
  await connect(t, other + 'host');
  const { protocols, id } = await issue(url, host);
  await rejectUpgrade('client', 401, other, protocols);
  for (const invalid of [[], ['clonoth.v3'], ['clonoth.v2', protocols[1]], ['other', protocols[1]], [...protocols, 'extra'],
    [protocols[0], protocols[1].toUpperCase()]]) await rejectUpgrade('client', 401, url, invalid);
  const attempts = await Promise.allSettled([connect(t, url + 'client', protocols), connect(t, url + 'client', protocols)]);
  assert.equal(attempts.filter(r => r.status === 'fulfilled').length, 1);
  assert.match(attempts.find(r => r.status === 'rejected').reason.message, /server response: 401/);
  const client = attempts.find(r => r.status === 'fulfilled').value;
  client.socket.send(randomBytes(18));
  assert.equal((await host.next()).readUInt32BE(), id);
  client.socket.close();
  assert.equal((await host.next()).readUInt32BE(), id);
  await rejectUpgrade('client', 401, url, protocols);
  const unused = await issue(url, host);
  host.socket.close();
  await once(host.socket, 'close');
  await connect(t, url + 'host');
  await rejectUpgrade('client', 401, url, unused.protocols);
});

test('concurrent auth is bounded and host disconnect releases outstanding requests', { timeout: 6500 }, async t => {
  const url = instance();
  const host = await connect(t, url + 'host');
  const calls = Array.from({ length: 12 }, () => auth(url, packet(1)));
  const ids = new Set();
  for (let i = 0; i < calls.length; i++) ids.add((await host.next()).readUInt32BE());
  assert.equal(ids.size, 12);
  const limited = await auth(url, packet(1), {
    'CF-Connecting-IP': '192.0.2.76', 'X-Relay-IP': '192.0.2.76', 'X-Forwarded-For': '192.0.2.76',
  });
  assert.equal(limited.status, 429);
  host.socket.close();
  for (const response of await Promise.all(calls)) assert.equal(response.status, 503);
  const next = await connect(t, url + 'host');
  await admit(t, url, next);
});

test('auth response expires after ten seconds, including late ticket grants', { timeout: 15_000 }, async t => {
  const url = instance();
  const host = await connect(t, url + 'host');
  const request = auth(url, packet(2));
  const frame = await host.next();
  assert.equal((await request).status, 504);
  const token = randomBytes(32);
  reply(host, frame, 1, token, randomBytes(48));
  await rejectUpgrade('client', 401, url, ['clonoth.v3', 'ticket.' + token.toString('hex')]);
});

test('at most 32 pending tickets per host, with no eviction of unexpired tickets', { timeout: 8000 }, async t => {
  const url = instance();
  const host = await connect(t, url + 'host');
  const first = await issue(url, host);
  for (let i = 1; i < 32; i++) await issue(url, host);
  const overflow = auth(url, packet(2));
  reply(host, await host.next(), 1, randomBytes(32), randomBytes(48));
  assert.equal((await overflow).status, 429);
  await connect(t, url + 'client', first.protocols);
  await admit(t, url, host);
});

test('auth ticket expires after thirty seconds', { skip: !process.env.TEST_EXPIRY, timeout: 40_000 }, async t => {
  const url = instance();
  const host = await connect(t, url + 'host');
  const { protocols } = await issue(url, host);
  const second = await issue(url, host);
  await sleep(13_000);
  await connect(t, url + 'client', second.protocols);
  await sleep(17_100);
  await rejectUpgrade('client', 401, url, protocols);
  await admit(t, url, host);
});

test('instance admission, 12 independent clients and exact binary framing', { timeout: 9000 }, async t => {
  const url = instance();
  for (const path of ['phone', 'client?x=1', 'host/', '']) await rejectUpgrade(path, 404, url);
  for (const bad of ['a'.repeat(51), 'B'.repeat(52), '8'.repeat(52), 'a'.repeat(53)]) {
    await rejectUpgrade(`${bad}/host`, 404, instanceBase);
  }
  await rejectUpgrade('client', 503, url);
  const host = await connect(t, url + 'host');
  await rejectUpgrade('host', 409, url);
  const clients = [];
  for (let i = 0; i < 12; i++) clients.push(await admit(t, url, host));
  await rejectUpgrade('client', 429, url, (await issue(url, host)).protocols);
  const ids = new Set();
  for (const client of clients) {
    const data = randomBytes(60_016);
    client.socket.send(data);
    const frame = await host.next();
    const id = frame.readUInt32BE();
    assert.equal(id, client.id);
    assert.ok(id && !ids.has(id));
    ids.add(id);
    assert.deepEqual(frame.subarray(4), data);
    host.socket.send(frame);
    assert.deepEqual(await client.next(), data);
  }
  host.socket.send('ping');
  assert.equal(await host.next(), 'pong');
  clients[0].socket.send('ping');
  assert.equal(await clients[0].next(), 'pong');
});

test('instance close notifications, no reuse or cross-instance delivery', { timeout: 7000 }, async t => {
  const url = instance(), other = instance();
  const host = await connect(t, url + 'host'), second = await connect(t, other + 'host');
  const outsider = await admit(t, other, second);
  let stale;
  for (let i = 0; i < 4; i++) {
    const client = await admit(t, url, host);
    client.socket.send(Buffer.from([1, 2, 3, 4]));
    const frame = await host.next();
    assert.deepEqual(frame.subarray(4), Buffer.from([1, 2, 3, 4]));
    if (stale) {
      assert.notEqual(stale.readUInt32BE(), frame.readUInt32BE());
      host.socket.send(stale);
    }
    stale = frame;
    const reply = randomBytes(43);
    host.socket.send(Buffer.concat([frame.subarray(0, 4), reply]));
    assert.deepEqual(await client.next(), reply);
    const closed = once(client.socket, 'close');
    if (i % 2) host.socket.send(frame.subarray(0, 4));
    else client.socket.close();
    await closed;
    assert.deepEqual(await host.next(), frame.subarray(0, 4));
  }
  for (const peer of [outsider, second]) {
    peer.socket.send('ping');
    assert.equal(await peer.next(), 'pong');
  }
});

test('host replacement closes old clients and isolates generations', { timeout: 7000 }, async t => {
  const url = instance();
  let host = await connect(t, url + 'host');
  for (let i = 0; i < 3; i++) {
    const client = await admit(t, url, host);
    const data = randomBytes(64);
    client.socket.send(data);
    assert.deepEqual((await host.next()).subarray(4), data);
    const closed = once(client.socket, 'close');
    host.socket.close();
    await once(host.socket, 'close');
    host = await connect(t, url + 'host');
    await closed;
    host.socket.send('ping');
    assert.equal(await host.next(), 'pong');
  }
});

test('instance rejects malformed and oversized frames and throttles senders', { timeout: 9000 }, async t => {
  const url = instance();
  const host = await connect(t, url + 'host');
  for (const [frame, code, count] of [['client', 1003, 1], [Buffer.alloc(0), 1003, 1],
    [Buffer.alloc(60_017), 1009, 1], [Buffer.alloc(1), 1008, 513]]) {
    const client = await admit(t, url, host);
    const closed = once(client.socket, 'close');
    for (let i = 0; i < count; i++) client.socket.send(frame);
    assert.equal((await closed)[0], code);
    for (let i = 1; i < count; i++) assert.equal((await host.next()).length, 5);
    assert.equal((await host.next()).length, 4);
  }
  for (const [frame, code] of [[Buffer.alloc(3), 1003], [Buffer.alloc(4), 1003], [Buffer.alloc(60_021), 1009]]) {
    const sender = await connect(t, instance() + 'host');
    const closed = once(sender.socket, 'close');
    sender.socket.send(frame);
    assert.equal((await closed)[0], code);
  }
});
