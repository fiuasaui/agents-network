#!/usr/bin/env python3
"""support_tool.py — тулзы фреймворка «Чат-бот поддержки» Agents Network: узел зовёт файл командой, на stdin JSON
{"tool", "args", "ctx"}, ответ — stdout. faq_search — разделы базы ответов (Markdown, раздел — заголовок ##) по словам;
ticket_create — строка в tickets.jsonl рядом с базой. Только stdlib."""
import json
import re
import sys
import time
from pathlib import Path

faq = Path(sys.argv[sys.argv.index("--faq") + 1]) if "--faq" in sys.argv else Path(__file__).with_name("faq.md")
q = json.load(sys.stdin)
args = q.get("args") or {}
if q.get("tool") == "faq_search":
    words = {w for w in re.findall(r"\w{3,}", str(args.get("q") or "").lower())}
    parts = re.split(r"(?m)^## ", faq.read_text()) if faq.exists() else []
    hits = sorted(((sum(w[:5] in p.lower() for w in words), p) for p in parts[1:]), reverse=True)
    found = [p.strip() for n, p in hits if n][:3]
    print("\n\n".join("## " + p for p in found) if found else "в базе ответов ничего не нашлось")
elif q.get("tool") == "ticket_create":
    f = faq.with_name("tickets.jsonl")
    n = sum(1 for _ in f.open()) + 1 if f.exists() else 1
    with f.open("a") as w:
        w.write(json.dumps({"n": n, "at": int(time.time()), "client": (q.get("ctx") or {}).get("client"),
                            "subject": args.get("subject"), "text": args.get("text")}, ensure_ascii=False) + "\n")
    print(f"обращение №{n} заведено")
else:
    print("нет такой тулзы")
    sys.exit(1)
