#!/usr/bin/env python3
"""support_tool.py — тулзы фреймворка «Чат-бот поддержки» Agents Network: узел зовёт файл командой, на stdin JSON
{"tool", "args", "ctx"}, ответ — stdout. faq_search — разделы базы ответов (Markdown, раздел — заголовок ##) по словам;
ticket_create — строка в базе обращений SQLite (--db; её заводит setup.py в папке данных установки). Только stdlib."""
import json
import re
import sqlite3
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
    ctx = q.get("ctx") or {}
    c = sqlite3.connect(sys.argv[sys.argv.index("--db") + 1])
    cl = ctx.get("client")
    cur = c.execute("INSERT INTO tickets (at, client, chat, subject, text) VALUES (?, ?, ?, ?, ?)",
                    (int(time.time()), json.dumps(cl, ensure_ascii=False) if isinstance(cl, dict) else cl,
                     ctx.get("chat") or ctx.get("thread"), str(args.get("subject") or "без темы"), str(args.get("text") or "")))
    c.commit()
    print(f"обращение №{cur.lastrowid} заведено")
else:
    print("нет такой тулзы")
    sys.exit(1)
