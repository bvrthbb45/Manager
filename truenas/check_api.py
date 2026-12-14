#!/usr/bin/env python3
"""בדיקת תאימות (קריאה בלבד): מוודא שה-API של ה-TrueNAS שלך תומך בשיטות ש-TNWatch משתמש בהן.

שימוש (PowerShell):
    pip install websockets
    $env:TRUENAS_API_KEY = "המפתח"
    python check_api.py wss://192.168.1.10/api/current

לא משנה שום דבר ב-NAS - רק קוראת. אם התעודה חתומה עצמית, התעודה לא נבדקת.
"""
import json
import os
import ssl
import sys

from websockets.sync.client import connect

READ_ONLY = ["core.ping", "system.boot_id", "pool.query", "app.query", "alert.list",
             "update.status", "core.get_jobs"]
ARGS = {"core.get_jobs": [[["id", "=", 0]]]}


def main():
    if len(sys.argv) < 2 or not sys.argv[1].startswith("wss://"):
        sys.exit("usage: python check_api.py wss://<NAS-IP>/api/current")
    key = os.environ.get("TRUENAS_API_KEY") or sys.exit("set $env:TRUENAS_API_KEY first")
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ws = connect(sys.argv[1], ssl=ctx, open_timeout=15, max_size=None)
    n = 0
    # (החיבור נסגר ביציאת התהליך; אין צורך ב-context manager בסקריפט קצר)

    def rpc(method, params=None):
        nonlocal n
        n += 1
        ws.send(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or []}))
        while True:
            m = json.loads(ws.recv(timeout=30))
            if m.get("id") == n:
                if "error" in m:
                    raise RuntimeError(str(m["error"].get("message") or m["error"])[:200])
                return m.get("result")

    print("login:", "OK" if rpc("auth.login_with_api_key", [key]) is True else "FAILED")
    for method in READ_ONLY:
        try:
            r = rpc(method, ARGS.get(method))
            sample = r[0] if isinstance(r, list) and r else r
            keys = sorted(sample)[:12] if isinstance(sample, dict) else sample
            print(f"OK    {method}  ->  {keys}")
        except Exception as e:  # noqa
            print(f"FAIL  {method}  ->  {e}")


if __name__ == "__main__":
    main()
