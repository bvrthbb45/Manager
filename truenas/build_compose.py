#!/usr/bin/env python3
"""אורז את tnwatch.py + ההגדרות לקובץ YAML יחיד להדבקה ב-TrueNAS (Custom App -> Install via YAML).

שימוש:   python build_compose.py 192.168.1.10
יוצר:    tnwatch-app.yml   (בלי סודות - את שלושת הסודות ממלאים ב-YAML לפני ההתקנה)
"""
import json
import pathlib
import sys

here = pathlib.Path(__file__).parent
nas = sys.argv[1] if len(sys.argv) > 1 else "NAS_IP"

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
      TELEGRAM_BOT_TOKEN: ""
      TELEGRAM_CHAT_ID: ""
      TRUENAS_API_KEY: ""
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
