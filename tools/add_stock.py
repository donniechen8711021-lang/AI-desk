#!/usr/bin/env python3
"""把新持股加進 stocks.json(由 GitHub Actions 的手動輸入呼叫,也可在本機執行)。"""
import json, os, re, sys
code = os.environ.get("ADD_CODE", "").strip().upper()
name = os.environ.get("ADD_NAME", "").strip() or code
fin = os.environ.get("ADD_FIN", "").lower() == "true"
if not re.fullmatch(r"[0-9A-Z]{4,6}", code):
    sys.exit("代號格式不正確:%r" % code)
p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stocks.json")
cfg = json.load(open(p, encoding="utf-8"))
if any(h["code"] == code for h in cfg):
    print("已存在:", code)
else:
    item = {"code": code, "name": name, "news": name.replace("-KY", ""), "exposure": {}}
    if fin:
        item["type"] = "financial"
    cfg.append(item)
    json.dump(cfg, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("已新增:", code, name)
