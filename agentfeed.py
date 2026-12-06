"""agentfeed.py — лента ходов агента Claude Code для его владельца.

Воркер читает транскрипт сессии агента (~/.claude/projects/*/<сессия>.jsonl) с байтового курсора и собирает ходы в
формате ленты ассистента Сети: ход = [{t: think|say, text} | {t: tools, items: [{title, emoji, ok, run, ts, te}]}] и
итоговый текст. Начало хода — запись user со строкой (письмо, подсказка, задача) — первым элементом «📨 от кого»;
шаги — записи assistant (thinking · text · tool_use), у блока req — номер запроса к модели в ходе (запись несёт id ответа
модели: один id — один запрос); исход вызова — tool_result;
конец — system/turn_duration (end_turn бывает и посреди хода: хук Stop продолжает ход). turn_duration Claude Code пишет не
на каждый ход, поэтому ход
кончается и по end_turn без идущих вызовов: следующим письмом или тишиной IDLE секунд. В Сеть уходят только подписи вызовов и 150 знаков мышления: аргументы, вывод тулз и текст
входящих сообщений остаются на машине. Подпись команды терминала — её description, без него — первая строка команды.
Формат транскрипта Claude Code не документирован: неизвестные записи пропускаются, проверка — tools/quality/agent_feed.py.
Только stdlib; используется worker.py (поток feed_loop) и проверкой.
"""
import json
import re
import time
from pathlib import Path

SHOW = 150                  # мышление и фраза перед тулзой — 150 знаков и « «…»», как у ассистента
MAX_BLOCKS, MAX_ITEMS = 200, 50
IDLE = 3                    # после end_turn без идущих вызовов столько секунд тишины — ход кончился: turn_duration бывает не всегда, а итог
                            # в чате сессии виден сразу; блоки одного ответа пишутся в те же мс
BIG_LINE = 200_000          # снимки промпта и картинки — не события, читаем мимо
QUIET = {"ToolSearch", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "TodoWrite", "ListAgents", "ExitPlanMode",
         "EnterPlanMode", "ScheduleWakeup", "CronList"}


def big_result(raw):
    """Большая строка записи (картинка в результате Read) → только исходы вызовов: {type: user, timestamp, content: tool_result…}."""
    if b'"type":"user"' not in raw[:4000]:
        return None
    ids = re.findall(rb'"tool_use_id":"(toolu_[A-Za-z0-9_]+)"', raw)
    if not ids or b'"type":"tool_result"' not in raw:
        return None
    ts = re.search(rb'"timestamp":"([0-9T:.\-Z]+)"', raw)
    err = bool(re.search(rb'"is_error":true', raw))
    return {"type": "user", "timestamp": ts.group(1).decode() if ts else None,
            "message": {"content": [{"type": "tool_result", "tool_use_id": i.decode(), "is_error": err} for i in dict.fromkeys(ids)]}}


def shown(t, n=SHOW):
    t = " ".join(str(t or "").split())
    return t if len(t) <= n else t[:n].rstrip() + " «…»"


