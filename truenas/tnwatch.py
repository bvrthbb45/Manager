#!/usr/bin/env python3
"""TNWatch - סוכן ניטור ותחזוקה ל-TrueNAS (SCALE 25.04+), התראות ואישורים דרך טלגרם.

מתחבר ל-API של TrueNAS (JSON-RPC 2.0 מעל WebSocket מוצפן) ומנטר:
  * בריאות מאגרי ZFS (pool) וקיבולת
  * התראות המערכת של TrueNAS (כולל SMART, דיסקים, scrub, שירותים)
  * אפליקציות (Docker apps) - נפילה / עצירה
  * זמינות ה-NAS עצמו, ואתחול מחדש
  * עדכוני מערכת ועדכוני אפליקציות - רצים רק אחרי שאתה לוחץ "אשר" בטלגרם

תלות: pip install websockets   (Python 3.9+)
"""
import hashlib
import json
import logging
import os
import ssl
import sys
import threading
import time
import urllib.request

from websockets.sync.client import connect

log = logging.getLogger("tnwatch")
LEVELS = ["INFO", "NOTICE", "WARNING", "ERROR", "CRITICAL", "ALERT", "EMERGENCY"]


# ---------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = int(chat_id)

    def call(self, method, _http_timeout=20, **params):
        req = urllib.request.Request(f"{self.base}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=_http_timeout) as r:
            return json.load(r).get("result")

    def send(self, text, buttons=None):
        params = {"chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [buttons]}
        for attempt in range(3):
            try:
                return self.call("sendMessage", **params)
            except Exception as e:  # noqa
                log.warning("telegram send failed (%s)", e)
                time.sleep(2 ** attempt)

    def edit(self, message_id, text):
        try:
            self.call("editMessageText", chat_id=self.chat_id, message_id=message_id, text=text[:4000])
        except Exception as e:  # noqa
            log.warning("telegram edit failed (%s)", e)

    def updates(self, offset):
        params = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", _http_timeout=70, **params) or []


# ----------------------------------------------------------------- TrueNAS
class TrueNAS:
    """לקוח JSON-RPC סינכרוני, חוט אחד בכל רגע (נעילה), עם חיבור מחדש אוטומטי."""

    def __init__(self, url, api_key, verify_tls=True):
        if not url.startswith("wss://"):
            # TrueNAS מבטל אוטומטית מפתחות API שנשלחו בחיבור לא מוצפן
            sys.exit("truenas_url חייב להתחיל ב-wss:// (מפתח API על חיבור לא מוצפן מתבטל אוטומטית)")
        self.url, self.key = url, api_key
        self.ctx = ssl.create_default_context()
        if not verify_tls:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE
        self.ws, self.n, self.lock = None, 0, threading.RLock()

    def _connect(self):
        self.ws = connect(self.url, ssl=self.ctx, open_timeout=15, max_size=None)
        if self._raw("auth.login_with_api_key", [self.key]) is not True:
            raise RuntimeError("TrueNAS דחה את מפתח ה-API")

    def _raw(self, method, params, timeout=60):
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or []}))
        deadline = time.time() + timeout
        while True:
            msg = json.loads(self.ws.recv(timeout=max(1, deadline - time.time())))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"].get("message") or msg["error"])[:400])
                return msg.get("result")

    def call(self, method, params=None, timeout=60):
        with self.lock:
            for attempt in (0, 1):
                try:
                    if self.ws is None:
                        self._connect()
                    return self._raw(method, params, timeout)
                except RuntimeError:
                    raise                      # שגיאת API - לא בעיית חיבור
                except Exception:
                    try:
                        self.ws and self.ws.close()
                    except Exception:
                        pass
                    self.ws = None
                    if attempt:
                        raise

    def job(self, method, params=None, max_wait=7200):
        """מריץ שיטה שהיא job וממתין לסיומה. מחזיר (ok, פירוט)."""
        jid = self.call(method, params)
        end = time.time() + max_wait
        while time.time() < end:
            time.sleep(5)
            jobs = self.call("core.get_jobs", [[["id", "=", jid]]])
            if jobs and jobs[0]["state"] in ("SUCCESS", "FAILED", "ABORTED"):
                j = jobs[0]
                return j["state"] == "SUCCESS", (j.get("error") or j["state"])
        return False, "timeout"


