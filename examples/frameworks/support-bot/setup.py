#!/usr/bin/env python3
"""setup.py — развёртывание фреймворка «Чат-бот поддержки» на узле: база обращений SQLite в папке данных установки
(FRAMEWORK_DATA, она переживает обновление версии). Воркер зовёт его при каждой установке и обновлении — поэтому всё
повторяемо: CREATE IF NOT EXISTS, новые столбцы — миграцией по номеру версии схемы. Только stdlib."""
import os
import sqlite3
from pathlib import Path

db = Path(os.environ.get("FRAMEWORK_DATA") or ".") / "support.db"
c = sqlite3.connect(db)
c.executescript("""
CREATE TABLE IF NOT EXISTS tickets (n INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, client TEXT, chat TEXT,
    subject TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open');
CREATE INDEX IF NOT EXISTS tickets_client ON tickets(client, at);
""")
ver = c.execute("PRAGMA user_version").fetchone()[0]
if ver < 1:      # место для будущих миграций: if ver < 2: ALTER TABLE …
    c.execute("PRAGMA user_version = 1")
c.commit()
print(f"база обращений: {db} · схема {c.execute('PRAGMA user_version').fetchone()[0]} · "
      f"обращений {c.execute('SELECT count(*) FROM tickets').fetchone()[0]}")
