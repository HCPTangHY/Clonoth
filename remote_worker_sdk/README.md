# Clonoth Remote Worker SDK

This package contains a small Python SDK for connecting a remote worker to the Clonoth Supervisor broker.

## Install

```bash
cd remote_worker_sdk
python3.11 -m pip install -e .
# Optional: connect through a cln3 instance relay.
python3.11 -m pip install -e '.[relay]'
```

## Basic usage

```python
import asyncio
import os
from clonoth_remote_worker import RemoteWorker

worker = RemoteWorker(
    worker_id="win-pc-01",
    namespace="example",
    # Set only for first enrolment; subsequent starts can use the cached credential.
    token=os.environ.get("CLONOTH_WORKER_TOKEN", ""),
    worker_name="Windows PC",
    max_concurrency=1,
)

@worker.tool("ping", "Return a health message.")
async def ping(args):
    return {"ok": True, "data": {"result": "pong"}}

asyncio.run(worker.run(os.environ.get("CLONOTH_SUPERVISOR_URL", "http://127.0.0.1:8765")))
```

## Authentication

On the Supervisor, enable new Worker registrations and generate a **Worker join key**. The Worker is a standalone tool package: choose a stable `worker_id` and `namespace`, declare tools with `@worker.tool`, and start it with the Supervisor address and join key (`cln_join_…`). Do not use the Admin Token, a browser JWT, a query parameter or a password in a URL. Send secrets through a protected environment or secret manager; never commit them.

1. On first successful registration the SDK saves the issued device credential (`cln_dev_…`) **before serving calls**. The join key itself is not saved. Remove it from the environment afterwards. Closing new registrations or changing the join key does not revoke existing device credentials.
2. Restart with the same address, ID and namespace, without setting `CLONOTH_WORKER_TOKEN`. Credentials are stored separately by canonical target, ID and namespace in `~/.clonoth/workers/<digest>.json`. For a service or container use `credential_path=...` to choose a persistent, private file for that identity. Files are created atomically (0600 on POSIX; restrict the directory ACL on Windows). Do not share one file across different identities.
3. The cached device credential takes precedence over a supplied join key. A rejected, revoked or corrupted credential never triggers automatic re-enrolment. On credential loss, resolve the previous registration with the Supervisor operator before explicitly enrolling a new identity. If a shared key is exposed, rotate it as well as revoking the affected device.
4. Select the Worker in session settings unless the instance has made it globally available. Review tool changes and disabled tools on the Supervisor. An authenticated connection alone does not grant a session access.

Legacy `data/remote_workers.yaml` tokens and explicitly supplied device tokens are still used directly, without reading or writing the join cache. Managed namespaces (such as Computer Use) keep their own registration and consent rules.

## Connection addresses

`await worker.run(address)` accepts the same address on every launch:

- Direct: `https://clonoth.example.com` or `wss://clonoth.example.com`, using `/v1/ws/worker`. Plain `http://` and `ws://` are restricted to loopback and private IP literals. They do not protect credentials from observers; use TLS outside a trusted local environment.
- Relay: copy the **entire** `https://cln3-<fingerprint>.<relay>.invalid` address from the host's remote access settings. Use a trusted source for this address. Install the `relay` extra and use a Supervisor that supports Worker admission over v3. The SDK verifies the host identity and signature before sending any credentials, requests a one-use ticket over the encrypted Worker channel and uses the existing instance relay. It never resolves `.invalid` in DNS or falls back to a browser login. A Worker connection uses one relay client slot.

Both transports carry the same Worker protocol and tool declarations. Changing from direct to relay is a different cache scope; explicitly supply a matching device credential if migrating a registered Worker.

## Protocol behavior

The SDK sends a `hello` message after connecting, keeps a heartbeat loop running, dispatches `tool_call` messages to functions registered with `@worker.tool(...)`, and cancels in-flight asyncio tasks when Supervisor sends `cancel_tool_call`.

## Computer Use

The [Computer Use plugin](../plugins/computer_use/README.md) owns the `computer` namespace, its trusted schemas, device confirmation and desktop dependencies. The old `workers/computer_use.py` and `examples/computer_use.py` commands forward to its worker when run in a full checkout. Install `plugins/computer_use/requirements.txt` for standalone operation.

The optional `on_control`, `on_disconnect` and `authorize` callbacks let a managed worker handle host requests separately from model calls, discard per-connection state and check each invocation locally.
