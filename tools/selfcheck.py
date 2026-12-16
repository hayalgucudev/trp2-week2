"""
selfcheck.py - test your PUBLIC address the way Sim Hours will, before you register or run anything.

    python tools/selfcheck.py https://your-address.trycloudflare.com whsec_YOUR_SECRET

Sim Hours signs every call with Standard Webhooks headers (webhook-id, webhook-timestamp, webhook-signature).
This sends a correctly signed describe (should answer 200), a tampered one (should be 401), and an unsigned one (401).
"""
import base64
import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.request
import uuid


def post(url, body, headers):
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def signed(secret: str, body: bytes, tamper=False) -> dict:
    key = base64.b64decode(secret[6:] if secret.startswith("whsec_") else secret)
    wid, ts = "msg_" + uuid.uuid4().hex, int(time.time())
    mac = hmac.new(key, f"{wid}.{ts}.".encode() + body, hashlib.sha256).digest()
    sig = base64.b64encode(mac).decode()
    if tamper:
        sig = "AAAA" + sig[4:]
    return {"webhook-id": wid, "webhook-timestamp": str(ts), "webhook-signature": "v1," + sig}


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    base, secret = sys.argv[1].rstrip("/"), sys.argv[2]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "describe", "arguments": {}}}).encode()
    c1, t1 = post(base + "/", body, signed(secret, body))
    print("signed describe   ->", c1, t1[:160])
    c2, _ = post(base + "/", body, signed(secret, body, tamper=True))
    print("tampered describe ->", c2, "(401 is correct)")
    c3, _ = post(base + "/", body, {})
    print("unsigned describe ->", c3, "(401 is correct)")
    ok = c1 == 200 and c2 == 401 and c3 == 401
    print("\nRESULT:", "front door is healthy" if ok else "something is wrong - read the lines above")


main()
