#!/usr/bin/env python3
"""אורז את tnwatch.py + ההגדרות לקובץ YAML יחיד להדבקה ב-TrueNAS (Custom App -> Install via YAML).

שימוש:   python build_compose.py 192.168.1.10
יוצר:    tnwatch-app.yml
סודות:   נקראים מ-truenas/secrets.env (שורות KEY=VALUE, מתעלם ממנו git) או ממשתני סביבה,
         ונבדקים (טוקן טלגרם חייב להכיל נקודתיים, מפתח TrueNAS מתחיל ב-1-).
         סוד חסר נשאר ריק ואפשר למלא אותו ידנית בעורך. ההרצה מחדש לא מוחקת סודות.
"""
import json
import pathlib
import sys

here = pathlib.Path(__file__).parent
nas = sys.argv[1] if len(sys.argv) > 1 else "NAS_IP"


def load_secrets():
    """סודות מקובץ מקומי secrets.env (לא עולה ל-git) או ממשתני סביבה. חסר = שדה ריק."""
    import os
    vals = {k: os.environ.get(k, "") for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TRUENAS_API_KEY")}
    f = here / "secrets.env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                if k.strip() in vals and v.strip():
                    vals[k.strip()] = v.strip().strip("'\"")
    return vals


def validate(v):
    """תופס את הטעות הנפוצה: מפתח TrueNAS בשדה הטוקן של טלגרם (או להפך)."""
    tok, key, chat = v["TELEGRAM_BOT_TOKEN"], v["TRUENAS_API_KEY"], v["TELEGRAM_CHAT_ID"]
    if tok and not (":" in tok and tok.split(":")[0].isdigit()):
        sys.exit("TELEGRAM_BOT_TOKEN לא נראה כמו טוקן של טלגרם (צריך 123456789:AAH...). "
                 "אולי הדבקת את מפתח ה-API של TrueNAS?")
    if key and (":" in key or not key.startswith("1-")):
        sys.exit("TRUENAS_API_KEY לא נראה כמו מפתח TrueNAS (צריך להתחיל ב-1-, בלי נקודתיים).")
    if chat and not chat.lstrip("-").isdigit():
        sys.exit("TELEGRAM_CHAT_ID צריך להיות מספר.")


def q(s):
    """מחרוזת YAML בגרשיים כפולים (תחביר JSON תקף ב-YAML), עם $ כפול כנדרש ב-compose."""
    return json.dumps(s).replace("$", "$$")


secrets = load_secrets()
validate(secrets)

script = (here / "tnwatch.py").read_text(encoding="utf-8").replace("$", "$$")
cfg = json.loads((here / "config.example.json").read_text(encoding="utf-8"))
cfg["truenas_url"] = f"wss://{nas}/api/current"
cfg["state_file"] = "/tmp/tnwatch_state.json"


def block(text):
    return "\n".join(("      " + line) if line else "" for line in text.splitlines())


yaml = f"""services:
  tnwatch:
    image: python:3.12-slim
    restart: unless-stopped
    working_dir: /app
    command: sh -c "pip install --no-cache-dir websockets && python -u /app/tnwatch.py /app/config.json"
    environment:
      TELEGRAM_BOT_TOKEN: {q(secrets["TELEGRAM_BOT_TOKEN"])}
      TELEGRAM_CHAT_ID: {q(secrets["TELEGRAM_CHAT_ID"])}
      TRUENAS_API_KEY: {q(secrets["TRUENAS_API_KEY"])}
    configs:
      - source: tnwatch_py
        target: /app/tnwatch.py
      - source: tnwatch_cfg
        target: /app/config.json
configs:
  tnwatch_py:
    content: |
{block(script)}
  tnwatch_cfg:
    content: |
{block(json.dumps(cfg, indent=2))}
"""
out = here / "tnwatch-app.yml"
out.write_text(yaml, encoding="utf-8")
print(f"wrote {out} ({len(yaml.splitlines())} lines)")
