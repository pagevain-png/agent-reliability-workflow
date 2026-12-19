#!/usr/bin/env python3
"""Reliability Control 模式管理:get/set,原子写入+切换日志。纯标准库。"""
import json, os, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODE_FILE = ROOT / "mode.json"
LOG_FILE = ROOT / "mode-log.jsonl"
MODES = ("forced", "smart", "off")
DEFAULT = "smart"

def load():
    if MODE_FILE.exists():
        try:
            d = json.loads(MODE_FILE.read_text())
            if d.get("mode") in MODES:
                return d
        except Exception:
            pass
    return {"mode": DEFAULT, "updated_at": None, "source": "default"}

def save(mode, source):
    old = load()["mode"]
    rec = {"mode": mode, "updated_at": datetime.now(timezone.utc).isoformat(), "source": source}
    fd, tmp = tempfile.mkstemp(dir=ROOT, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=2); f.write("\n"); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, MODE_FILE)
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps({"at": rec["updated_at"], "from": old, "to": mode, "source": source}, ensure_ascii=False) + "\n")
        f.flush(); os.fsync(f.fileno())
    return rec

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "get"
    if cmd == "get":
        print(json.dumps(load(), ensure_ascii=False))
    elif cmd == "set":
        if len(sys.argv) < 3 or sys.argv[2] not in MODES:
            print(f"用法: mode.py set {'|'.join(MODES)} [source]", file=sys.stderr); sys.exit(2)
        print(json.dumps(save(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "user"), ensure_ascii=False))
    elif cmd == "log":
        print(LOG_FILE.read_text() if LOG_FILE.exists() else "(无切换记录)")
    else:
        print("用法: mode.py get|set <mode> [source]|log", file=sys.stderr); sys.exit(2)
