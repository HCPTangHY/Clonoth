import assert from 'node:assert/strict';
import { createInvite, Exchange, joinInvite, relayOrigin, type Connection } from '../src/pair/noise';

function connect(host: Connection, phone: Connection) {
  const a = new Exchange(host), b = new Exchange(phone);
  assert.equal(a.start(), undefined);
  assert.throws(() => b.seal({ type: 'send' }));
  const reply = a.advance(b.start()!);
  const proof = b.advance(reply!);
  assert.equal(a.authenticated, false);
  a.advance(proof!);
  assert.ok(a.authenticated && b.authenticated);
  assert.equal(a.peer, phone.contact.own);
  assert.equal(b.peer, host.contact.own);
  assert.equal(a.verification, b.verification);
  return { a, b };
}

const relay = 'wss://example.com';
for (const address of ['ws://example.com', 'https://example.com', `${relay}/room`, `${relay}?room=1`, 'wss://user@example.com']) {
  assert.throws(() => relayOrigin(address));
}
const host = createInvite(relay);
const code = host.invite!.code;
for (const input of ['', code + '|extra', code.replace(/\d{13}$/, '1000000000000'), code.replace('CL1', 'CL0')]) {
  assert.throws(() => joinInvite(input));
}
const phone = joinInvite(code);
const { a, b } = connect(host, phone);
const text = { type: 'send', text: '手机消息' };
const packet = b.seal(text);
assert.deepEqual(a.open(packet), text);
assert.throws(() => a.open(packet));
const tampered = a.seal({ type: 'snapshot' });
tampered[0] ^= 1;
assert.throws(() => b.open(tampered));
const savedHost = { contact: { ...host.contact, peer: phone.contact.own } };
const savedPhone = { contact: phone.contact };
const fresh = connect(savedHost, savedPhone);
assert.throws(() => fresh.a.open(packet));
assert.throws(() => connect(savedHost, { contact: joinInvite(code).contact }));
assert.throws(() => connect(host, joinInvite(code.replace(host.invite!.psk, createInvite(relay).invite!.psk))));
console.log('Invite checks, paired identity, encryption, integrity and replay checks passed');
