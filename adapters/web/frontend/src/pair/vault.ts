import type { Contact, Role } from './noise';

// One pairing per role and browser profile. Store neither the invitation nor
// the host login. The wrapping key is non-extractable, scoped to this origin.
const encoder = new TextEncoder();
type Sealed = { key: CryptoKey; iv: Uint8Array; ciphertext: ArrayBuffer };

async function records<T>(mode: IDBTransactionMode, action: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open('clonoth.pair.v1', 1);
    open.onupgradeneeded = () => open.result.createObjectStore('devices');
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
  try {
    return await new Promise<T>((resolve, reject) => {
      const tx = db.transaction('devices', mode);
      const request = action(tx.objectStore('devices'));
      tx.oncomplete = () => resolve(request.result);
      tx.onabort = () => reject(tx.error);
    });
  } finally { db.close(); }
}

export async function remember(contact: Contact, stillPairing: () => boolean) {
  const key = await crypto.subtle.generateKey({ name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ciphertext = await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: encoder.encode(contact.role) },
    key, encoder.encode(JSON.stringify(contact)));
  // add rather than put: another tab may have paired in the meantime.
  await records('readwrite', store => {
    if (!stillPairing()) throw new Error('配对已取消或已过期。');
    return store.add({ key, iv, ciphertext }, contact.role);
  });
}

export async function recall(role: Role): Promise<Contact | undefined> {
  const record: Sealed | undefined = await records('readonly', store => store.get(role));
  if (!record) return;
  const plain = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: record.iv, additionalData: encoder.encode(role) },
    record.key, record.ciphertext);
  return JSON.parse(new TextDecoder().decode(plain));
}

export async function forget(role: Role) {
  await records('readwrite', store => store.delete(role));
}