# ------------------------------------------------------------------- Agent
class Agent:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tg = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"])
        self.nas = TrueNAS(cfg["truenas_url"], os.environ["TRUENAS_API_KEY"], cfg.get("verify_tls", True))
        self.state_path = cfg.get("state_file", "/data/state.json")
        try:
            self.state = json.load(open(self.state_path))
        except Exception:
            self.state = {}
        self.lock = threading.Lock()
        self.pending, self.fail_count, self.status, self.last_remind = {}, {}, {}, {}

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            json.dump(self.state, open(self.state_path, "w"))
        except Exception as e:  # noqa
            log.warning("cannot save state: %s", e)

    # ---- approvals
    def offer(self, kind, arg, label):
        aid = hashlib.sha1(f"{kind}{arg}{time.time()}".encode()).hexdigest()[:10]
        with self.lock:
            self.pending[aid] = {"kind": kind, "arg": arg, "label": label, "ts": time.time()}
        return [{"text": "✅ אשר", "callback_data": f"ok:{aid}"},
                {"text": "❌ דחה", "callback_data": f"no:{aid}"}]

    def execute(self, p):
        k, arg = p["kind"], p["arg"]
        if k == "sys_update":
            ok, d = self.nas.job("update.run", [{"reboot": False}])
            if ok:
                self.tg.send("העדכון הותקן. כדי שייכנס לתוקף נדרש אתחול. לאתחל עכשיו?",
                             self.offer("reboot", "", "אתחול ה-NAS"))
            return ok, str(d)
        if k == "app_upgrade":
            res = []
            custom = {a["name"]: a.get("custom_app") for a in self.nas.call("app.query")}
            for name in arg:
                # אפליקציית custom מתעדכנת במשיכת תמונות חדשות; אפליקציית קטלוג - ב-app.upgrade
                if custom.get(name):
                    ok, d = self.nas.job("app.pull_images", [name, {"redeploy": True}])
                else:
                    ok, d = self.nas.job("app.upgrade", [name])
                res.append(f"{'✅' if ok else '⚠️'} {name}: {d}")
            return all(r.startswith("✅") for r in res), "\n".join(res)
        if k == "app_restart":
            st = next((a["state"] for a in self.nas.call("app.query") if a["name"] == arg), "")
            ok, d = self.nas.job("app.start" if st == "STOPPED" else "app.redeploy", [arg])
            if ok:  # הפקודה הצליחה - מוודאים שהאפליקציה באמת נשארת למעלה
                time.sleep(15)
                now = next((a["state"] for a in self.nas.call("app.query") if a["name"] == arg), "?")
                if now not in ("RUNNING", "DEPLOYING"):
                    return False, f"הפקודה בוצעה אבל האפליקציה במצב {now}"
                d = f"{d} (מצב: {now})"
            return ok, str(d)
        if k == "reboot":
            try:
                self.nas.job("system.reboot", ["TNWatch - approved via Telegram"], max_wait=30)
            except Exception:
                pass  # החיבור נסגר באתחול - צפוי
            return True, "ה-NAS מאתחל. אעדכן כשיחזור."
        return False, "unknown action"

    def on_callback(self, cb):
        if cb["from"]["id"] != self.tg.chat_id:
            log.warning("callback from unauthorized user")
            return
        verb, _, aid = cb["data"].partition(":")
        mid = cb["message"]["message_id"]
        with self.lock:
            p = self.pending.pop(aid, None)
        try:
            self.tg.call("answerCallbackQuery", callback_query_id=cb["id"])
        except Exception:
            pass
        if not p or time.time() - p["ts"] > self.cfg.get("approval_ttl_hours", 24) * 3600:
            self.tg.edit(mid, "הבקשה כבר טופלה או שפג תוקפה.")
            return
        if verb == "no":
            self.tg.edit(mid, f"❌ נדחה: {p['label']}")
            return
        self.tg.edit(mid, f"⏳ מבצע: {p['label']}…")
        try:
            ok, out = self.execute(p)
        except Exception as e:  # noqa
            ok, out = False, str(e)
        self.tg.send(f"{'✅' if ok else '⚠️'} {p['label']}\n{out}"[:3900])

    # ---- generic state tracking
    def result(self, name, ok, detail, restart_app=None):
        thr = self.cfg.get("fail_threshold", 2)
        prev = self.status.get(name, "ok")
        if ok:
            self.fail_count[name] = 0
            if prev == "down":
                self.status[name] = "ok"
                self.tg.send(f"✅ {name} חזר לתקין.")
            return
        self.fail_count[name] = self.fail_count.get(name, 0) + 1
        if self.fail_count[name] < thr:
            return
        now = time.time()
        if prev != "down":
            self.status[name], self.last_remind[name] = "down", now
            buttons = self.offer("app_restart", restart_app, f"הפעלה מחדש של {restart_app}") if restart_app else None
            self.tg.send(f"🚨 {name}\n{detail[:500]}", buttons)
        elif now - self.last_remind.get(name, 0) > self.cfg.get("remind_minutes", 30) * 60:
            self.last_remind[name] = now
            self.tg.send(f"⏰ תזכורת: {name} עדיין לא תקין.\n{detail[:300]}")

    # ---- checks
    def check_pools(self):
        thr = self.cfg.get("pool_capacity_percent", 85)
        for p in self.nas.call("pool.query"):
            name = p["name"]
            ok = p.get("status") == "ONLINE" and p.get("healthy", True)
            self.result(f"מאגר {name}", ok, f"סטטוס: {p.get('status')}, תקין: {p.get('healthy')}")
            size, used = p.get("size"), p.get("allocated")
            if size and used is not None:
                pct = used * 100 / size
                self.result(f"קיבולת {name}", pct < thr, f"המאגר מלא ב-{pct:.0f}%")

    def check_apps(self):
        ignore = set(self.cfg.get("ignore_apps", []))
        for a in self.nas.call("app.query"):
            if a["name"] in ignore:
                continue
            self.result(f"אפליקציה {a['name']}", a["state"] in ("RUNNING", "DEPLOYING"),
                        f"מצב: {a['state']}", restart_app=a["name"])

    def check_alerts(self):
        minimum = LEVELS.index(self.cfg.get("alert_min_level", "WARNING"))
        seen = set(self.state.get("seen_alerts", []))
        alerts = [a for a in self.nas.call("alert.list")
                  if not a.get("dismissed") and LEVELS.index(a["level"]) >= minimum]
        new = [a for a in alerts if a["uuid"] not in seen]
        for a in new[:5]:
            self.tg.send(f"⚠️ התראת TrueNAS ({a['level']})\n{a.get('formatted') or a.get('klass')}")
        if len(new) > 5:
            self.tg.send(f"…ועוד {len(new) - 5} התראות. פרטים בממשק של TrueNAS.")
        self.state["seen_alerts"] = [a["uuid"] for a in alerts]   # התראה שנעלמה ותחזור - תישלח שוב
        self.save()

    def check_boot(self):
        try:
            bid = self.nas.call("system.boot_id")
        except Exception:
            return
        if self.state.get("boot_id") and self.state["boot_id"] != bid:
            self.tg.send("🔄 ה-NAS עלה מחדש.")
        self.state["boot_id"] = bid
        self.save()

    def check_updates(self):
        try:
            u = self.nas.call("update.status")      # 25.10: new_version הוא null כשאין עדכון
        except Exception as e:  # noqa
            log.warning("update check failed: %s", e)
            u = {}
        nv = (u.get("status") or {}).get("new_version")
        if nv:
            ver = nv.get("version") or nv.get("train") or "?"
            if self.state.get("sys_update_seen") != ver:
                self.state["sys_update_seen"] = ver
                self.save()
                self.tg.send(f"🆙 עדכון מערכת ל-TrueNAS זמין: {ver}\nלהתקין? (אחרי ההתקנה אבקש אישור נפרד לאתחול)",
                             self.offer("sys_update", "", f"עדכון TrueNAS ל-{ver}"))
        up = sorted(f"{a['name']} → {a.get('latest_version') or 'תמונה חדשה'}"
                    for a in self.nas.call("app.query") if a.get("upgrade_available"))
        digest = hashlib.sha1("|".join(up).encode()).hexdigest()
        if up and self.state.get("apps_digest") != digest:
            self.state["apps_digest"] = digest
            self.save()
            names = [x.split(" → ")[0] for x in up]
            self.tg.send("📦 עדכוני אפליקציות זמינים:\n" + "\n".join(up) + "\n\nלעדכן את כולן?",
                         self.offer("app_upgrade", names, f"עדכון {len(names)} אפליקציות"))

    def monitor_once(self):
        try:
            self.nas.call("core.ping")
        except Exception as e:  # noqa
            self.result("ה-NAS", False, f"אין תקשורת עם TrueNAS: {e}")
            return
        self.result("ה-NAS", True, "")
        for fn in (self.check_pools, self.check_apps, self.check_alerts, self.check_boot):
            try:
                fn()
            except Exception as e:  # noqa
                log.warning("%s failed: %s", fn.__name__, e)
        if self.cfg.get("heartbeat_url"):
            try:
                urllib.request.urlopen(self.cfg["heartbeat_url"], timeout=10).read()
            except Exception as e:  # noqa
                log.warning("heartbeat failed: %s", e)

    # ---- chat
    def on_message(self, m):
        if m["chat"]["id"] != self.tg.chat_id:
            return
        t = (m.get("text") or "").lower()
        try:
            if t.startswith("/status"):
                lines = [f"{'🟢' if p.get('healthy') else '🔴'} מאגר {p['name']} ({p.get('status')})"
                         for p in self.nas.call("pool.query")]
                lines += [f"{'🟢' if a['state'] == 'RUNNING' else '🔴'} {a['name']} ({a['state']})"
                          for a in self.nas.call("app.query")]
                n = len([a for a in self.nas.call("alert.list") if not a.get("dismissed")])
                self.tg.send("\n".join(lines) + f"\n🔔 התראות פעילות: {n}")
            elif t.startswith("/updates"):
                self.state.pop("sys_update_seen", None)
                self.state.pop("apps_digest", None)
                self.check_updates()
                self.tg.send("הבדיקה הסתיימה.")
            else:
                self.tg.send("פקודות: /status – מצב ה-NAS, /updates – בדיקת עדכונים עכשיו")
        except Exception as e:  # noqa
            self.tg.send(f"שגיאה: {e}")

    def poll_loop(self):
        offset = None
        while True:
            try:
                for u in self.tg.updates(offset):
                    offset = u["update_id"] + 1
                    if "callback_query" in u:
                        # בחוט נפרד: פעולה ארוכה (עדכון מערכת) לא תחסום קריאת לחיצות והודעות
                        threading.Thread(target=self.on_callback, args=(u["callback_query"],),
                                         daemon=True).start()
                    elif "message" in u:
                        self.on_message(u["message"])
            except Exception as e:  # noqa
                log.warning("poll error: %s", e)
                time.sleep(5)

    def run(self):
        try:  # בדיקת טוקן ברורה בהפעלה, במקום כשל שקט
            self.tg.call("getMe")
        except Exception as e:  # noqa
            sys.exit(f"טלגרם דחה את הטוקן ({e}). בדוק ש-TELEGRAM_BOT_TOKEN הוא הטוקן מ-BotFather "
                     "(123456789:AAH...) ולא מפתח ה-API של TrueNAS (1-...).")
        self.tg.send("👋 TNWatch התחיל לנטר את ה-TrueNAS. שלח /status לבדיקה.")
        threading.Thread(target=self.poll_loop, daemon=True).start()
        last_upd = 0
        while True:
            try:
                self.monitor_once()
                if time.time() - last_upd > self.cfg.get("update_check_hours", 6) * 3600:
                    last_upd = time.time()
                    self.check_updates()
            except Exception:
                log.exception("monitor error")
            time.sleep(self.cfg.get("check_interval_seconds", 60))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "/data/config.json"))
    for v in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TRUENAS_API_KEY"):
        if not os.environ.get(v):
            sys.exit(f"missing env var {v}")
    Agent(cfg).run()


if __name__ == "__main__":
    main()
