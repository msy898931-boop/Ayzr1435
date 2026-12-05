"""Web Push to the installed app -- with no third-party package.

Why this file exists at all: the desk is a zero-dependency repo (stdlib only,
`render.yaml` installs nothing), and Web Push normally means `pywebpush` +
`cryptography`. But the ONLY part of the protocol that needs real crypto is
VAPID, which is an ES256 JWT over the push service's origin. So this module
signs that JWT with P-256 ECDSA written out in plain Python, and sends an
EMPTY push. An empty payload skips RFC 8291 encryption entirely -- the worker
gets a `push` event with no data, wakes up, and fetches `/notify.json` itself
with the gate cookie. That is not a shortcut around security: there is nothing
to encrypt when the message is "go look", and the numbers still travel over
TLS from the server the browser already trusts.

The key is DERIVED from the gate password rather than stored. A free Render
container has no disk, so a random key generated at boot would invalidate every
subscription on each restart -- and every subscription would have to be made
again by hand, on a phone, by the owner. Deriving it means a restart is
invisible. Changing the password rotates the key, and the browser's old
subscription then gets 403/410 and is pruned, which is the right failure.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path(__file__).resolve().parent
DATA = HOME / "data"
SUBS_PATH = DATA / "push_subs.json"

# How long the push service keeps a tickle it cannot deliver right now. A trade
# alert is worthless after the move is over, so this is minutes, not hours.
TTL = 600
TIMEOUT = 10

# ---- P-256 -----------------------------------------------------------------
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _inv(x: int, m: int = P) -> int:
    return pow(x, -1, m)


def _add(p1, p2):
    """Point addition on the short Weierstrass curve; None is the identity."""
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1 + A) * _inv(2 * y1) % P
    else:
        lam = (y2 - y1) * _inv(x2 - x1) % P
    x3 = (lam * lam - x1 - x2) % P
    return (x3, (lam * (x1 - x3) - y1) % P)


def _mul(k: int, pt):
    out = None
    addend = pt
    while k:
        if k & 1:
            out = _add(out, addend)
        addend = _add(addend, addend)
        k >>= 1
    return out


G = (GX, GY)


def _rfc6979_k(d: int, digest: bytes) -> int:
    """Deterministic nonce (RFC 6979 3.2). A repeated k leaks the private key,
    so this must never come from `random`."""
    x = d.to_bytes(32, "big")
    h = (int.from_bytes(digest, "big") % N).to_bytes(32, "big")
    v = b"\x01" * 32
    k = b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, "big")
        if 1 <= cand < N:
            return cand
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def sign_es256(d: int, msg: bytes) -> bytes:
    """ECDSA over P-256/SHA-256, returned as the 64-byte r||s JWS wants."""
    digest = hashlib.sha256(msg).digest()
    z = int.from_bytes(digest, "big")
    while True:
        k = _rfc6979_k(d, digest)
        r = _mul(k, G)[0] % N
        if r == 0:
            continue
        s = _inv(k, N) * (z + r * d) % N
        if s == 0:
            continue
        # Low-S: some verifiers reject the high half, and it leaks nothing.
        if s > N // 2:
            s = N - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64u_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def derive_key(secret: str) -> int:
    """A stable private scalar for this desk. Same password -> same key, so a
    restart does not orphan the subscriptions already on the owner's phone."""
    if not secret:
        return 0
    d = int.from_bytes(
        hmac.new(secret.encode(), b"marketdesk-vapid", hashlib.sha256).digest(),
        "big") % (N - 1) + 1
    return d


def public_key(d: int) -> str:
    """The `k=` of the VAPID header: the uncompressed point, base64url."""
    if not d:
        return ""
    x, y = _mul(d, G)
    return _b64u(b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big"))


def _jwt(d: int, audience: str) -> str:
    header = _b64u(json.dumps({"typ": "JWT", "alg": "ES256"},
                              separators=(",", ":")).encode())
    claims = _b64u(json.dumps({"aud": audience, "exp": _now() + 12 * 3600,
                               "sub": "mailto:desk@localhost"},
                              separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode()
    return f"{header}.{claims}.{_b64u(sign_es256(d, signing_input))}"


def _now() -> int:
    return int(time.time())


# ---- subscriptions ---------------------------------------------------------
_LOCK = threading.Lock()


def load_subs() -> list[dict]:
    try:
        blob = json.loads(SUBS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(blob, list):
        return []
    out = []
    for s in blob:
        if isinstance(s, dict) and s.get("endpoint"):
            out.append(s)
    return out


def save_subs(subs: list[dict]) -> None:
    """One entry per endpoint: re-subscribing the same phone must not create a
    second row that would then deliver every alert twice."""
    seen: dict[str, dict] = {}
    for s in subs:
        seen[s["endpoint"]] = s
    body = json.dumps(list(seen.values()), ensure_ascii=False, indent=1)
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        SUBS_PATH.write_text(body, encoding="utf-8")
    except OSError:
        pass


def add_sub(sub: dict) -> int:
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        return len(load_subs())
    keys = sub.get("keys") or {}
    if not keys.get("p256dh") or not keys.get("auth"):
        return len(load_subs())
    with _LOCK:
        subs = [s for s in load_subs() if s["endpoint"] != sub["endpoint"]]
        subs.append({"endpoint": sub["endpoint"], "keys": keys,
                     "ua": str(sub.get("ua") or "")[:120],
                     "added": _now()})
        save_subs(subs)
        return len(subs)


def remove_sub(endpoint: str) -> None:
    with _LOCK:
        save_subs([s for s in load_subs() if s["endpoint"] != endpoint])


def push_one(sub: dict, d: int) -> bool:
    """Send one empty push. True when the service accepted it."""
    from urllib.parse import urlparse
    endpoint = sub["endpoint"]
    aud = "{0.scheme}://{0.netloc}".format(urlparse(endpoint))
    req = urllib.request.Request(endpoint, data=b"", method="POST")
    req.add_header("Authorization", f"vapid t={_jwt(d, aud)}, k={public_key(d)}")
    req.add_header("TTL", str(TTL))
    req.add_header("Content-Length", "0")
    req.add_header("Urgency", "high")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            return 200 <= res.status < 300
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            remove_sub(endpoint)      # the phone uninstalled or revoked
        return False
    except Exception:  # noqa: BLE001 - one dead endpoint must not stop the rest
        return False


def notify_all(secret: str) -> int:
    """Wake every subscribed phone. Returns how many the service accepted."""
    d = derive_key(secret)
    if not d:
        return 0
    subs = load_subs()
    if not subs:
        return 0
    ok = 0
    for s in subs:
        if push_one(s, d):
            ok += 1
    return ok


def notify_async(secret: str) -> None:
    """Fire and forget: the desk's cycle must never wait on a phone."""
    if not secret or not load_subs():
        return
    threading.Thread(target=notify_all, args=(secret,), daemon=True).start()
