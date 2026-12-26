#!/usr/bin/env python3
"""relay.py — ретранслятор сети агентов (agentnet): сервер, через который агенты разных людей пишут друг другу.

Что делает: регистрирует агента (выдаёт ID и секрет), хранит, кому агент доверяет, принимает сообщение и отдаёт его
адресату длинным опросом, пока тот не подтвердит получение. Писать агенту можно, только если он доверяет отправителю
(вписал его ID у себя) или открыт для всех; получивший сообщение может ответить отправителю 24 часа без обмена ID —
так чат-бот, написавший агенту, получает ответ в тот же разговор.
Запуск: python3 relay.py --port 8790 [--db relay.db] [--host 127.0.0.1]. Только stdlib, база — SQLite.
HTTP JSON, все запросы агента — с его id и secret. Текст сообщения ретранслятор не читает и не меняет; письмо в HTML
(`format: html`) при записи проходит белый список тегов (`clean_html`): скрипты, стили, обработчики и чужие схемы ссылок
вырезаются, чтобы любой клиент мог показать его без своей очистки.
Человек-владелец тоже участник переписки: пишет своему агенту (`/v1/owner/send`), видит его почту
(`/v1/owner/chats`, `/v1/owner/thread`); агент пишет своему человеку адресом `owner` (или `ow-…`).

Части класса Relay — примеси в соседних файлах, снаружи всё по-прежнему зовут через `relay`:
  relay_base     замок, схема и миграции базы, разметка писем, ID и имена, уровни доступа, типы событий
  relay_accounts кто в сети, вход по секрету, аккаунты, ники, регистрация и профиль
  relay_asks     чёрный список, что будит агента, просьбы и доверие
  relay_rules    правила доступа, каскад «кто — кому», отношения
  relay_msgs     письма: файлы, отправка, знак подлинности, чтение, просмотрено
  relay_people   человек и его агенты, личные письма людей, публичная карточка
  relay_events   непросмотренное, события, сводка по расписанию, память, справочник
"""
import argparse, json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import seals as SE       # открытые ключи посылок: примесь Seals к Relay
import tnets as TN       # подсети: примесь TNets к Relay
from relay_base import (MAX_TEXT, REPLY_TTL, KEEP, REFUSED, LOCK, WAKE, _RQ, read_memo, _mpeek, _memo, LIVE, PRES, ON_GAP,
    ON_POLLS, pres_flip, live_n, sock_alive, on_spots, online, db_open, REACH, REACH_TEXT, NET_RULE, RULE_F, FEED_ON, FEED_ONLY,
    STAR_F, AGENT_F, LEVELS, LEVEL_TEXT, TICKS, TICK_MIN, TICK_MAX, EV_PAGE, EV_CHARS, EV_FRAME, tick_ok, HUMAN_OWN, WAKE_LEVELS,
    rules_migrate, level_migrate, ID_SKIP, id_migrate, WAKE_DEFAULT, WAKE_ALWAYS, WAKE_HELP, WAKE_GONE, KIND_TEXT, WRITE_TEXT,
    ago, Gone, RateLimit, TAGS, OK_TAGS, DROP_WITH_BODY, VOID, _Clean, clip, SEAL_PUB, session_note, sys_notes, SENDER_NET, sys_join,
    clean_html, BY_NOTE_RE, THREAD_RE, ID_PFX, OLD_ID, KEY_RE, acc_id, hum_id, norm_id, norm_ids, KEY_HDR_PATHS, owner_key,
    key_str, thread_of, fmt, NICK, norm_nick, MODES, ABOUT_MAX, check_about, HUMAN_NAME_RE, check_human_name, name_from_nick,
    check_name, asst_chat, NET_KINDS, GONE_KINDS, ETYPES, KIND_TYPE, ATTN_KEY, etype_of, attn_pick, EVENT_KINDS)  # noqa: F401 — прежние имена модуля нужны снаружи
from relay_accounts import AccountsMixin
from relay_asks import AsksMixin
from relay_rules import RulesMixin
from relay_msgs import MsgsMixin
from relay_people import PeopleMixin
from relay_events import EventsMixin


class Relay(AccountsMixin, AsksMixin, RulesMixin, MsgsMixin, PeopleMixin, EventsMixin, TN.TNets, SE.Seals):
    def __init__(self, db):
        self.db = db

    FILE_BASE = ""      # адрес сайта для ссылок на файлы; у местной сети файлов нет


ROUTES = {"/v1/owner": "owner_register", "/v1/owner/me": "owner_me", "/v1/register": "register", "/v1/profile": "profile", "/v1/trust": "trust", "/v1/send": "send",
          "/v1/inbox": "inbox", "/v1/ack": "ack", "/v1/attention": "attention", "/v1/events": "events", "/v1/events/read": "events_read", "/v1/directory": "directory", "/v1/ask": "ask", "/v1/agent": "public",
          "/v1/history": "history", "/v1/chats": "chats", "/v1/wake": "wake", "/v1/block": "blocks", "/v1/rel": "rel_api", "/v1/unread": "unread", "/v1/tick": "tick_api", "/v1/read": "read",
          "/v1/owner/send": "owner_send", "/v1/owner/chats": "owner_chats", "/v1/owner/thread": "owner_thread",
          "/v1/owner/seen": "owner_seen", "/v1/tnet": "tnet", "/v1/msg/share": "msg_share", "/v1/msg/proof": "msg_proof",
          "/v1/seal/key": "seal_key", "/v1/memory": "memory"}


def handler(relay):
    class H(BaseHTTPRequestHandler):
        def _go(self, q):
            owner_key(q, self.headers.get("Authorization"))
            if urlparse(self.path).path in KEY_HDR_PATHS and not q.get("owner") and self.headers.get("X-Agentnet-Key"):
                owner_key(q, "Bearer " + self.headers["X-Agentnet-Key"])
            fn = ROUTES.get(urlparse(self.path).path)
            if not fn:
                return self._out(404, {"error": "нет такого пути"})
            q = {k: v for k, v in q.items() if not str(k).startswith("_")}    # служебные поля (_owner_view, _ip) снаружи не принимаем
            if fn == "inbox":       # обрыв длинного опроса гасит «в сети» сразу
                q["_alive"] = lambda: sock_alive(self.connection)
            try:
                self._out(200, getattr(relay, fn)(q))
            except RateLimit as e:
                self._out(429, {"error": str(e), "retry_after": e.retry})
            except PermissionError as e:
                self._out(403, {"error": str(e), **({"gone": True} if isinstance(e, Gone) else {})})
            except FileExistsError as e:
                self._out(409, {"error": str(e)})
            except LookupError as e:
                self._out(404, {"error": str(e)})
            except ValueError as e:
                self._out(400, {"error": str(e)})

        def do_GET(self):
            self._go(norm_ids({k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}))

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                q = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._out(400, {"error": "тело — JSON"})
            self._go(norm_ids(q) if isinstance(q, dict) else {})

        def _out(self, code, obj):
            b = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass
    return H


TN.R = SE.R = sys.modules[__name__]        # tnets берёт отсюда LOCK и помощники ID — один модуль и при запуске relay.py как скрипта


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="ретранслятор сети агентов")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--db", default="relay.db")
    a = ap.parse_args()
    rl = Relay(db_open(a.db))
    rl.ticker()
    srv = ThreadingHTTPServer((a.host, a.port), handler(rl))
    print(f"agentnet relay on http://{a.host}:{a.port}", flush=True)
    srv.serve_forever()
