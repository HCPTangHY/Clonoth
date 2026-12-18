"""Clonoth instance/v3 client transport; no browser login or admin API access."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re

import httpx
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey
from noise.connection import NoiseConnection

_AUTH_LIMIT = 16_384
_CHUNK = 59_999
_MAX_MESSAGE = 32 * 1024 * 1024


async def _post(url: str, packet: bytes) -> bytes:
    if len(packet) > _AUTH_LIMIT:
        raise ValueError("Worker authentication packet too large")
    async with httpx.AsyncClient(trust_env=False, timeout=12, follow_redirects=False) as client:
        async with client.stream("POST", url, content=packet, headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code != 200:
                raise ConnectionError("Relay authentication unavailable")
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > _AUTH_LIMIT:
                    raise ValueError("Relay response too large")
                body.extend(chunk)
            return bytes(body)


async def authenticate(base: str, identity: str, token: str) -> tuple[str, NoiseConnection]:
    # Mirrors adapters/web/frontend/src/api/instance.ts. Authenticate the host
    # and bind both handshake flights before sending the encrypted credential.
    url = "http" + base[2:] + "/auth"
    kem = MLKEM768PrivateKey.generate()
    hello = b"\x01" + kem.public_key().public_bytes_raw()
    async with asyncio.timeout(24):
        reply = await _post(url, hello)
        if len(reply) != 6413:
            raise ValueError("Invalid Clonoth challenge")
        challenge, public = reply[:16], reply[16:1968]
        ciphertext, first, signature = reply[1968:3056], reply[3056:3104], reply[3104:]
        digest = base64.b32encode(hashlib.sha256(public).digest()).decode().rstrip("=").lower()
        if digest != identity:
            raise ValueError("Unexpected Clonoth instance identity")
        prologue = b"clonoth/instance/v3" + hello + challenge + public + ciphertext
        MLDSA65PublicKey.from_public_bytes(public).verify(signature, prologue + first)
        channel = NoiseConnection.from_name(b"Noise_NNpsk0_25519_ChaChaPoly_BLAKE2s")
        channel.set_as_responder()
        channel.set_prologue(prologue)
        channel.set_psks(psk=kem.decapsulate(ciphertext))
        channel.start_handshake()
        if channel.read_message(first):
            raise ValueError("Unexpected handshake data")
        second = bytes(channel.write_message())
        message = json.dumps({"type": "worker_auth", "token": token}).encode()
        sealed = await _post(url, b"\x02" + challenge + second + channel.encrypt(message))
        auth = json.loads(channel.decrypt(sealed))
        ticket = auth.get("ticket") if isinstance(auth, dict) and auth.get("ok") is True else None
        if not isinstance(ticket, str) or not re.fullmatch("[0-9a-f]{64}", ticket):
            raise PermissionError("Worker authentication rejected")
        return ticket, channel


class RelaySocket:
    """Present the same message interface as a direct Worker WebSocket."""

    def __init__(self, wire, channel: NoiseConnection):
        self.wire = wire
        self.channel = channel
        self.lock = asyncio.Lock()

    async def send(self, message: str) -> None:
        data = message.encode()
        if not data or len(data) > _MAX_MESSAGE:
            raise ValueError("Invalid Worker message size")
        # Tool calls, cancellation and heartbeat writers must never interleave.
        async with self.lock:
            try:
                for offset in range(0, len(data), _CHUNK):
                    last = int(offset + _CHUNK >= len(data))
                    frame = bytes([last]) + data[offset:offset + _CHUNK]
                    await self.wire.send(self.channel.encrypt(frame))
            except BaseException:
                # A partially delivered message cannot be resumed safely.
                await self.wire.close()
                raise

    async def recv(self) -> bytes:
        data = bytearray()
        while True:
            packet = await self.wire.recv()
            if not isinstance(packet, bytes) or not 18 <= len(packet) <= _CHUNK + 17:
                raise ValueError("Invalid relay frame")
            frame = self.channel.decrypt(packet)
            if frame[0] not in (0, 1) or len(data) + len(frame) - 1 > _MAX_MESSAGE:
                raise ValueError("Invalid Worker fragment")
            data.extend(frame[1:])
            if frame[0]:
                return bytes(data)

    async def __aiter__(self):
        while True:
            yield await self.recv()