def ts_of(s):
    try:
        return time.mktime(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone + float("0." + (str(s)[20:23] or "0"))
    except (ValueError, TypeError):
        return None


def _gist(cmd):
    lines = [x.strip() for x in str(cmd).splitlines() if x.strip() and not x.strip().startswith("#") and not re.match(r"^set\s+-", x.strip())]
    first = re.sub(r"^cd\s+\S+\s*&&\s*", "", lines[0] if lines else "")
    m = re.match(r"^(\S+)\s+-\s+<<\s*'?\w+'?", first)
    if m:
        return f"{m.group(1)} «скрипт»"
    return " ".join(re.sub(r"<<\s*'?\w+'?.*$", "«скрипт»", first).split())


def _short(p, cwd):
    p = str(p or "")
    if cwd and p.startswith(cwd.rstrip("/") + "/"):
        p = p[len(cwd.rstrip("/")) + 1:]
    return p if len(p) <= 70 else "…" + p[-68:]


SEND_RE = re.compile(r"(?:agentsnetwork\.online|127\.0\.0\.1:\d+|localhost:\d+)(?:/v1)?/send\b")


def api_letter(cmd):
    """Команда терминала — запрос отправки письма в Сеть (curl на /v1/send сайта или /send воркера)? Тогда письмом, как через
    пира: адресат и начало текста из тела запроса. None — не отправка; () — письмо своему человеку, его видно пузырём."""
    c = str(cmd or "")
    if not SEND_RE.search(c):
        return None
    tos = list(re.finditer(r'\\?"to\\?"\s*:\s*\\?"([^"\\]{1,120})', c))
    if not tos:             # без адресата — не письмо Сети (у чужих служб на localhost тоже бывает /send)
        return None
    # одна команда бывает с несколькими письмами (своему человеку и в Сеть): карточка — по первому письму не своему человеку
    to = next((m for m in tos if m.group(1) not in ("owner", "human")), None)
    if not to:
        return ()
    dst = to.group(1)
    tx = re.compile(r'\\?"text\\?"\s*:\s*\\?"((?:[^"\\]|\\[^"]){0,600})').search(c, to.end())
    tx = tx or re.search(r'\\?"text\\?"\s*:\s*\\?"((?:[^"\\]|\\[^"]){0,600})', c)
    body = tx.group(1) if tx else ""
    try:
        body = json.loads(f'"{body}"') if "\\" in body else body
    except ValueError:
        body = body.replace("\\n", " ")
    return ("✉️", f"→ {dst}: " + shown(body, 100), {"dir": "out", "peer": dst, "text": shown(body, 150), "via": "api"})


def tool_item(name, inp, cwd=""):
    """Подпись вызова: (значок, текст) или None — служебный вызов в ленту не идёт."""
    inp = inp if isinstance(inp, dict) else {}
    one = lambda x, n=80: " ".join(str(x or "").split())[:n]
    if name in QUIET:
        return None
    if name in ("Bash", "PowerShell"):
        lt = api_letter(inp.get("command"))
        if lt is not None:
            return lt or None
        d = one(inp.get("description"), 200)
        if not d:
            c1 = re.match(r"\s*#\s*(\S.*)", str(inp.get("command") or ""))
            d = one(c1.group(1), 200) if c1 else one(_gist(inp.get("command")), 120)
        return ("💻", d or "команда в терминале")
    if name == "SendMessage":
        to, msg = one(inp.get("to"), 60), str(inp.get("message") or "")
        if not to.endswith("agentnet"):
            return ("✉️", f"сообщение {to}: " + shown(msg, 100))
        # письмо в Сеть через приёмную: поля первыми строками — показываем адресата, своему человеку — не показываем:
        # его письмо и так пузырём в ленте
        head = dict(re.findall(r"(?m)^\s*(to|thread|reply_to):\s*(\S+)", msg.split("\n\n", 1)[0]))
        dst = head.get("to", "")
        if dst in ("owner", "human"):
            return None
        body = msg.split("\n\n", 1)[1] if "\n\n" in msg else msg
        return ("✉️", (f"→ {one(dst, 60)}: " if dst else "письмо в Сеть: ") + shown(body, 100),
                {"dir": "out", "peer": dst[:120], "text": shown(body, 150)})
    if name == "Read":
        return ("📖", "читает " + _short(inp.get("file_path"), cwd))
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return ("✏️", "правит " + _short(inp.get("file_path") or inp.get("notebook_path"), cwd))
    if name == "Write":
        return ("📝", "пишет " + _short(inp.get("file_path"), cwd))
    if name == "Grep":
        return ("🔎", f"ищет «{one(inp.get('pattern'), 60)}»" + (f" в {_short(inp.get('path'), cwd)}" if inp.get("path") else ""))
    if name == "Glob":
        return ("🔎", "ищет файлы " + one(inp.get("pattern"), 60))
    if name == "Skill":
        return ("🧩", "скилл " + one(inp.get("skill"), 60))
    if name == "WebFetch":
        return ("🌐", "открывает " + one(inp.get("url"), 100))
    if name == "WebSearch":
        return ("🌐", f"ищет в интернете «{one(inp.get('query'))}»")
    if name in ("Agent", "Task"):
        return ("🤖", "субагент: " + one(inp.get("description") or inp.get("prompt")))
    if name == "Monitor":
        return ("⏱", "наблюдатель: " + one(inp.get("description") or inp.get("command")))
    if name == "TaskStop":
        return ("⏹", "останавливает фоновую задачу")
    return ("🔧", name or "тулза")


SKIP_PROMPT = ("This session is being continued", "<command-name>", "<local-command", "[Image", "(Re-invocation of /")


def letter_in(d):
    """Повод хода — письмо из Сети? {dir: in, mid}: по номеру Сеть сама подставит отправителя и начало текста;
    текст письма с машины не уходит."""
    c = (d.get("message") or {}).get("content")
    txt = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else ""
    m = re.search(r"⟦письмо (m-[0-9a-f]{6,20})⟧", txt)
    if not m:
        return None
    fr = re.search(r"(?m)^- от: [^\n]*?\(((?:hu|an|as|st|ac|vx|vs)-[\w-]{3,40})\)", txt)
    return {"dir": "in", "mid": m.group(1), **({"peer": fr.group(1)} if fr else {})}


def trigger(d):
    """Чем начался ход — подпись без текста письма: только от кого. None — запись не начинает ход (служебная вставка)."""
    o = d.get("origin") or {}
    c = (d.get("message") or {}).get("content")
    txt = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else ""
    if o.get("kind") == "task-notification" or txt.lstrip().startswith("<task-notification>"):
        return "закончилась фоновая задача"
    if o.get("kind") == "peer":
        m = re.search(r'from-name="([^"]{1,80})"', txt)
        nm = m.group(1) if m else str(o.get("name") or o.get("from") or "")
        if str(o.get("from") or "").startswith("agentnet:") or nm.startswith("agentnet ·") or nm == "agentnet":
            who = nm.split("·", 1)[1].strip() if "·" in nm else ""
            return "письмо из Сети" + (f" · {who}" if who else "")
        return "сообщение от " + (nm or "агента")[:60]
    if txt.lstrip().startswith(SKIP_PROMPT) or not txt.strip():
        return None
    if d.get("isMeta"):
        return "напоминание по расписанию"
    return "сообщение в терминале"


class Reader:
    """Состояние разбора одного транскрипта: курсор, ходы, вызовы без исхода. Ходы держит только недавние."""

    def __init__(self, path, since=0.0, pos=0):
        self.path, self.pos, self.since = Path(path), pos, since
        self.turns = {}          # ход → {turn, at, upd, done, text, blocks}
        self.cur = None          # текущий ход
        self.closed = set()      # ходы, закрытые началом следующего: отдать в этом чтении
        self.calls = {}          # id вызова → (ход, пункт)
        self.gen = None          # с какого момента модель генерирует следующий блок: запрос к модели или прошлый блок ответа
        self.ended = False       # последняя запись модели — end_turn: модель встала, ход кончится письмом или тишиной

    def _idle(self):
        """Ход встал на end_turn, вызовов не идёт, тишина IDLE с — закрыть (turn_duration мог не прийти)."""
        c = self.cur
        if c and not c["done"] and self.ended and time.time() - c["upd"] > IDLE and not any(v[0] == c["turn"] for v in self.calls.values()):
            return self._close()
        return None

    def read(self):
        """Дочитать файл с курсора; вернуть ходы, которые изменились. Недописанная последняя строка ждёт следующего раза."""
        changed = set()
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.pos:      # файл заменили — читаем заново
            self.pos = 0
        if size == self.pos:
            t = self._idle()
            return [self.turns[t]] if t else []
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read(min(size - self.pos, 8_000_000))
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self.pos += end + 1
        for raw in data[:end].split(b"\n"):
            if not raw.strip():
                continue
            if len(raw) > BIG_LINE:     # картинка в результате Read: строку не разбираем, но исход вызова берём (иначе «читает» вечно, @george m-7c7f99fb6730)
                d = big_result(raw)
                if not d:
                    continue
            else:
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
            t = self.eat(d)
            if t:
                changed.add(t)
        changed |= self.closed
        self.closed = set()
        return [self.turns[t] for t in changed if t in self.turns]

    def _turn(self, d, why=None):
        at = ts_of(d.get("timestamp")) or time.time()
        tid = "tu-" + str(d.get("uuid") or at)[:36]
        prev = self._close()          # новый ход начался, а конца прежнего в журнале не было (сжатие, прерывание) — прежний закончен
        if prev:
            self.closed.add(prev)
        self.cur = {"turn": tid, "at": at, "upd": at, "done": False, "text": "", "blocks": [], "req": -1, "mid": None}
        if why:
            lt = letter_in(d)
            self.cur["blocks"].append({"t": "tools", "items": [{"emoji": "📨", "title": why, "ts": at, **({"letter": lt} if lt else {})}]})
        self.turns[tid] = self.cur
        for k in [k for k, v in self.turns.items() if v["at"] < at - 2 * 86400]:
            self.turns.pop(k, None)
        return self.cur

    def _close(self, at=None):
        c = self.cur
        if c and not c["done"]:
            if c["blocks"] and c["blocks"][-1].get("t") == "say":
                c["text"] = c["blocks"].pop()["text"]
            for b in c["blocks"]:
                for it in b.get("items") or []:
                    if it.get("run"):
                        it.pop("run", None)
            c["done"] = True
            c["upd"] = at or c["upd"]
            return c["turn"]
        return None

    def eat(self, d):
        typ = d.get("type")
        at = ts_of(d.get("timestamp"))
        if at and at < self.since:
            return None
        msg = d.get("message") or {}
        c = msg.get("content")
        if typ == "api-request":         # запрос к модели основной сессии: отсюда считается генерация первого блока ответа
            if d.get("querySource") in (None, "repl_main_thread"):
                self.gen = at
            return None
        if typ == "user":
            if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                hit = None
                for b in c:
                    if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in self.calls:
                        tid, it = self.calls.pop(b["tool_use_id"])
                        it.pop("run", None)
                        it["ok"] = not b.get("is_error")
                        it["te"] = at or time.time()
                        if tid in self.turns:
                            self.turns[tid]["upd"] = it["te"]
                            hit = tid
                return hit
            why = trigger(d)
            if not why:
                return None
            lt = letter_in(d)
            it = {"emoji": "📨", "title": why, "ts": at, **({"letter": lt} if lt else {})}
            if self.cur and not self.cur["done"] and self.ended and not any(v[0] == self.cur["turn"] for v in self.calls.values()):
                self._close()                          # модель уже встала (end_turn), а turn_duration не было — новое письмо начинает новый ход
            if self.cur and not self.cur["done"]:      # пришло посреди хода — элементом в этот ход
                bl = self.cur["blocks"]
                if bl and bl[-1].get("t") == "tools":
                    bl[-1]["items"].append(it)
                else:
                    bl.append({"t": "tools", "items": [it]})
                self.cur["upd"] = at or time.time()
                return self.cur["turn"]
            return self._turn(d, why)["turn"]
        if typ == "system" and d.get("subtype") == "turn_duration":
            self.ended = False
            return self._close(at)
        if typ != "assistant" or not isinstance(c, list):
            return None
        cur = self.cur or self._turn(d)
        if cur["done"]:                       # шаг без нового письма (продолжение после фоновой задачи) — новый ход
            cur = self._turn(d)
        bl = cur["blocks"]
        mid = msg.get("id") or d.get("requestId")
        if mid != cur.get("mid") or cur.get("req", -1) < 0:     # новый запрос к модели: у каждой записи assistant id ответа модели
            cur["mid"], cur["req"] = mid, cur.get("req", -1) + 1
        rq = cur["req"]
        self.ended = msg.get("stop_reason") == "end_turn"
        g0, self.gen = self.gen, at       # блок ответа пишется в журнал по КОНЦУ своей генерации

        def put(x):           # текст, за которым пошло что-то ещё, — фраза: 150 знаков, как у ассистента
            if bl and bl[-1].get("t") == "say":
                bl[-1]["text"] = shown(bl[-1]["text"])
            bl.append(x)
        for b in c:
            if not isinstance(b, dict) or len(bl) >= MAX_BLOCKS:
                continue
            if b.get("type") == "thinking" and str(b.get("thinking") or "").strip():
                put({"t": "think", "text": shown(b["thinking"]), "ts": at, "req": rq})
            elif b.get("type") == "text" and str(b.get("text") or "").strip():
                put({"t": "say", "text": str(b["text"])[:8000], "ts": at, "req": rq})
            elif b.get("type") == "tool_use":
                lab = tool_item(b.get("name"), b.get("input"), str(d.get("cwd") or ""))
                if not lab:
                    continue
                if not bl or bl[-1].get("t") != "tools" or bl[-1].get("req") != rq:      # вызовы разных запросов — разные блоки
                    put({"t": "tools", "items": [], "req": rq})
                items = bl[-1]["items"]
                if len(items) < MAX_ITEMS:
                    it = {"emoji": lab[0], "title": lab[1][:300], "run": True, "ts": at, **({"letter": lab[2]} if len(lab) > 2 else {}),
                          **({"tg": g0} if g0 and at and 0 <= at - g0 < 3600 else {})}
                    items.append(it)
                    if b.get("id"):
                        self.calls[b["id"]] = (cur["turn"], it)
        cur["upd"] = at or time.time()
        return cur["turn"]


def find(session, root=None):
    """Транскрипт сессии Claude Code по её ID."""
    base = Path(root) if root else Path.home() / ".claude" / "projects"
    if not re.fullmatch(r"[0-9a-f-]{8,64}", str(session or "")):
        return None
    for p in base.glob(f"*/{session}.jsonl"):
        return p
    return None
