#!/usr/bin/env python3
"""ServerWatch - סוכן ניטור ותחזוקה לשרת, עם התראות ואישורים דרך טלגרם.

* בודק שירותים (systemd / docker / HTTP / TCP / תהליך) ומתריע בנפילה ובהתאוששות.
* בודק עדכוני מערכת (apt) ושולח הודעה עם כפתורי "אשר / דחה" - שום דבר לא רץ בלי אישור.
* בודק דיסק / זיכרון / עומס / צורך באתחול.
* רק chat_id המורשה יכול לאשר פעולות, והפעולות מוגבלות לרשימה סגורה (אין הרצת פקודות חופשית).
* אופציונלי: אבחון תקלות בעזרת Claude (ANTHROPIC_API_KEY).

תלויות: Python 3.8+ בלבד (ספרייה סטנדרטית).
"""
import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("serverwatch")
APT_ENV = dict(os.environ, DEBIAN_FRONTEND="noninteractive", LC_ALL="C")


def run(cmd, timeout=60, env=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "timeout"


# ---------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = int(chat_id)

    def call(self, method, timeout=70, **params):
        data = json.dumps(params).encode()
        req = urllib.request.Request(f"{self.base}/{method}", data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r).get("result")

    def send(self, text, buttons=None):
        params = {"chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [buttons]}
        for attempt in range(3):
            try:
                return self.call("sendMessage", timeout=20, **params)
            except Exception as e:  # noqa
                log.warning("telegram send failed (%s)", e)
                time.sleep(2 ** attempt)

    def edit(self, message, text):
        try:
            self.call("editMessageText", timeout=20, chat_id=self.chat_id,
                      message_id=message, text=text[:4000])
        except Exception as e:  # noqa
            log.warning("telegram edit failed (%s)", e)


# ------------------------------------------------------------------ Agent
class Agent:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tg = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"])
        self.state_path = cfg.get("state_file", "/var/lib/serverwatch/state.json")
        self.state = self._load_state()
        self.lock = threading.Lock()
        self.pending = {}           # id -> {"kind":..., "arg":..., "label":...}
        self.fail_count = {}        # check name -> consecutive failures
        self.status = {}            # check name -> "ok"/"down"
        self.last_remind = {}
        self.services = {s["name"]: s for s in cfg.get("services", [])}

    # ---- state
    def _load_state(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            with open(self.state_path, "w") as f:
                json.dump(self.state, f)
        except Exception as e:  # noqa
            log.warning("cannot save state: %s", e)

    # ---- checks
    def check_service(self, s):
        t = s["type"]
        if t == "systemd":
            rc, out = run(["systemctl", "is-active", s["unit"]])
            return out.strip() == "active", out
        if t == "docker":
            rc, out = run(["docker", "inspect", "-f",
                           "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                           s["container"]])
            parts = out.split()
            ok = rc == 0 and parts[:1] == ["running"] and (len(parts) < 2 or parts[1] == "healthy")
            return ok, out
        if t == "http":
            try:
                req = urllib.request.Request(s["url"], headers={"User-Agent": "serverwatch"})
                with urllib.request.urlopen(req, timeout=s.get("timeout", 10)) as r:
                    want = s.get("expect_status")
                    ok = (r.status == want) if want else (r.status < 400)
                    return ok, f"HTTP {r.status}"
            except urllib.error.HTTPError as e:
                return False, f"HTTP {e.code}"
            except Exception as e:  # noqa
                return False, str(e)
        if t == "tcp":
            try:
                with socket.create_connection((s.get("host", "127.0.0.1"), s["port"]),
                                              timeout=s.get("timeout", 5)):
                    return True, "connected"
            except Exception as e:  # noqa
                return False, str(e)
        if t == "process":
            rc, out = run(["pgrep", "-f", s["match"]])
            return rc == 0, out or "no process"
        return False, f"unknown type {t}"

    def restart_cmd(self, s):
        if s.get("restart_cmd"):
            return s["restart_cmd"]
        if s["type"] == "systemd":
            return ["systemctl", "restart", s["unit"]]
        if s["type"] == "docker":
            return ["docker", "restart", s["container"]]
        return None

    def diagnose(self, s, detail):
        """אבחון אופציונלי עם Claude על סמך הלוגים האחרונים."""
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key or not self.cfg.get("ai_diagnosis", False):
            return ""
        if s["type"] == "systemd":
            _, logs = run(["journalctl", "-u", s["unit"], "-n", "60", "--no-pager"])
        elif s["type"] == "docker":
            _, logs = run(["docker", "logs", "--tail", "60", s["container"]])
        else:
            logs = ""
        prompt = (f"שירות '{s['name']}' על השרת נפל. פרטי הבדיקה: {detail}\n"
                  f"לוגים אחרונים:\n{logs[-6000:]}\n\n"
                  "תן אבחון קצר (עד 4 שורות, בעברית) של הסיבה הסבירה והצעד המומלץ.")
        body = json.dumps({"model": self.cfg.get("ai_model", "claude-sonnet-5-5"),
                           "max_tokens": 400,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return "\n\n🤖 אבחון:\n" + json.load(r)["content"][0]["text"]
        except Exception as e:  # noqa
            log.warning("ai diagnosis failed: %s", e)
            return ""

    def handle_result(self, name, ok, detail, svc=None):
        """מעקב מצב + התראה רק בשינוי (עם סף כשלונות רציפים למניעת התראות שווא)."""
        thr = self.cfg.get("fail_threshold", 2)
        prev = self.status.get(name, "ok")
        if ok:
            self.fail_count[name] = 0
            if prev == "down":
                self.status[name] = "ok"
                self.tg.send(f"✅ {name} חזר לפעול.")
            return
        self.fail_count[name] = self.fail_count.get(name, 0) + 1
        if self.fail_count[name] < thr:
            return
        now = time.time()
        if prev != "down":
            self.status[name] = "down"
            self.last_remind[name] = now
            buttons = None
            extra = ""
            if svc:
                cmd = self.restart_cmd(svc)
                if cmd and svc.get("auto_restart", False):
                    rc, out = run(cmd, timeout=120)
                    extra = f"\n♻️ בוצע אתחול אוטומטי (rc={rc})."
                elif cmd:
                    buttons = self._offer("restart", name, f"אתחול {name}")
                extra += self.diagnose(svc, detail)
            self.tg.send(f"🚨 {name} לא תקין!\n{detail[:500]}{extra}", buttons)
        elif now - self.last_remind.get(name, 0) > self.cfg.get("remind_minutes", 30) * 60:
            self.last_remind[name] = now
            self.tg.send(f"⏰ תזכורת: {name} עדיין לא תקין.\n{detail[:300]}")

    # ---- system checks
    def check_system(self):
        c = self.cfg.get("thresholds", {})
        du = shutil.disk_usage("/")
        pct = du.used * 100 / du.total
        self.handle_result("דיסק", pct < c.get("disk_percent", 90), f"שימוש בדיסק {pct:.0f}%")
        try:
            mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
            used = 100 - mem["MemAvailable"] * 100 / mem["MemTotal"]
            self.handle_result("זיכרון", used < c.get("memory_percent", 92), f"שימוש בזיכרון {used:.0f}%")
        except Exception:
            pass
        try:
            load = os.getloadavg()[1] / (os.cpu_count() or 1)
            self.handle_result("עומס מעבד", load < c.get("load_per_cpu", 2.0), f"עומס 5 דקות לליבה: {load:.2f}")
        except Exception:
            pass
        # זיהוי אתחול מחדש של השרת
        try:
            boot = int(open("/proc/uptime").read().split()[0])
            if self.state.get("boot_id") and self.state["boot_id"] != self._boot_id():
                self.tg.send(f"🔄 השרת עלה מחדש (uptime {boot // 60} דקות).")
            self.state["boot_id"] = self._boot_id()
            self._save_state()
        except Exception:
            pass

    @staticmethod
    def _boot_id():
        try:
            return open("/proc/sys/kernel/random/boot_id").read().strip()
        except Exception:
            return ""

    def discover_docker(self):
        """מוסיף אוטומטית כל קונטיינר דוקר (שלא ברשימת ההתעלמות) כשירות מנוטר."""
        rc, out = run(["docker", "ps", "-a", "--format", "{{.Names}}"])
        if rc != 0:
            return
        ignore = set(self.cfg.get("docker_ignore", []))
        for name in out.split():
            key = f"docker:{name}"
            if name not in ignore and key not in self.services and \
                    not any(v.get("container") == name for v in self.services.values()):
                self.services[key] = {"name": key, "type": "docker", "container": name}

    def monitor_once(self):
        if self.cfg.get("docker_auto", False):
            self.discover_docker()
        for s in list(self.services.values()):
            ok, detail = self.check_service(s)
            self.handle_result(s["name"], ok, detail, s)
        self.check_system()
        if self.cfg.get("heartbeat_url"):
            try:
                urllib.request.urlopen(self.cfg["heartbeat_url"], timeout=10).read()
            except Exception as e:  # noqa
                log.warning("heartbeat failed: %s", e)

    # ---- updates
    def check_updates(self):
        run(["apt-get", "update", "-qq"], timeout=300, env=APT_ENV)
        rc, out = run(["apt", "list", "--upgradable"], env=APT_ENV)
        pkgs = [l.split("/")[0] for l in out.splitlines() if "/" in l and "upgradable" in l]
        if pkgs:
            digest = hashlib.sha1("\n".join(sorted(pkgs)).encode()).hexdigest()
            if self.state.get("updates_digest") != digest:
                self.state["updates_digest"] = digest
                self._save_state()
                sec = [p for l in out.splitlines() if "-security" in l for p in [l.split("/")[0]]]
                msg = (f"📦 יש {len(pkgs)} עדכונים זמינים"
                       f"{f' ({len(sec)} אבטחה)' if sec else ''}:\n" + ", ".join(pkgs[:25])
                       + ("…" if len(pkgs) > 25 else "") + "\n\nלהתקין?")
                self.tg.send(msg, self._offer("apt_upgrade", "", "התקנת עדכונים"))
        if os.path.exists("/var/run/reboot-required") and not self.state.get("reboot_asked"):
            self.state["reboot_asked"] = True
            self._save_state()
            self.tg.send("♻️ נדרש אתחול של השרת להשלמת עדכונים. לאתחל עכשיו?",
                         self._offer("reboot", "", "אתחול השרת"))
        elif not os.path.exists("/var/run/reboot-required"):
            self.state["reboot_asked"] = False

    # ---- approvals
    def _offer(self, kind, arg, label):
        aid = hashlib.sha1(f"{kind}{arg}{time.time()}".encode()).hexdigest()[:10]
        with self.lock:
            self.pending[aid] = {"kind": kind, "arg": arg, "label": label, "ts": time.time()}
        return [{"text": "✅ אשר", "callback_data": f"ok:{aid}"},
                {"text": "❌ דחה", "callback_data": f"no:{aid}"}]

    def execute(self, p):
        k = p["kind"]
        if k == "apt_upgrade":
            rc, out = run(["apt-get", "upgrade", "-y", "-o", "Dpkg::Options::=--force-confold"],
                          timeout=3600, env=APT_ENV)
            self.state.pop("updates_digest", None)
            return rc, out[-700:]
        if k == "reboot":
            self.tg.send("מאתחל את השרת… אעדכן כשיחזור.")
            time.sleep(2)
            return run(["systemctl", "reboot"])
        if k == "restart":
            cmd = self.restart_cmd(self.services[p["arg"]])
            rc, out = run(cmd, timeout=180)
            time.sleep(3)
            ok, detail = self.check_service(self.services[p["arg"]])
            return rc, f"{out}\nמצב אחרי אתחול: {'תקין' if ok else 'עדיין לא תקין - ' + detail}"
        return 1, "unknown action"

    def on_callback(self, cb):
        if cb["from"]["id"] != self.tg.chat_id:
            log.warning("callback from unauthorized user %s", cb["from"]["id"])
            return
        verb, _, aid = cb["data"].partition(":")
        msg_id = cb["message"]["message_id"]
        with self.lock:
            p = self.pending.pop(aid, None)
        self.tg.call("answerCallbackQuery", timeout=10, callback_query_id=cb["id"])
        if not p or time.time() - p["ts"] > self.cfg.get("approval_ttl_hours", 24) * 3600:
            self.tg.edit(msg_id, "הבקשה כבר טופלה או שפג תוקפה.")
            return
        if verb == "no":
            self.tg.edit(msg_id, f"❌ נדחה: {p['label']}")
            return
        self.tg.edit(msg_id, f"⏳ מבצע: {p['label']}…")
        rc, out = self.execute(p)
        self.tg.send(f"{'✅' if rc == 0 else '⚠️'} {p['label']} (rc={rc})\n{out}")

    # ---- commands
    def on_message(self, m):
        if m["chat"]["id"] != self.tg.chat_id:
            return
        text = (m.get("text") or "").strip().lower()
        if text.startswith("/status"):
            lines = []
            for n, s in self.services.items():
                ok, d = self.check_service(s)
                lines.append(f"{'🟢' if ok else '🔴'} {n}")
            du = shutil.disk_usage("/")
            lines.append(f"💽 דיסק {du.used * 100 // du.total}%")
            lines.append(f"⚙️ עומס {os.getloadavg()[1]:.2f}")
            self.tg.send("\n".join(lines))
        elif text.startswith("/updates"):
            self.state.pop("updates_digest", None)
            self.check_updates()
            self.tg.send("הבדיקה הסתיימה.")
        else:
            self.tg.send("פקודות: /status – מצב השרת, /updates – בדיקת עדכונים עכשיו")

    # ---- loops
    def poll_loop(self):
        offset = None
        while True:
            try:
                ups = self._get_updates(offset)
                for u in ups:
                    offset = u["update_id"] + 1
                    if "callback_query" in u:
                        self.on_callback(u["callback_query"])
                    elif "message" in u:
                        self.on_message(u["message"])
            except Exception as e:  # noqa
                log.warning("poll error: %s", e)
                time.sleep(5)

    def _get_updates(self, offset):
        data = json.dumps({"offset": offset, "timeout": 50,
                           "allowed_updates": ["message", "callback_query"]}).encode()
        req = urllib.request.Request(f"{self.tg.base}/getUpdates", data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=70) as r:
            return json.load(r).get("result", [])

    def monitor_loop(self):
        interval = self.cfg.get("check_interval_seconds", 60)
        upd_every = self.cfg.get("update_check_hours", 6) * 3600
        last_upd = 0
        while True:
            try:
                self.monitor_once()
                if time.time() - last_upd > upd_every:
                    last_upd = time.time()
                    self.check_updates()
            except Exception:
                log.exception("monitor error")
            time.sleep(interval)

    def start(self):
        self.tg.send("👋 ServerWatch התחיל לעבוד. שלח /status לבדיקה.")
        threading.Thread(target=self.poll_loop, daemon=True).start()
        self.monitor_loop()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    path = sys.argv[1] if len(sys.argv) > 1 else "/etc/serverwatch/config.json"
    with open(path) as f:
        cfg = json.load(f)
    for v in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        if not os.environ.get(v):
            sys.exit(f"missing env var {v}")
    Agent(cfg).start()


if __name__ == "__main__":
    main()
