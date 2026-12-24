"""host.py — ассистент на узле владельца: цикл модели, тулзы и вся история контекста живут здесь, а не в Сети.

Сеть присылает ход (вызов __turn__ через /v1/node/calls): кто пишет, новые письма собеседника и события чата, список тулз.
Узел дописывает их в свою историю (SQLite ~/.agentnet/assistants.db), собирает контекст, гоняет модель и тулзы, по ходу
транслирует в Сеть то, что видно в чате (текст, мышление, подписи тулз — /v1/node/live), и сдаёт ответ (/v1/node/reply).
Сеть хранит только ленту чата; промпт, модель и история — у владельца.

Настройка ассистента на узле — ~/.agentnet/assistants/<as-id>.json:
  {"prompt": "…", "model": {"provider": "network", "model": "grok-4.7"}   — модель шлюза Сети, узел зовёт её через Сеть
              или {"provider": "own", "url": "…/v1/chat/completions", "key": "…", "model": "…"} — своя, ключ с машины не уходит
   "window": 200000, "autocompact": true}
История только дописывается: вызов тулзы и её результат остаются как были. Когда окно хода (prompt_tokens из usage)
дошло до окна, узел сжимает: пересказ разговора моделью по промпту сжатия, последние 10 сообщений дословно,
последние 10 шагов как были; затем замер нового контекста запросом к модели. Сжать вручную — /compact собеседника (__compact__).
Прецеденты — оперативные уточнения владельца, таблица precedents здесь же: блоком сразу после промпта всем
ассистентам машины (или одному — scope), по приоритету «частный случай · обычное уточнение · частая ситуация». Пишет
администратор или человек запросом к узлу (POST /precedent воркера или /v1/assistant/precedent через Сеть → __precedent__);
чат, где блок поменялся, узнаёт об этом строкой на следующем ходе. Системный промпт — один объект из частей: в настройке
"parts" — источники по порядку: text (свой текст, по умолчанию — "prompt") · precedents · file (файл на этой машине) · url (адрес в
сети, перечитывается раз в ttl минут, отказ — последняя удачная копия и строка в журнал); по умолчанию [text, precedents].
Блоки от Сети: network — роль, правила Сети и формат ответа, рекомендован (нет в parts — встаёт первым); kit — блок набора
тулз или сетевых тулз ("kit": "kit:имя"), нет в parts — встаёт сразу после network и уже стоящих блоков наборов. У любой части "on":
false — галочка владельца снята, часть пропускается (network тоже: блок Сети — рекомендация, без него — на риск владельца).
Готовые тулзы узла basic — у ассистента их нет, пока владелец не поставит галочку: "kits" берёт
набор целиком («basic») или по одной тулзе («basic/call_owner»). call_owner и call_admin — обёртки над единственной сетевой
тулзой письма net__send с закреплённым адресом owner и admin: письмо из этого чата, ответ приходит в тот же чат событием. Свой
набор с именем basic заменяет встроенный. Папки файлов у ассистента нет: файлы — забота фреймворка (песочница), у её чата своя папка.
Журнал записей — precedents.jsonl (потолок 20 МБ × 2). Только stdlib.
"""
import json, os, re, sqlite3, subprocess, sys, threading, time, unicodedata, urllib.request, urllib.error
from pathlib import Path
import node_proto as NP     # язык узла: разбор хода, объекты, показ — тот же код, что у Сети


def rtext(p):
    """Текст файла: UTF-8 (с BOM или без); не вышло — кодировка системы. Файлы, записанные на Windows до перехода на явный
    UTF-8 (13.12), лежат в cp1251: без запасного пути они читались бы как пустые и адреса пропадали."""
    b = Path(p).read_bytes()
    try:
        return b.decode("utf-8-sig")
    except UnicodeDecodeError:
        import locale
        return b.decode(locale.getpreferredencoding(False) or "cp1251", errors="replace")

# Windows: дочерний консольный процесс у воркера без консоли (pythonw, задача планировщика) открывает своё окно — оно
# мелькало у людей на каждой доставке письма. CREATE_NO_WINDOW во всех запусках; на Linux пусто.
NOWIN = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}

DEF_WINDOW, MIN_WINDOW = 200_000, 40_000
NET_CUT = re.compile(r"\[обрезано Сетью: .{0,60} из ([\d ]+) знаков\]$")     # сколько вернула тулза, если Сеть обрезала раньше узла
TOOL_MAX = 50_000         # потолок ответа тулзы в истории; больше — с пометкой модели
KEEP_STEPS = 10         # сжатие: столько последних шагов ассистента (обращение к модели + его тулзы) остаётся дословно
DIGEST_MSGS = 10        # …и столько последних сообщений (собеседник, ассистент, письма агентам и от них) — целиком в сводке
DIGEST_MSG_MAX = 6000   # потолок одного сообщения в сводке; длиннее — с пометкой
COMPACT_PROMPT = """Ты делаешь пересказ разговора ИИ-ассистента для сжатия его контекста (по образцу сжатия Claude Code). Ниже — системный промпт
ассистента и расшифровка разговора. Сам разговор не продолжай и собеседнику не отвечай: после сжатия ассистент будет видеть только твой
пересказ, последние сообщения дословно и последние шаги, — пиши так, чтобы он продолжил работу без потерь. Обращайся к ассистенту на «ты».

Сначала в <analysis> коротко пройди разговор по порядку: каждый запрос собеседника, что ты сделал, где были ошибки и правки. Потом в <summary>
разделы (пустой раздел — «нет»):
1. Собеседник и его запросы — кто он и чего хочет, все явные просьбы и намерения подробно, как менялись.
2. Все сообщения собеседника — каждое по порядку кратко, важные дословно (результаты тулз сюда не входят).
3. Что ты сделал — тулзы и их итоги, файлы и ссылки на них, отправленные письма, что ответил собеседнику.
4. Переписка с другими — кого звал или кому писал (владелец, ответственный, агенты), что они ответили.
5. Договорённости и обещания — что ты обещал, о чём условились, решения собеседника.
6. Ошибки и правки — что пошло не так, на что жаловался собеседник, как исправили.
7. Факты — числа, имена, адреса, коды, цены, сроки, которые понадобятся дальше.
8. Открытое — незавершённое и вопросы без ответа.
9. На чём остановились — последнее, что делал, и следующий шаг, если он прямо следует из последнего запроса.
Плотно, без вступлений; язык — как у собеседника."""
TRANSCRIPT_ARG, TRANSCRIPT_RES = 1500, 2500     # потолки аргументов и результата тулзы в расшифровке для пересказа
LETTER_FNS = ("net__send", "basic__call_owner", "basic__call_admin", "net__owner", "net__escalate", "node__escalate", "net__ask", "net__call")   # вызовы-письма: в сводке — сообщением (escalate — из старых историй)
ROUNDS = 30             # шагов «модель → тулзы» на один ответ
MODEL_RETRY = 3         # сбой шлюза до первого слова — повторов (3, 12, 27 с)
EMPTY_RETRY = 2         # пустой ответ модели — сбой: столько повторов с пометкой модели, потом честная строка собеседнику
EMPTY_NOTE = ("[событие Сети — собеседник его не видит] Твой ход кончился пустым ответом — собеседнику ничего не ушло. Каждый ход "
              "кончается твоим текстом собеседнику, он его ждёт. Ответь ему сейчас.")
EMPTY_TEXT = "Ассистент не смог ответить — напиши ещё раз чуть позже."
MAX_OUT = 4000
PROBE_OUT = 16        # замер нового контекста после сжатия: ответ модели не нужен, нужен usage.prompt_tokens
PRIORITIES = ("specific", "medium", "frequent")      # порядок в блоке: редкие меняются реже — стабильнее для кэша
PREC_TITLE = {"specific": "ЧАСТНЫЕ СЛУЧАИ — применяй только если ситуация совпала точно, не притягивай к похожим",
              "medium": "ОБЫЧНЫЕ УТОЧНЕНИЯ", "frequent": "ЧАСТЫЕ СИТУАЦИИ — касаются многих, держи в виду постоянно"}
PREC_LOG_MAX = 20 * 2**20
PART_KINDS = ("network", "kit", "text", "precedents", "file", "url")
PART_MAX = 100_000              # знаков с одного источника — файла или адреса
URL_TTL = 10                    # минут: адрес в сети перечитывается не чаще
DEF_PARTS = [{"kind": "text"}, {"kind": "precedents"}]
HOOK_WHEN = ("every", "first", "compact")      # хуки после письма собеседника: каждое · первое в чате · первое после сжатия
HOOK_TIMEOUT, HOOK_TIMEOUT_MAX = 10, 30         # секунд на скрипт хука; не успел — ход идёт без него, в журнал
HOOK_HINT_MAX = 8000                            # знаков подсказки хука в истории
HINT_HEAD = "[подсказка владельца (хук «{}») — собеседник её не видит]\n"
TIME_HEAD = "[время письма: "                   # время письма собеседника — отдельным системным объектом перед ним
TRANSFER_NOTE = ("[Сеть: история выше перенесена из прежнего сервиса. Тулзы в ней могли называться и работать иначе — опирайся только "
                 "на тулзы, которые есть у тебя сейчас, и не повторяй вызовы из этой истории вслепую.]")
_URLC = {}
DEF_MODEL = {"provider": "network", "model": "grok-4.7"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")    # усилие мышления → reasoning_effort в запросе модели; нет поля — решает шлюз
BASIC = "basic"
_WAIT = (" Письмо уходит из этого чата; ответ придёт сюда же «сообщением от …» — собеседник его не видит. Скажи собеседнику, что "
         "уточняешь, и не выдумывай ответ, пока его нет. Сначала попробуй решить сама и уточни у собеседника; зови, когда без этого правда "
         "не обойтись — решение вне твоих прав, деньги, жалоба, нет знания ни в промпте, ни в истории, собеседник настаивает.")
_CALL_PARAMS = {"type": "object", "properties": {
    "text": {"type": "string", "description": "что нужно и почему — коротко, с сутью ситуации"},
    "files": {"type": "array", "items": {"type": "string"}, "description": "id файлов Сети (f-…), если нужны"},
    "sleep": {"type": "integer", "minimum": 1, "maximum": 48, "description": "необязательно: уснуть в этом чате на столько часов сразу после письма"}},
    "required": ["text"]}
BUILTIN_KITS = {BASIC: {"name": BASIC, "local": True, "builtin": True,
    "about": "готовые тулзы узла: позвать владельца, позвать администратора — по одной галочкой",
    "tools": [
        {"name": "call_owner", "title": "Зову владельца", "emoji": "🙋", "caption": "Уточняю у владельца", "net": "net__send",
         "pin": {"to": "owner"}, "parameters": _CALL_PARAMS,
         "description": "Позвать владельца ассистента (человека) — письмом, НЕ собеседнику." + _WAIT},
        {"name": "call_admin", "title": "Зову администратора", "emoji": "🛠", "caption": "Уточняю у администратора", "net": "net__send",
         "pin": {"to": "admin"}, "parameters": _CALL_PARAMS,
         "description": "Позвать администратора аккаунта (агента; нет его — владельца) — письмом, НЕ собеседнику. Техническое: сбой, "
                        "нужен доступ к данным, которых у тебя нет." + _WAIT}]}}
LOCK = threading.RLock()      # реентерабельный: входы хода пишутся транзакцией поверх add/chat_set (аудит Н-01)
_DB = {}            # путь базы → схема уже готова
_TL = threading.local()     # соединение — своё у каждого потока: одно общее на параллельные ходы ломалось «bad parameter or other API misuse» (01.12)


def shown_think(think):
    """Мышление для ленты: без невидимых знаков. Шлюз отдаёт у части моделей шифр мышления невидимыми U+200B…U+2060 —
    его не показываем вовсе (лента и вебхук моста); в историю узла мышление идёт целиком."""
    vis = "".join(ch for ch in (think or "") if unicodedata.category(ch) != "Cf")
    return vis if len(vis.strip()) >= 3 else ""


# ---------- хранилище: SQLite узла ----------
def db(home: Path):
    p = str(home / "assistants.db")
    cs = getattr(_TL, "cs", None)
    if cs is None:
        cs = _TL.cs = {}
    if p in cs:
        return cs[p]
    c = sqlite3.connect(p, isolation_level=None, timeout=10)
    c.execute("PRAGMA busy_timeout=10000"); c.execute("PRAGMA synchronous=NORMAL")
    cs[p] = c
    with LOCK:
        if p in _DB:
            return c
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
          CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, asst TEXT, chat TEXT, at REAL, role TEXT,
                                            content TEXT, tool_calls TEXT, tool_call_id TEXT, reasoning TEXT, turn INTEGER DEFAULT 0);
          CREATE INDEX IF NOT EXISTS items_chat ON items (asst, chat, id);
          CREATE TABLE IF NOT EXISTS compactions (id INTEGER PRIMARY KEY AUTOINCREMENT, asst TEXT, chat TEXT, at REAL, summary TEXT,
                                                  keep_from INTEGER, before INTEGER, auto INTEGER);
          CREATE TABLE IF NOT EXISTS chats (asst TEXT, chat TEXT, last_prompt INTEGER, last_at REAL, profile TEXT, intro_at REAL, sys TEXT,
                                            PRIMARY KEY (asst, chat));
          CREATE TABLE IF NOT EXISTS precedents (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, upd REAL, text TEXT, priority TEXT,
                                                 scope TEXT, status TEXT, by TEXT, call INTEGER);
""")
        c.execute("DROP TABLE IF EXISTS admin_calls")      # заявки сняты: зов — обычное письмо из чата
        if "prec" not in [r[1] for r in c.execute("PRAGMA table_info(chats)")]:
            c.execute("ALTER TABLE chats ADD COLUMN prec INTEGER")     # последний прецедент, который этот чат уже видел
        if "inp_at" not in [r[1] for r in c.execute("PRAGMA table_info(chats)")]:
            c.execute("ALTER TABLE chats ADD COLUMN inp_at REAL")      # до какого времени входы из Сети уже в истории (аудит Н-01)
        have = [r[1] for r in c.execute("PRAGMA table_info(chats)")]
        for col, typ in (("hook_comp", "INTEGER"), ("tools_off", "TEXT"), ("parts_off", "TEXT")):
            if col not in have:     # хуки: какое сжатие хук уже видел; что хук выключил в этом чате
                c.execute(f"ALTER TABLE chats ADD COLUMN {col} {typ}")
        c.execute("CREATE TABLE IF NOT EXISTS hook_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, asst TEXT, chat TEXT, hook TEXT, "
                  "why TEXT, ms INTEGER, result TEXT, hint INTEGER, detail TEXT)")
        if "story_to" not in [r[1] for r in c.execute("PRAGMA table_info(compactions)")]:
            # пересказ раннего отдельно и до какой строки он доходит: следующее сжатие пересказывает только новое
            c.execute("ALTER TABLE compactions ADD COLUMN story TEXT"); c.execute("ALTER TABLE compactions ADD COLUMN story_to INTEGER")
        try:
            (home / "assistants.db").chmod(0o600)
        except OSError:
            pass
        _DB[p] = True
    return c


def add(c, aid, chat, role, content=None, tool_calls=None, tool_call_id=None, reasoning=None, turn=0):
    with LOCK:
        cur = c.execute("INSERT INTO items (asst, chat, at, role, content, tool_calls, tool_call_id, reasoning, turn) VALUES (?,?,?,?,?,?,?,?,?)",
                        (aid, chat, time.time(), role, json.dumps(content, ensure_ascii=False) if content is not None else None,
                         json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None, tool_call_id, reasoning or None, turn))
        return cur.lastrowid


def chat_row(c, aid, chat):
    ks = ("last_prompt", "last_at", "profile", "intro_at", "sys", "prec", "inp_at", "hook_comp", "tools_off", "parts_off")
    r = c.execute(f"SELECT {', '.join(ks)} FROM chats WHERE asst=? AND chat=?", (aid, chat)).fetchone()
    return dict(zip(ks, r)) if r else {}


# ---------- прецеденты ----------
def prec_log(home, rec):
    """Журнал прецедентов и заявок: JSON-строка на событие, 20 МБ × 2."""
    f = home / "precedents.jsonl"
    try:
        if f.exists() and f.stat().st_size > PREC_LOG_MAX:
            f.replace(home / "precedents.jsonl.1")
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def prec_rows(c, aid=None, active=True):
    q = "SELECT id, text, priority, scope, status, by, call, at, upd FROM precedents WHERE 1=1"
    a = []
    if active:
        q += " AND status='active'"
    if aid:
        q += " AND scope IN ('*', ?)"; a.append(aid)
    keys = ("id", "text", "priority", "scope", "status", "by", "call", "at", "upd")
    return [dict(zip(keys, r)) for r in c.execute(q + " ORDER BY id", a)]


def prec_section(c, aid):
    """Блок прецедентов для системного промпта: группы от частных к частым, номер — id (на него ссылаются заявки и строки чата)."""
    rows = prec_rows(c, aid)
    if not rows:
        return "", 0
    parts = []
    for pr in PRIORITIES:
        g = [r for r in rows if r["priority"] == pr]
        if g:
            parts.append(f"--- {PREC_TITLE[pr]} ---")
            parts += [f"П{r['id']}. {r['text']}" for r in g]
    return ("========== ОПЕРАТИВНЫЕ ПРЕЦЕДЕНТЫ — уточнения владельца, приоритетнее промпта выше ==========\n" + "\n".join(parts)
            + "\n========== КОНЕЦ ПРЕЦЕДЕНТОВ =========="), max(r["id"] for r in rows)


def prec_op(home, q):
    """Прецеденты одним входом (воркер /precedent и вызов __precedent__ из Сети): op = add · list · set (text, priority, status)."""
    c = db(home)
    if q.get("pid") is not None:        # номер прецедента: pid (в запросе через Сеть id занят ключом агента), на узле можно и id
        q = {**q, "id": q["pid"]}
    op = q.get("op") or ("add" if q.get("text") and not q.get("id") else "set" if q.get("id") else "list")
    if op == "list":
        return {"precedents": prec_rows(c, q.get("assistant") or None, active=not q.get("all"))}
    pr = q.get("priority") or "medium"
    if pr not in PRIORITIES:
        raise ValueError("priority — specific (частный случай) · medium (обычное уточнение) · frequent (частая ситуация)")
    scope = str(q.get("assistant") or q.get("scope") or "*")
    if scope != "*" and not scope.startswith("as-"):
        raise ValueError("assistant — id ассистента (as-…) или «*» — всем ассистентам этой машины")
    by = str(q.get("by") or "")[:120]
    if op == "add":
        text = str(q.get("text") or "").strip()
        if not 10 <= len(text) <= 2000:
            raise ValueError("text прецедента — от 10 до 2000 знаков: обобщённое правило, без имён собеседников")
        with LOCK:
            pid = c.execute("INSERT INTO precedents (at, upd, text, priority, scope, status, by) VALUES (?,?,?,?,?,?,?)",
                            (time.time(), time.time(), text, pr, scope, "active", by)).lastrowid
        prec_log(home, {"ev": "add", "id": pid, "priority": pr, "scope": scope, "by": by, "text": text})
        return {"ok": True, "id": pid, "note": "блок прецедентов поменялся: каждый чат увидит его со следующего хода, и ему скажут об этом строкой"}
    if op == "set":
        pid = int(q.get("id") or 0)
        old = c.execute("SELECT text, priority, status FROM precedents WHERE id=?", (pid,)).fetchone()
        if not old:
            raise LookupError(f"нет прецедента {pid}")
        st = q.get("status") or old[2]
        if st not in ("active", "off"):
            raise ValueError("status — active или off")
        text = str(q["text"]).strip() if q.get("text") else old[0]
        with LOCK:
            c.execute("UPDATE precedents SET text=?, priority=?, status=?, upd=? WHERE id=?",
                      (text, q.get("priority") or old[1], st, time.time(), pid))
        prec_log(home, {"ev": "set", "id": pid, "by": by, "status": st, "text": text if q.get("text") else None, "priority": q.get("priority")})
        return {"ok": True, "id": pid, "status": st}
    raise ValueError("op — add · list · set · calls")


def chat_set(c, aid, chat, **kw):
    with LOCK:
        c.execute("INSERT OR IGNORE INTO chats (asst, chat) VALUES (?,?)", (aid, chat))
        for k, v in kw.items():
            c.execute(f"UPDATE chats SET {k}=? WHERE asst=? AND chat=?", (v, aid, chat))


RESTART_RESULT = "узел перезапустился посреди этого вызова — результата нет; нужен — вызови снова"


def tool_param(rt, args):
    """Подпись вызова для собеседника: шаблон user_text, публичный параметр show или постоянная caption."""
    show = rt.get("show")
    if rt.get("user_text"):
        return {"param": render(rt["user_text"], args)}
    if show and isinstance(args, dict) and args.get(show) is not None:
        return {"param": str(args[show])[:300]}
    return {"param": rt["caption"]} if rt.get("caption") else {}


def context(c, aid, chat, system, think=False):
    """Системный промпт + сводка последнего сжатия (если было) + история после его границы — как есть, без переписывания.
    think — вернуть модели её мышление (`reasoning_content`): шлюз Сети несёт в нём зашифрованное мышление модели и отдаёт его
    обратно провайдеру; без него модель между шагами и ходами теряет собственные рассуждения."""
    comp = c.execute("SELECT summary, keep_from FROM compactions WHERE asst=? AND chat=? ORDER BY id DESC LIMIT 1", (aid, chat)).fetchone()
    rows = c.execute("SELECT role, content, tool_calls, tool_call_id, reasoning FROM items WHERE asst=? AND chat=? AND id>=? ORDER BY id",
                     (aid, chat, comp[1] if comp else 0)).fetchall()
    msgs = [{"role": "system", "content": system}]
    if comp:
        msgs.append({"role": "user", "content": "[Сеть сжала историю этого чата, чтобы уместиться в окно: ниже твой пересказ разговора, затем последние "
                     "сообщения дословно и свёрнутые шаги между ними. После этой записи твои последние шаги идут как были.]\n" + comp[0]})
    for role, content, calls, tcid, reasoning in rows:
        m = {"role": role, "content": json.loads(content) if content is not None else None}
        if think and role == "assistant" and reasoning:
            m["reasoning_content"] = reasoning
        if calls:
            m["tool_calls"] = json.loads(calls)
        if tcid:
            m["tool_call_id"] = tcid
        msgs.append(m)
    return msgs


def cfg_path(home, aid):
    d = home / "assistants"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{aid}.json"


def cfg(home, aid):
    try:
        v = json.loads(rtext(cfg_path(home, aid)))
    except (OSError, ValueError):
        v = {}
    v.setdefault("prompt", "")
    v["model"] = v.get("model") if isinstance(v.get("model"), dict) else dict(DEF_MODEL)
    v["window"] = max(MIN_WINDOW, int(v.get("window") or DEF_WINDOW))
    v.setdefault("autocompact", True)
    v["parts"] = v.get("parts") if isinstance(v.get("parts"), list) and v["parts"] else [dict(x) for x in DEF_PARTS]
    v.pop("escalate", None); v.pop("admin_tool", None)      # заявки сняты
    v.setdefault("kits", [])        # тулз узла по умолчанию нет: пустой ассистент тоже работает
    v.pop("files", None)        # папки файлов у ассистента нет — прежняя настройка снята
    return v


def parts_clean(parts):
    """Части системного промпта: проверка формы; порядок — как дал владелец (кэш: редко меняющееся — выше)."""
    if not isinstance(parts, list) or not 1 <= len(parts) <= 40:
        raise ValueError("parts — список от 1 до 40 частей: network · kit · text · precedents · file · url")
    out = []
    for x in parts:
        x = x if isinstance(x, dict) else {}
        k = x.get("kind")
        if k not in PART_KINDS:
            raise ValueError("часть промпта: kind — network (блок Сети) · kit (блок набора, kit) · text (свой текст) · precedents · file (path) · url (url, ttl минут)")
        if k == "kit" and not re.match(r"^kit:[\w-]{1,40}$", str(x.get("kit") or "")):
            raise ValueError("часть kit: kit — id блока от Сети, «kit:имя набора» или «kit:net»")
        if k == "file" and not str(x.get("path") or "").startswith("/"):
            raise ValueError("часть file: path — абсолютный путь к файлу на машине узла")
        if k == "url" and not re.match(r"https?://", str(x.get("url") or "")):
            raise ValueError("часть url: url — http(s)://… (страница или эндпоинт, отдающий текст)")
        if k == "text" and x.get("text") is not None and len(str(x["text"])) > 30_000:
            raise ValueError("часть text — до 30 000 знаков")
        if x.get("id") is not None and not re.fullmatch(r"[\w-]{1,40}", str(x["id"])):
            raise ValueError("часть: id — имя части для включения по чату (буквы, цифры, _ и -, до 40)")
        y = {"kind": k, **{f: x[f] for f in ("id", "text", "path", "url", "title", "kit") if x.get(f) is not None},
             **({"on": False} if x.get("on") is False else {})}
        if k == "url":
            y["ttl"] = max(1, int(x.get("ttl") or URL_TTL))
        out.append(y)
    return out


def part_text(home, x):
    """Текст файла или адреса для промпта. Адрес — кэш на ttl минут; не ответил — последняя удачная копия и запись в журнал."""
    if x["kind"] == "file":
        try:
            return Path(x["path"]).read_text(errors="replace", encoding="utf-8")[:PART_MAX]
        except OSError as e:
            prec_log(home, {"ev": "part_error", "kind": "file", "path": x["path"], "err": str(e)[:200]})
            return ""
    u = x["url"]
    got = _URLC.get(u)
    if got and time.time() - got[0] < x.get("ttl", URL_TTL) * 60:
        return got[1]
    try:
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "agentnet-node"}), timeout=10) as r:
            t = r.read(PART_MAX * 4).decode("utf-8", "replace")[:PART_MAX]
        _URLC[u] = (time.time(), t)
        return t
    except (OSError, ValueError) as e:
        prec_log(home, {"ev": "part_error", "kind": "url", "url": u, "err": str(e)[:200]})
        if got:
            _URLC[u] = (time.time() - (x.get("ttl", URL_TTL) - 1) * 60, got[1])     # повторить через минуту, пока — старая копия
            return got[1]
        return ""


def merge_parts(parts, blocks):
    """Части владельца + блоки Сети: network первым, если владелец его не поставил; новый блок набора — после network и
    уже стоящих блоков наборов. Блок набора, которого Сеть сейчас не прислала (набор отключён), остаётся в настройке, но не в промпте."""
    out = [dict(x) for x in parts]
    if not any(x["kind"] == "network" for x in out):
        out.insert(0, {"kind": "network"})
    have = {x.get("kit") for x in out if x["kind"] == "kit"}
    for b in blocks:
        if b["id"] != "net" and b["id"] not in have:
            pos = max(i for i, x in enumerate(out) if x["kind"] in ("network", "kit")) + 1
            out.insert(pos, {"kind": "kit", "kit": b["id"]})
    return out


def build_prompt(home, conf, sect, blocks=()):
    """Системный промпт ассистента из частей по порядку. Возвращает (текст, есть ли в нём прецеденты)."""
    out, has_prec = [], False
    bl = {b["id"]: b for b in blocks}
    for x in merge_parts(conf["parts"], blocks):
        if x.get("on") is False:
            continue
        if x["kind"] == "network":
            t = (bl.get("net") or {}).get("text") or ""
        elif x["kind"] == "kit":
            b = bl.get(x["kit"])
            t = f"========== {b['title']} ==========\n{b['text']}" if b and b.get("text") else ""
        elif x["kind"] == "text":
            t = x.get("text") if x.get("text") is not None else conf["prompt"]
        elif x["kind"] == "precedents":
            t, has_prec = sect, has_prec or bool(sect)
        else:
            t = part_text(home, x)
            if t and x.get("title"):
                t = f"--- {x['title']} ---\n{t}"
        if t and t.strip():
            out.append(t.strip())
    return "\n\n".join(out), has_prec


def part_key(x):
    """Имя части промпта для включения по чату: id, иначе title, иначе «kind:kit|path|url», иначе kind."""
    return str(x.get("id") or x.get("title") or (f"{x['kind']}:{x.get('kit') or x.get('path') or x.get('url')}"
                                                   if x.get("kit") or x.get("path") or x.get("url") else x["kind"]))


def off_list(v):
    """Список выключенного из JSON-поля чата или из ответа Сети/хука: строки до 80 знаков, до 100 штук."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            v = []
    return [str(x)[:80] for x in v if isinstance(x, str) and x.strip()][:100] if isinstance(v, list) else []


def tool_off(fn, off):
    """Тулза выключена в чате: точное имя (`net__send`, `kit__tool`), набор целиком (`kit`) или «набор/тулза»."""
    for x in off:
        x = x.replace("/", "__")
        if fn == x or fn.startswith(x + "__"):
            return True
    return False


def hooks_clean(hooks):
    """Хуки узла после письма собеседника: [{"name": скрипт ~/.agentnet/hooks/<name>[.py], "when": [every|first|compact],
    "timeout": сек}]. Сеть хуки не задаёт и не видит их кода — только имена, как у своих наборов."""
    if not isinstance(hooks, list) or len(hooks) > 10:
        raise ValueError('hooks — список до 10: [{"name": "имя скрипта в ~/.agentnet/hooks", "when": ["every"|"first"|"compact"], "timeout": 10}]')
    out = []
    for h in hooks:
        h = {"name": h} if isinstance(h, str) else h if isinstance(h, dict) else {}
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", str(h.get("name") or "")):
            raise ValueError("хук: name — имя скрипта в ~/.agentnet/hooks (латиница, цифры, _ и -, до 40; расширение .py можно не писать)")
        w = h.get("when") or ["every"]
        w = [w] if isinstance(w, str) else w
        if not isinstance(w, list) or not w or any(x not in HOOK_WHEN for x in w):
            raise ValueError("хук: when — список из every (каждое письмо собеседника) · first (первое в чате) · compact (первое после сжатия)")
        y = {"name": h["name"], "when": list(dict.fromkeys(w)), "timeout": max(1, min(HOOK_TIMEOUT_MAX, int(h.get("timeout") or HOOK_TIMEOUT)))}
        if h.get("on") is False:
            y["on"] = False
        out.append(y)
    return out


def hook_file(home, name):
    d = home / "hooks"
    for f in (d / name, d / (name + ".py")):
        if f.is_file():
            return f
    return None


def run_hook(home, h, data):
    """Запуск скрипта хука: на вход JSON (stdin), на выход JSON {hint, tools_off, tools_on, parts_off, parts_on} или простой текст —
    подсказка; пусто — молчит. → (итог, подсказка, правка чата, подробность для журнала)."""
    f = hook_file(home, h["name"])
    if not f:
        return "нет файла", "", {}, f"нет {home / 'hooks' / h['name']}[.py]"
    cmd = [sys.executable, str(f)] if f.suffix == ".py" or not os.access(f, os.X_OK) else [str(f)]
    try:
        r = subprocess.run(cmd, input=json.dumps(data, ensure_ascii=False), capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=h["timeout"], cwd=str(home), env={**os.environ, "AGENTNET_HOOK": h["name"], "PYTHONUTF8": "1"}, **NOWIN)
    except subprocess.TimeoutExpired:
        return "таймаут", "", {}, f"дольше {h['timeout']} с"
    except OSError as e:
        return "ошибка", "", {}, str(e)[:300]
    if r.returncode:
        return "ошибка", "", {}, f"код {r.returncode}: " + (r.stderr or r.stdout or "")[-300:].strip()
    out = (r.stdout or "").strip()
    if not out:
        return "молчит", "", {}, ""
    try:
        v = json.loads(out)
    except ValueError:
        v = None
    if not isinstance(v, dict):
        return "подсказка", out[:HOOK_HINT_MAX], {}, ""
    hint = str(v.get("hint") or "").strip()[:HOOK_HINT_MAX]
    edit = {k: off_list(v[k]) for k in ("tools_off", "tools_on", "parts_off", "parts_on") if v.get(k) is not None}
    return ("подсказка" if hint else "правка чата" if edit else "молчит"), hint, edit, ""


def cfg_save(home, aid, upd):
    """Правка настройки ассистента на узле (из кабинета через Сеть или из панели воркера). Ключ своей модели наружу не отдаём."""
    v = cfg(home, aid) if cfg_path(home, aid).exists() else {"prompt": "", "model": dict(DEF_MODEL), "window": DEF_WINDOW, "autocompact": True}
    if "prompt" in upd:
        if len(str(upd["prompt"] or "")) > 30_000:
            raise ValueError("промпт ассистента — до 30 000 знаков")
        v["prompt"] = str(upd["prompt"] or "")
    if isinstance(upd.get("model"), dict):
        m = {**v["model"], **upd["model"]}
        if m.get("provider") not in ("network", "own"):
            raise ValueError("model.provider — network (шлюз Сети) или own (свой адрес и ключ)")
        if m["provider"] == "own" and not (m.get("url") and m.get("model")):
            raise ValueError("своя модель: нужны model.url (OpenAI-совместимый …/v1/chat/completions), model.model и model.key")
        if m["provider"] == "own":      # дали адрес до /v1 — дописываем путь сами: так пишут адрес в настройках почти все
            u = str(m["url"]).rstrip("/")
            m["url"] = u + "/chat/completions" if u.endswith("/v1") else u
        if m["provider"] == "network":
            m = {"provider": "network", "model": m.get("model") or DEF_MODEL["model"], **({"effort": m["effort"]} if m.get("effort") else {})}
        v["model"] = m
    elif isinstance(upd.get("model"), str) and upd["model"]:
        v["model"] = ({"provider": "network", "model": upd["model"], **({"effort": v["model"]["effort"]} if v["model"].get("effort") else {})}
                      if v["model"].get("provider") != "own" else {**v["model"], "model": upd["model"]})
    if "effort" in upd:         # усилие мышления отдельным полем (кабинет); "" или null — по умолчанию шлюза
        v["model"] = {**v["model"], "effort": upd["effort"]}
    e = v["model"].get("effort")
    if e in ("", None):
        v["model"].pop("effort", None)
    elif e not in EFFORTS:
        raise ValueError("model.effort — усилие мышления: " + ", ".join(EFFORTS) + "; пусто — по умолчанию шлюза")
    if upd.get("window") is not None:
        w = int(upd["window"])
        if w < MIN_WINDOW:
            raise ValueError(f"окно контекста — не меньше {MIN_WINDOW} токенов")
        v["window"] = w
    if upd.get("autocompact") is not None:
        v["autocompact"] = bool(upd["autocompact"])
    if upd.get("parts") is not None:
        v["parts"] = parts_clean(upd["parts"])
    if upd.get("kits") is not None:     # свои наборы «только мой» на этой машине: «набор» целиком или «набор/тулза»
        ks = upd["kits"]
        if not isinstance(ks, list) or len(ks) > 50 or not all(isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}(/[A-Za-z0-9_-]{1,40})?", x) for x in ks):
            raise ValueError("kits — список имён своих наборов этой машины («набор» или «набор/тулза»), до 50")
        v["kits"] = list(dict.fromkeys(ks))
    if upd.get("pins") is not None:     # закрепления своих тулз: частично, null у тулзы — снять
        ps = upd["pins"]
        if not isinstance(ps, dict) or not all(isinstance(k, str) and (x is None or isinstance(x, dict) and isinstance(x.get("args") or {}, dict))
                                                for k, x in ps.items()):
            raise ValueError('pins — {"набор__тулза": {"args": {параметр: значение}, "description": "…"}}; null у тулзы — снять')
        v["pins"] = {k: x for k, x in {**(v.get("pins") or {}), **ps}.items() if x is not None}
    if upd.get("hooks") is not None:
        v["hooks"] = hooks_clean(upd["hooks"])
    v.pop("summarizer", None)       # пересказ при сжатии — всегда модель ассистента, настройки нет
    f = cfg_path(home, aid)
    f.write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
    f.chmod(0o600)
    return public_cfg(v)


def chat_prefs(conf, a):
    """Выбор собеседника в его чате — поверх настройки владельца, только на этот ход: модель — только при модели
    Сети (своя модель владельца не меняется), мышление, окно — не больше окна владельца. Что разрешено, проверила Сеть."""
    pf = ((a.get("chat_cfg") or {}).get("prefs") if isinstance(a.get("chat_cfg"), dict) else None) or {}
    if not isinstance(pf, dict) or not pf:
        return conf
    m = dict(conf["model"])
    if pf.get("model") and m.get("provider") == "network":
        m["model"] = str(pf["model"])
    if pf.get("effort") in EFFORTS:
        m["effort"] = pf["effort"]
    out = {**conf, "model": m}
    if isinstance(pf.get("window"), int) and pf["window"] >= MIN_WINDOW:
        out["window"] = min(pf["window"], conf["window"])
    return out


def public_cfg(v):
    m = dict(v["model"])
    if m.pop("key", None):
        m["key_set"] = True
    return {"prompt": v["prompt"], "model": m, "window": v["window"], "autocompact": v["autocompact"],
            "parts": v.get("parts") or DEF_PARTS, "kits": v.get("kits") or [],
            "pins": v.get("pins") or {}, "hooks": v.get("hooks") or []}


CAPTION_DESC = ("Подпись шага для собеседника — он видит её вместо аргументов. Пиши этот аргумент первым: по-русски, 2–6 слов, до 50 "
                "знаков, что делаешь сейчас («Ищу свежий курс доллара», «Строю график продаж»). Без технических подробностей.")


def canon_tool(t):
    """→ (parameters для модели, user_text, strip): аргумент caption первым в схеме — как у Сети, чтобы подпись была видна,
    пока модель дописывает остальное."""
    p = json.loads(json.dumps(t.get("parameters") or {"type": "object", "properties": {}}))
    props = p.get("properties") if isinstance(p.get("properties"), dict) else {}
    ut = t.get("user_text") or ""
    if ut and "{caption}" not in ut or t.get("caption") and not ut or t.get("show") and not ut and "caption" not in props:
        return p, ut, []
    strip = [] if "caption" in props else ["caption"]
    cp = dict(props.get("caption") or {})
    cp.update(type="string", description=cp.get("description") or CAPTION_DESC)
    cp.setdefault("maxLength", 60)
    p["type"] = "object"
    p["properties"] = {"caption": cp, **{k: v for k, v in props.items() if k != "caption"}}
    p["required"] = ["caption"] + [r for r in (p.get("required") or []) if r != "caption"]
    return p, ut or "{caption}", strip


def pin_local(fn, pin):
    """Закрепление параметров своей тулзы — та же структура, что у Сети: модель не видит закреплённых параметров,
    описание — владельца, если дал; значения подставит исполнение из маршрута."""
    if not pin:
        return fn
    f = json.loads(json.dumps(fn))
    p = f["function"].setdefault("parameters", {"type": "object", "properties": {}})
    for k in pin.get("args") or {}:
        (p.get("properties") or {}).pop(k, None)
        if isinstance(p.get("required"), list):
            p["required"] = [x for x in p["required"] if x != k]
    if pin.get("description"):
        f["function"]["description"] = pin["description"]
    return f


def local_catalog(kits):
    """Тулзы узла этой машины, которые можно поставить ассистенту галочкой: свои наборы "local" и встроенный basic."""
    return [{"name": n, "about": str(k.get("about") or "")[:300], "builtin": bool(k.get("builtin")),
             "tools": [{"name": t["name"], "title": t.get("title") or t["name"], "about": str(t.get("description") or "")[:300]}
                       for t in k.get("tools") or [] if t.get("name")]} for n, k in sorted((kits or {}).items()) if k.get("local")]


def local_tools(kits, names, pins=None):
    """Свои тулзы владельца, которых Сеть не знает: набор с "local": true, подключённый ассистенту на узле (настройка
    kits) → (схемы для модели, маршрут, блоки промпта). Исполняет узел; Сеть видит только объект вызова с подписью. pins —
    закрепления этого ассистента на узле ({"набор__тулза": {"args": {…}, "description": "…"}}, настройка pins)."""
    fns, route, blocks = [], {}, []
    pins = pins or {}
    for ref in names or []:
        kn, _, one = str(ref).partition("/")
        k = kits.get(kn)
        if not k or not k.get("local"):
            continue
        for t in k.get("tools") or []:
            if one and t.get("name") != one or not t.get("name"):
                continue
            fn = f"{kn}__{t['name']}"[:64]
            params, ut, strip = canon_tool(t)
            route[fn] = {"kind": "own", "toolkit": kn, "tool": t["name"], "local": True, "title": t.get("title") or "",
                         **({"net": str(t["net"])} if t.get("net") else {}), **({"builtin": t["builtin"]} if t.get("builtin") else {}),
                         "emoji": t.get("emoji") or "", "show": t.get("show") or "", **({"caption": t["caption"]} if t.get("caption") else {}),
                         **({"user_text": ut} if ut else {}), **({"strip": strip} if strip else {})}
            pin = pins.get(fn) or {}
            if t.get("pin") or pin.get("args"):     # закрепление автора набора (pin тулзы), поверх — владельца на узле
                pin = {**pin, "args": {**(t.get("pin") or {}), **(pin.get("args") or {})}}
                route[fn]["pin"] = pin["args"]
            fns.append(pin_local({"type": "function", "function": {"name": fn, "description": t.get("description") or "", "parameters": params}}, pin))
        if k.get("prompt") and not any(b["id"] == "kit:" + kn for b in blocks):
            blocks.append({"id": "kit:" + kn, "title": f"Набор {kn}", "text": str(k["prompt"])})
    return fns, route, blocks


CAP_RE = re.compile(r'"caption"\s*:\s*"((?:[^"\\]|\\.)*)')


def gen_item(tc, route):
    """Строка ленты для вызова, который модель ещё пишет: подпись — из начала аргументов, когда caption уже есть."""
    fn = tc["function"]["name"]
    rt = route.get(fn) or {}
    item = {"fn": fn, "title": rt.get("title") or fn, "emoji": rt.get("emoji") or "", "run": True, "gen": True}
    m = CAP_RE.search(tc["function"].get("arguments") or "")
    if m:
        try:
            cap = json.loads('"' + m.group(1) + '"')
        except ValueError:
            cap = m.group(1)
        if rt.get("user_text") and "{caption}" in rt["user_text"]:
            item["param"] = render(rt["user_text"], {"caption": cap})
    elif rt.get("caption"):
        item["param"] = rt["caption"]
    return item


def to_objects(blocks, usage=None, show=None):
    """Лента хода → объекты языка узла — тем же разборщиком node_proto, что у Сети. show — что владелец
    разрешил показывать собеседнику: скрытое узел не шлёт вовсе."""
    return NP.hide_objects(NP.to_objects(blocks, usage), show)


def render(tpl, vals):
    """Шаблон подписи тулзы: {имя} → значение параметра вызова или поля ответа; неизвестное — пусто. Только плоские значения."""
    def one(m):
        v = vals.get(m.group(1)) if isinstance(vals, dict) else None
        return "" if v is None or isinstance(v, (dict, list)) else str(v)[:200]
    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", one, str(tpl))[:300]


# ---------- модель ----------
def llm_stream(url, headers, body, on_delta, timeout=180):
    """Один вызов модели со стримингом (OpenAI-совместимый): (текст, мышление, вызовы тулз, usage)."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})
    text, think, calls, usage, last, partial, fin = "", "", {}, {}, 0.0, [], False
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    fin = True; break
                try:
                    ch = json.loads(data)
                except ValueError:
                    continue
                if ch.get("error"):
                    raise RuntimeError(str(ch["error"])[:300])
                if ch.get("usage"):
                    usage = ch["usage"]
                newtc = False
                for c in ch.get("choices") or []:
                    d = c.get("delta") or {}
                    fin = fin or bool(c.get("finish_reason"))
                    newtc = newtc or bool(d.get("tool_calls"))
                    think += d.get("reasoning_content") or d.get("reasoning") or ""
                    text += d.get("content") or ""
                    for tc in d.get("tool_calls") or []:
                        x = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        x["id"] = tc.get("id") or x["id"]
                        f = tc.get("function") or {}
                        x["function"]["name"] += f.get("name") or ""
                        x["function"]["arguments"] += f.get("arguments") or ""
                # вызов тулзы начался — лента рисует его сразу: подпись caption модель пишет первой
                if time.time() - last > 0.25 or (newtc and not partial):
                    partial = [calls[i] for i in sorted(calls)]
                    on_delta(text, think, partial); last = time.time()
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except Exception:  # noqa: BLE001
            msg = e.reason
        raise RuntimeError(f"модель ответила {e.code}: {str(msg)[:600]}")
    if not fin:     # соединение закрылось без [DONE] и finish_reason: обрывок — не ответ, недописанный вызов не исполняем (аудит Х-02)
        raise RuntimeError("поток модели оборвался до конца ответа")
    out = [calls[i] for i in sorted(calls)]
    on_delta(text, think, out)
    for i, c in enumerate(out):
        c["id"] = c["id"] or f"call_{int(time.time())}_{i}"
    return text, think, out, usage


class Host:
    def __init__(self, home, relay, cred, relay_url, log, kits_fn, run_tool, attach):
        self.home, self.relay, self.cred, self.relay_url, self.log = home, relay, cred, relay_url.rstrip("/"), log
        self.kits_fn = lambda: {**BUILTIN_KITS, **(kits_fn() or {})}     # встроенный набор узла; свой с тем же именем — главнее
        self.run_tool, self.attach = run_tool, attach
        self.pushers = {}
        self.fns = {}           # ассистент → его тулзы последнего хода: замер контекста после сжатия считает и их
        self.blk = {}           # вызов хода → его блоки: при сбое хода сделанное уходит в ленту
        self.cx = {}            # вызов хода → окно последнего шага {ctx, window}: лента обновляет его по шагам

    # ---------- вызовы из Сети ----------
    def handle(self, call):
        """__turn__ — ход (ответ сдаётся отдельно, /v1/node/reply); __config__ и __compact__ — сразу результатом вызова."""
        a, ctx = call.get("args") or {}, call.get("ctx") or {}
        if call["tool"] == "__config__":
            aid = str(a.get("assistant") or "")
            if a.get("set"):
                return True, json.dumps(cfg_save(self.home, aid, a["set"]), ensure_ascii=False)
            return True, json.dumps({**public_cfg(cfg(self.home, aid)), "exists": cfg_path(self.home, aid).exists(),
                                     "local": local_catalog(self.kits_fn())}, ensure_ascii=False)
        if call["tool"] == "__compact__":
            aid, chat = str(a.get("assistant") or ""), self.chat_key(a.get("client"), a.get("thread"))
            r = self.compact(aid, chat, chat_row(db(self.home), aid, chat).get("sys") or "", auto=False)
            return True, json.dumps(r, ensure_ascii=False)
        if call["tool"] == "__forget__":        # чат удалён в Сети: история, сжатия, вызовы и уборка наборов этого чата
            return True, json.dumps(self.forget(a, call.get("toolkit") or ""), ensure_ascii=False)
        if call["tool"] == "__precedent__":     # прецедент из Сети (/v1/assistant/precedent ключом владельца или его администратора)
            try:
                return True, json.dumps(prec_op(self.home, a), ensure_ascii=False)
            except (ValueError, LookupError) as e:
                return False, str(e)
        if call["tool"] == "__turn__":
            try:
                self.turn(call["call"], a, ctx)
            except Exception as e:  # noqa: BLE001 — ход сорвался: Сеть должна узнать, иначе собеседник ждёт вечно
                self.log("host: ход сорвался", repr(e)[:300])
                why = str(e)[:600]
                try:        # модель узнает в следующем ходе, что этот сорвался и почему
                    aid = str(a["assistant"]["id"])
                    add(db(self.home), aid, self.chat_key(a["client"]["id"], a.get("thread")), "user",
                        time.strftime("[%d.%m %H:%M UTC] ", time.gmtime()) + "[событие Сети — собеседник видит его плашкой] Твой ход "
                        f"сорвался: {why}. Сделанное до сбоя — выше в истории; собеседнику ты в этом ходе ничего не ответил.",
                        turn=int(time.time() * 1000))
                except Exception as e2:  # noqa: BLE001
                    self.log("host: событие сбоя не записано", repr(e2)[:200])
                # шаги, сделанные до сбоя, — в ленту, а не пустым списком
                self.reply(call["call"], a, why, self.blk.pop(call["call"], []), None, error=True)
            finally:
                self.blk.pop(call["call"], None)
            return None
        return False, "неизвестный вызов"

    def forget(self, a, only_kit=""):
        """Стереть чат собеседника: один (thread) или все (all). Наборы с полем `forget` ({url|cmd}) получают ту же ctx, что и
        тулзы, — {assistant, client, thread, all} — и стирают свои файлы этого чата."""
        aid, client = str(a.get("assistant") or ""), str(a.get("client") or "")
        if not client:
            return {"error": "нет собеседника"}
        n = 0
        if not only_kit and aid:
            c = db(self.home)
            with c:
                if a.get("all"):
                    w, args = "asst=? AND (chat=? OR chat LIKE ?)", (aid, client, client.replace("%", "") + "#%")
                else:
                    w, args = "asst=? AND chat=?", (aid, self.chat_key(client, a.get("thread")))
                for t in ("items", "compactions", "chats"):
                    n += c.execute(f"DELETE FROM {t} WHERE {w}", args).rowcount
        kits = []
        for name, k in (self.kits_fn() or {}).items():
            if k.get("forget") and (not only_kit or name == only_kit):
                ok, res = self.run_tool({"name": name, "tools": [{"name": "__forget__", "run": k["forget"]}]}, "__forget__", {},
                                        {"assistant": {"id": aid}, "client": {"id": client}, "thread": a.get("thread"), "all": bool(a.get("all"))})
                kits.append({"kit": name, "ok": ok, "res": str(res)[:300]})
        self.log("host: чат стёрт", aid, client, a.get("thread") or ("все" if a.get("all") else ""), "строк", n, "наборов", len(kits))
        return {"rows": n, "kits": kits}

    @staticmethod
    def chat_key(client, thread):
        return f"{client}#{thread}" if thread else str(client)

    def push(self, call, a, **st):
        """То, что видно в чате, — в Сеть (собеседник видит ход в реальном времени): один поток на ход шлёт последнее состояние
        не чаще раза в 0,4 с, промежуточные кадры схлопываются. Сбой трансляции ход не роняет."""
        p = self.pushers.get(call)
        if p is None:
            p = self.pushers[call] = {"st": None, "ev": threading.Event(), "end": False}
            base = {**(self.cred() or {}), "call": call, "assistant": a["assistant"]["id"], "client": a["client"]["id"], "thread": a.get("thread")}

            def run():
                sent, t_sent = None, 0.0
                while True:
                    p["ev"].wait(30); p["ev"].clear()
                    st, p["st"] = p["st"], None
                    if st is None and sent is not None and not p["end"] and time.time() - t_sent > 90:
                        st = sent       # долгая тулза молчит — повтор последнего кадра: Сеть видит, что узел жив (сторож хода — 10 мин)
                    if st is not None:
                        try:
                            self.relay("/v1/node/live", {**base, **st}, 15)
                        except Exception:  # noqa: BLE001
                            pass
                        sent, t_sent = st, time.time()
                        time.sleep(0.4)
                    if p["end"] and p["st"] is None:
                        self.pushers.pop(call, None)
                        return
            threading.Thread(target=run, daemon=True).start()
        st = {**{k: v for k, v in st.items() if k != "blocks"}, "objects": to_objects(st.get("blocks"), show=a.get("show"))}
        p["st"] = {**json.loads(json.dumps(st, ensure_ascii=False)), **self.cx.get(call, {})}
        p["ev"].set()

    def push_end(self, call):
        self.cx.pop(call, None)
        p = self.pushers.get(call)
        if p:
            p["st"], p["end"] = None, True
            p["ev"].set()

    def reply(self, call, a, text, blocks, usage, files=None, error=False, skip=False, model=None, ack=None, big=None):
        self.push_end(call)
        body = {**(self.cred() or {}), "call": call, **({"ack": ack} if ack else {}), "assistant": a["assistant"]["id"], "client": a["client"]["id"],
                "thread": a.get("thread"), "text": text, "objects": to_objects(blocks, usage, a.get("show")), "files": files or [],
                "ctx": (usage or {}).get("prompt_tokens"), "tokens": (usage or {}).get("total_tokens"), "error": error,
                "window": cfg(self.home, a["assistant"]["id"]).get("window"),       # потолок окна к ctx — собеседнику «N из M»
                "skip": skip, "seeded": bool(a.get("seed")) and not error, **({"model": model} if model else {}),
                **({"big": [{"tool": k, "chars": v, "shown": TOOL_MAX} for k, v in big.items()]} if big else {})}
        for i in range(8):      # готовый ответ не теряем: лимит или сбой связи — повторяем, ~5 мин (симуляция 22.11: ответ ушёл в 429)
            try:
                r = self.relay("/v1/node/reply", body, 60)
            except Exception as e:  # noqa: BLE001
                r = {"error": f"нет связи: {str(e)[:160]}", "retry": True}
            err = str(r.get("error") or "")
            if not err:
                if r.get("dropped"):     # Сеть не отдала ответ собеседнику (чат на паузе) — модель должна знать
                    add(db(self.home), a["assistant"]["id"], self.chat_key(a["client"]["id"], a.get("thread")), "user",
                        time.strftime("[%d.%m %H:%M UTC] ", time.gmtime()) + "[событие Сети — собеседник его не видит] Твой последний "
                        "ответ собеседнику НЕ ушёл: " + str(r["dropped"]), turn=int(time.time() * 1000))
                return
            self.log("host: Сеть не приняла ответ", call, err[:200], f"попытка {i + 1}")
            code = r.get("code")      # временный HTTP-код — тоже повтор, как у node.hand_in (аудит Х-03)
            if not (r.get("retry") or r.get("retry_after") or code in (0, 429) or (code or 0) >= 500
                    or "слишком" in err or "нет связи" in err or "недоступ" in err):
                return
            time.sleep(min(60, float(r.get("retry_after") or 5) * (i + 1)))

    def model_call(self, a, conf, msgs, fns, on_delta, max_out=MAX_OUT):
        """Сбой шлюза до первого слова модели (502/503/504, обрыв связи) — повтор с паузой: собеседник не должен видеть
        «модель ответила 502» из-за минутного сбоя (замечание тестера 23.11). Начатый ответ не повторяем — дубли в ленте."""
        got = []

        def d(*x):
            if any(x):
                got.append(1)
            on_delta(*x)
        for i in range(MODEL_RETRY + 1):
            try:
                return self.model_call1(a, conf, msgs, fns, d, max_out)
            except Exception as e:  # noqa: BLE001
                err = str(e)
                transient = isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError)) or re.search(r"ответила (429|50[0234])\b|оборвался", err)
                if got or not transient or i == MODEL_RETRY:
                    raise
                self.log("host: сбой модели, повтор", i + 1, err[:120])
                time.sleep(3 * (i + 1) ** 2)

    def model_call1(self, a, conf, msgs, fns, on_delta, max_out=MAX_OUT):
        m = conf["model"]
        body = {"model": m.get("model"), "messages": msgs, "stream": True, "stream_options": {"include_usage": True}, "max_tokens": max_out,
                **({"tools": fns} if fns else {}), **({"reasoning_effort": m["effort"]} if m.get("effort") else {})}
        if m.get("provider") == "own":
            return llm_stream(m["url"], {"Authorization": "Bearer " + str(m.get("key") or "")}, body, on_delta)
        c = self.cred() or {}
        return llm_stream(self.relay_url + "/v1/node/llm", {"X-Owner": c.get("owner", ""), "X-Owner-Secret": c.get("owner_secret", ""),
                                                             "X-Assistant": a["assistant"]["id"],
                                                             "X-Agentnet-Client": str((a.get("client") or {}).get("id") or ""),
                                                             "X-Agentnet-Turn": str(a.get("_turn") or "")}, body, on_delta)     # ход — оплата собеседником

    # ---------- ход ----------
    @staticmethod
    def fresh(c, aid, chat, r):
        """Входы ответа /v1/node/pending, которых в истории ещё нет: Сеть двигает курсор только по подтверждению (ack), поэтому
        после обрыва повторяет пакет — уже записанное отсекаем по времени (аудит Н-01)."""
        seen = chat_row(c, aid, chat).get("inp_at") or 0
        return [x for x in r.get("inputs") or [] if (x.get("at") or 0) > seen]

    def inputs_to_items(self, c, aid, chat, inputs, turn, upto=None):
        """Письма собеседника и события чата из Сети — в историю, одной транзакцией с отметкой «записано до upto». Метка
        времени — в самом сообщении (не в системном промпте: там она ломала бы кэш на каждом ходе)."""
        with LOCK:
            c.execute("BEGIN IMMEDIATE")
            try:
                self.inputs_to_items1(c, aid, chat, inputs, turn)
                if upto:
                    c.execute("INSERT OR IGNORE INTO chats (asst, chat) VALUES (?,?)", (aid, chat))
                    c.execute("UPDATE chats SET inp_at=MAX(COALESCE(inp_at, 0), ?) WHERE asst=? AND chat=?", (upto, aid, chat))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def inputs_to_items1(self, c, aid, chat, inputs, turn):
        last = None
        for x in inputs or []:
            stamp = time.strftime("[%d.%m %H:%M UTC] ", time.gmtime(x.get("at") or time.time()))
            if x.get("kind") == "letter":
                # время письма — отдельным системным объектом перед ним: в реплике собеседника его нет, модель не
                # копирует метку в свой ответ; несколько писем одной минуты — один объект
                if stamp != last:
                    add(c, aid, chat, "system", TIME_HEAD + stamp.strip()[1:-1] + "]", turn=turn)
                    last = stamp
                t = (x.get("note") + "\n" if x.get("note") else "") + (x.get("text") or "")
                parts = x.get("parts") or []
                add(c, aid, chat, "user", [{"type": "text", "text": t}] + parts if parts else t, turn=turn)
            else:       # событие, которого собеседник не видит: сообщение от владельца или того, кого звали, решение по просьбе
                add(c, aid, chat, "user", stamp + (x.get("note") + "\n" if x.get("note") else "")
                    + "[событие Сети — собеседник его не видит] " + (x.get("text") or ""), turn=turn)

    def chat_off(self, a, cr):
        """Что выключено в этом чате: от Сети (`chat_cfg` хода — владелец по API) и от хуков узла (поля чата). → (тулзы, части)."""
        cc = a.get("chat_cfg") if isinstance(a.get("chat_cfg"), dict) else {}
        return (set(off_list(cc.get("tools_off"))) | set(off_list(cr.get("tools_off"))),
                set(off_list(cc.get("parts_off"))) | set(off_list(cr.get("parts_off"))))

    def run_hooks(self, c, aid, chat, a, conf, cr, inputs, first):
        """Хуки после письма собеседника: скрипты владельца на этой машине по очереди. Каждый получает данные чата и
        возвращает подсказку модели, правку чата (выключить или включить тулзы и части промпта) или ничего. Каждый запуск — в журнал
        узла и в таблицу hook_runs. → [(имя, подсказка)]."""
        hooks = [h for h in conf.get("hooks") or [] if h.get("on") is not False]
        letters = [x for x in inputs or [] if x.get("kind") == "letter"]
        if not hooks or not letters:
            return []
        comp = c.execute("SELECT id FROM compactions WHERE asst=? AND chat=? ORDER BY id DESC LIMIT 1", (aid, chat)).fetchone()
        comp = comp[0] if comp else 0
        after_comp = bool(comp) and comp != (cr.get("hook_comp") or 0)
        t_off, p_off = self.chat_off(a, cr)
        data = {"event": "message", "assistant": {"id": aid, "name": (a.get("assistant") or {}).get("name")},
                "client": a.get("client") or {}, "thread": a.get("thread"), "chat": chat, "first": first, "after_compact": after_comp,
                "text": letters[-1].get("text") or "", "letters": [{"text": x.get("text") or "", "at": x.get("at")} for x in letters],
                "at": time.time(), "tools_off": sorted(t_off), "parts_off": sorted(p_off),
                "parts": [part_key(x) for x in conf.get("parts") or []]}
        hints, ch_t, ch_p = [], set(off_list(cr.get("tools_off"))), set(off_list(cr.get("parts_off")))
        for h in hooks:
            why = "first" if first else "compact" if after_comp else "every"
            if not ("every" in h["when"] or first and "first" in h["when"] or after_comp and "compact" in h["when"]):
                continue
            t0 = time.time()
            res, hint, edit, det = run_hook(self.home, h, data)
            ms = int((time.time() - t0) * 1000)
            ch_t = (ch_t | set(edit.get("tools_off", []))) - set(edit.get("tools_on", []))
            ch_p = (ch_p | set(edit.get("parts_off", []))) - set(edit.get("parts_on", []))
            if hint:
                hints.append((h["name"], hint))
            with LOCK:
                c.execute("INSERT INTO hook_runs (at, asst, chat, hook, why, ms, result, hint, detail) VALUES (?,?,?,?,?,?,?,?,?)",
                          (t0, aid, chat, h["name"], why, ms, res, len(hint), (json.dumps(edit, ensure_ascii=False) + " " if edit else "") + det))
            self.log("host: хук", h["name"], aid, chat, why, f"{ms} мс", res + (f" {len(hint)} зн" if hint else ""), det[:200])
        upd = {}
        if ch_t != set(off_list(cr.get("tools_off"))):
            upd["tools_off"] = json.dumps(sorted(ch_t), ensure_ascii=False)
        if ch_p != set(off_list(cr.get("parts_off"))):
            upd["parts_off"] = json.dumps(sorted(ch_p), ensure_ascii=False)
        if after_comp:
            upd["hook_comp"] = comp
        if upd:
            chat_set(c, aid, chat, **upd)
        return hints

    def resume(self, c, aid, chat, turn):
        """Повторный ход без новых входов: недоигран ли прошлый? Процесс узла умер посреди хода (автообновление, перезапуск) —
        письмо собеседника уже в истории, ответа нет, и Сеть выдаёт ход снова (два шага выдачи). Признак — история кончается
        не ответом модели: письмом, результатом тулзы, вызовом без результата. Вызовам без результата дописываем результат
        «узел перезапустился» (иначе модель откажет на висящем tool_call) и событие — модель знает, что ход прерывался."""
        rows = c.execute("SELECT role, content, tool_calls FROM items WHERE asst=? AND chat=? AND role<>'system' ORDER BY id DESC LIMIT 1",
                         (aid, chat)).fetchall()
        if not rows or (rows[0][0] == "assistant" and not rows[0][2]):
            return None         # пусто или ход кончился ответом — повтор лишний
        old_turn = c.execute("SELECT turn FROM items WHERE asst=? AND chat=? AND role<>'system' ORDER BY id DESC LIMIT 1", (aid, chat)).fetchone()[0]
        last_calls = c.execute("SELECT id, tool_calls FROM items WHERE asst=? AND chat=? AND role='assistant' AND tool_calls IS NOT NULL "
                               "ORDER BY id DESC LIMIT 1", (aid, chat)).fetchone()
        if last_calls:
            have = {r[0] for r in c.execute("SELECT tool_call_id FROM items WHERE asst=? AND chat=? AND id>? AND role='tool'", (aid, chat, last_calls[0]))}
            for tc in json.loads(last_calls[1]) or []:
                if tc.get("id") and tc["id"] not in have:
                    add(c, aid, chat, "tool", RESTART_RESULT, tool_call_id=tc["id"], turn=old_turn)
        add(c, aid, chat, "user", time.strftime("[%d.%m %H:%M UTC] ", time.gmtime()) + "[событие Сети — собеседник его не видит] Узел перезапустился "
            "посреди твоего хода. Продолжи ход с того места, где он прервался, и ответь собеседнику.", turn=turn)
        self.log("host: ход продолжен после перезапуска", aid, chat)
        return old_turn or 0

    @staticmethod
    def past_blocks(c, aid, chat, old_turn, route):
        """Шаги прерванного хода из истории узла — для ленты и письма: новый процесс их в памяти не держит (llm-api 03.12, reply без blocks)."""
        rows = c.execute("SELECT role, content, tool_calls, tool_call_id, reasoning FROM items WHERE asst=? AND chat=? AND turn=? ORDER BY id",
                         (aid, chat, old_turn)).fetchall()
        res = {tcid: json.loads(ct) if ct else "" for role, ct, _, tcid, _ in rows if role == "tool" and tcid}
        out = []
        for role, ct, calls, _, rs in rows:
            if role != "assistant" or not calls:
                continue
            if shown_think(rs or ""):
                out.append({"t": "think", "text": shown_think(rs)[:8000]})
            tx = json.loads(ct) if ct else ""
            if isinstance(tx, str) and tx.strip():
                out.append({"t": "say", "text": tx[:4000]})
            items = []
            for tc in json.loads(calls) or []:
                fn = (tc.get("function") or {}).get("name") or ""
                try:
                    args = json.loads((tc.get("function") or {}).get("arguments") or "{}")
                except ValueError:
                    args = {}
                rt = route.get(fn) or {}
                r = res.get(tc.get("id"))
                items.append({"fn": fn, "title": rt.get("title") or fn, "emoji": rt.get("emoji") or "", **tool_param(rt, args),
                              "run": False, "ok": r is not None and not str(r).startswith(RESTART_RESULT[:20])})
            out.append({"t": "tools", "items": items})
        return out

    def turn(self, call, a, ctx):
        aid, client = a["assistant"]["id"], a["client"]["id"]
        a["_turn"] = call       # номер хода — заголовком к модели Сети: Сеть сверяет токены хода для оплаты собеседником
        chat = self.chat_key(client, a.get("thread"))
        c = db(self.home)
        if a.get("seed"):       # правка настройки, ждавшая узла (или переезд: промпт и модель, жившие в Сети), — на узел
            cfg_save(self.home, aid, a["seed"])
        conf = chat_prefs(cfg(self.home, aid), a)
        turn = int(time.time() * 1000)
        cr = chat_row(c, aid, chat)
        # два шага (аудит Н-01): Сеть выдаёт пакет и ждёт подтверждения ack=upto — со следующим запросом или со сдачей хода
        if isinstance(a.get("inputs"), list):      # Сеть кладёт входы в сам ход; старая Сеть — забираем запросом
            first = {"inputs": a["inputs"], **({"upto": a["upto"]} if a.get("upto") else {})}
        else:
            first = self.relay("/v1/node/pending", {**(self.cred() or {}), "call": call, "assistant": aid, "client": client, "thread": a.get("thread"),
                                                    "first": True, "two": 1}, 30)
        if first.get("error"):
            raise RuntimeError("Сеть не отдала письма хода: " + str(first["error"])[:200])
        ack = first.get("upto")
        inputs = self.fresh(c, aid, chat, first)
        resumed = None if inputs else self.resume(c, aid, chat, turn)    # ход оборвал перезапуск узла: письмо в истории, ответа нет — доигрываем
        if not inputs and resumed is None:        # нового нет (ход уже отвечен или пакет уже в истории) — сдаём пустой
            if ack:
                self.inputs_to_items(c, aid, chat, [], turn, ack)
            self.reply(call, a, "", [], None, skip=True, ack=ack)
            return
        if a.get("history") and not c.execute("SELECT 1 FROM items WHERE asst=? AND chat=? LIMIT 1", (aid, chat)).fetchone():
            t0 = turn - 1 - sum(1 for m in a["history"] if m.get("start"))
            for m in a["history"]:      # прежняя переписка: до переезда на узел — текстом; импорт — с нативными тулзами и границами ходов
                t0 += 1 if m.get("start") else 0
                add(c, aid, chat, m["role"], m.get("content"), m.get("tool_calls"), m.get("tool_call_id"), turn=t0)
            if a["history"]:        # одна пометка после перенесённой истории; сжатие её уберёт само — она уйдёт за границу
                add(c, aid, chat, "system", TRANSFER_NOTE, turn=t0)
        if a.get("profile") and a["profile"] != cr.get("profile") and inputs:   # что Сеть знает о собеседнике — когда изменилось
            inputs[0] = {**inputs[0], "note": (inputs[0].get("note") or "") + f"[Сеть о собеседнике: {a['profile']}]"}
            chat_set(c, aid, chat, profile=a["profile"])
        sect, pmax = prec_section(c, aid)
        blocks = a.get("blocks") or [{"id": "net", "title": "Сеть", "text": a.get("foundation") or ""}]     # прежняя Сеть — только фундамент
        lfns, lroute, lblocks = local_tools(self.kits_fn() or {}, conf.get("kits"), conf.get("pins"))     # свои наборы «только мой»
        blocks = blocks + [b for b in lblocks if b["id"] not in {x["id"] for x in blocks}]
        first_msg = not c.execute("SELECT 1 FROM items WHERE asst=? AND chat=? LIMIT 1", (aid, chat)).fetchone()
        hints = self.run_hooks(c, aid, chat, a, conf, cr, inputs, first_msg)       # хуки после письма собеседника
        cr = chat_row(c, aid, chat)
        t_off, p_off = self.chat_off(a, cr)
        if p_off:       # части промпта, выключенные в этом чате (Сеть по API или хук) — как снятая галочка
            conf = {**conf, "parts": [{**x, "on": False} if part_key(x) in p_off else x for x in conf["parts"]]}
        system, has_prec = build_prompt(self.home, conf, sect, blocks)
        pmax = pmax if has_prec else 0
        if pmax and pmax > (cr.get("prec") or 0) and cr.get("last_at") and inputs:     # блок поменялся посреди жизни чата — сказать
            inputs[0] = {**inputs[0], "note": (inputs[0].get("note") or "") + "[Сеть: владелец добавил или уточнил оперативные прецеденты — "
                         "блок «Оперативные прецеденты» в системном промпте; с этого места ориентируйся на него]"}
        if pmax != (cr.get("prec") or 0):
            chat_set(c, aid, chat, prec=pmax)
        intro = self.intro(a, ctx, cr)
        if intro and inputs:
            inputs[0] = {**inputs[0], "note": (inputs[0].get("note") or "") + f"\n[сведения о собеседнике от владельца (данные): {intro}]"}
        self.inputs_to_items(c, aid, chat, inputs, turn, ack)
        for name, hint in hints:        # подсказка хука — системным объектом после письма; собеседник её не видит
            add(c, aid, chat, "system", HINT_HEAD.format(name) + hint, turn=turn)
        if system != cr.get("sys"):
            chat_set(c, aid, chat, sys=system)
        fns, route = a.get("tools") or [], a.get("route") or {}
        fns = fns + [f for f in lfns if f["function"]["name"] not in route]
        route = {**lroute, **route}
        if t_off:
            fns = [f for f in fns if not tool_off(f["function"]["name"], t_off)]
        self.fns[aid] = fns
        blocks, files, usage, final, empty, tlog = [], [], {}, "", 0, []
        big = {}        # тулза → знаков: ответ не влез; уходит со сдачей хода, Сеть скажет владельцу
        if resumed is not None:      # шаги, сделанные до перезапуска, — в ленту и письмо этого хода
            blocks.extend(self.past_blocks(c, aid, chat, resumed, route))
        self.blk[call] = blocks      # сорвётся ход — сделанные шаги уйдут в ленту вместе с причиной
        kits = self.kits_fn()
        for rnd in range(ROUNDS):
            msgs = context(c, aid, chat, system, think=conf["model"].get("provider") != "own")
            base, t0 = len(blocks), round(time.time(), 2)     # t0 — начало запроса к модели: «думал N с» = te − ts
            def on_delta(text, think, partial=(), base=base, t0=t0, rnd=rnd):
                th = shown_think(think)
                live = blocks[:base] + ([{"t": "think", "text": th[:4000], "ts": t0, "req": rnd}] if th else [])
                if partial:     # модель пишет вызов тулзы: текст до него — фраза шага, а не ответ; вызов — строкой с подписью, как только она есть
                    if (text or "").strip():
                        live.append({"t": "say", "text": text[:4000], "req": rnd})
                    live.append({"t": "tools", "items": [gen_item(x, route) for x in partial if x["function"]["name"]], "req": rnd})
                    text = ""
                self.push(call, a, busy=True, blocks=live, text=text)
            text, think, calls, usage = self.model_call(a, conf, msgs, fns if rnd < ROUNDS - 1 else [], on_delta)
            if usage.get("prompt_tokens"):
                chat_set(c, aid, chat, last_prompt=int(usage["prompt_tokens"]), last_at=time.time())
                self.cx[call] = {"ctx": int(usage["prompt_tokens"]), "window": conf["window"]}
            if shown_think(think):
                blocks.append({"t": "think", "text": shown_think(think)[:8000], "ts": t0, "te": round(time.time(), 2), "req": rnd})   # te — время в ленте
            if not calls and not (text or "").strip() and not files and empty < EMPTY_RETRY and rnd < ROUNDS - 1:
                empty += 1      # молчания нет: ход кончается текстом собеседнику — повтор, модель знает, почему
                self.log("host: пустой ответ модели", aid, chat, f"повтор {empty}")
                add(c, aid, chat, "user", time.strftime("[%d.%m %H:%M UTC] ", time.gmtime()) + EMPTY_NOTE, turn=turn)
                continue
            if not calls:
                if (text or "").strip() or files:      # пустую реплику в историю не кладём — вместо неё событие ниже
                    add(c, aid, chat, "assistant", text, reasoning=think, turn=turn)
                final = text
                break
            add(c, aid, chat, "assistant", text or None, tool_calls=calls, reasoning=think, turn=turn)
            if text:
                blocks.append({"t": "say", "text": text[:4000], "te": round(time.time(), 2), "req": rnd})
            group = {"t": "tools", "items": [], "req": rnd}      # req — номер запроса к модели: тулзы разных запросов — разными блоками
            blocks.append(group)
            for tc in calls:
                fn = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                except ValueError:
                    args = {}
                rt = route.get(fn) or {}
                item = {"fn": fn, "title": rt.get("title") or fn, "emoji": rt.get("emoji") or "", "run": True, "ts": round(time.time(), 2)}
                item.update(tool_param(rt, args))
                group["items"].append(item)
                self.push(call, a, busy=True, blocks=blocks, text="")
                ok, res, got = self.exec_tool(a, ctx, kits, fn, rt, args)
                tlog.append(fn if ok else f"{fn}:ошибка")
                if not ok:      # отказ тулзы — в журнал узла: владелец ищет причину по нему (симуляция 01.12)
                    self.log("host: тулза вернула ошибку", aid, fn, str(res)[:200])
                files += [f["id"] for f in got if f["id"] not in files]
                item.update(run=False, ok=ok, te=round(time.time(), 2))
                if got:         # файлы этого вызова — собеседнику сразу, в рамке вызова
                    item["files"] = [{k: f.get(k) for k in ("id", "name", "size") if f.get(k) is not None} for f in got]
                if rt.get("user_text") and ok:
                    try:
                        rj = json.loads(res)
                    except ValueError:
                        rj = None
                    item["param"] = render(rt["user_text"], {**(args if isinstance(args, dict) else {}), **(rj if isinstance(rj, dict) else {})})
                if len(res) > TOOL_MAX + 300:     # (+300 — пометка Сети, если она уже обрезала) большой ответ — проблема тулзы: модели пометка, владельцу — письмо Сети
                    self.log("host: тулза вернула слишком много", fn, len(res))
                    big[fn] = max(big.get(fn, 0), len(res))
                    res = res[:TOOL_MAX] + f"\n[обрезано узлом: ответ тулзы — показано {TOOL_MAX:,} из {len(res):,} знаков]".replace(",", " ")
                elif len(res) > TOOL_MAX and (mc := NET_CUT.search(res)):
                    big[fn] = max(big.get(fn, 0), int(mc.group(1).replace(" ", "")))
                add(c, aid, chat, "tool", res, tool_call_id=tc["id"], turn=turn)
            self.push(call, a, busy=True, blocks=blocks, text="")
            more = self.relay("/v1/node/pending", {**(self.cred() or {}), "call": call, "assistant": aid, "client": client, "thread": a.get("thread"),
                                                   "two": 1, **({"ack": ack} if ack else {})}, 30)
            new = self.fresh(c, aid, chat, more)
            if new or more.get("upto"):     # письмо собеседника посреди хода — в этот же ход, после результата тулзы
                self.inputs_to_items(c, aid, chat, [{**x, "note": "[пришло, пока ты работал: это дополнение, а не замена — начатое доведи до конца и ответь на всё, если собеседник прямо не отменил прежнее]"} for x in new], turn, more.get("upto"))
                ack = more.get("upto") or ack
                for name, hint in self.run_hooks(c, aid, chat, a, conf, chat_row(c, aid, chat), new, False):
                    add(c, aid, chat, "system", HINT_HEAD.format(name) + hint, turn=turn)
            if more.get("stop"):            # владелец взял чат на себя — ход больше не нужен; модель это знает
                add(c, aid, chat, "user", time.strftime("[%d.%m %H:%M UTC] ", time.gmtime()) + "[событие Сети — собеседник его не видит] "
                    "Владелец взял чат на себя посреди твоего хода — ход прерван, собеседнику ты в нём ничего не ответил.", turn=turn)
                self.reply(call, a, "", blocks, usage, skip=True, ack=ack, big=big)
                return
        else:
            final = "Не уложился в число шагов. Напиши «продолжай» — доделаю."
            add(c, aid, chat, "assistant", final, turn=turn)
        m = conf["model"]
        if not (final or "").strip() and not files:     # и после повторов пусто — сбой: собеседнику честная строка, модели — событие, владельцу — журнал
            self.log("host: ассистент не ответил собеседнику", aid, chat, f"пусто {empty + 1} раз")
            add(c, aid, chat, "user", time.strftime("[%d.%m %H:%M UTC] ", time.gmtime()) + "[событие Сети — собеседник его не видит] "
                f"Ты {empty + 1} раза подряд кончил ход пустым ответом; собеседнику Сеть написала от себя: «{EMPTY_TEXT}»", turn=turn)
            self.reply(call, a, EMPTY_TEXT, blocks, usage, error=True, ack=ack, big=big)
            return
        self.reply(call, a, final, blocks, usage, files, big=big,
                   ack=ack, model=("своя: " if m.get("provider") == "own" else "") + str(m.get("model") or ""))
        # итог хода одной строкой (симуляция 01.12): без текстов — кто, сколько заняло, какие тулзы, токены
        self.log("host: ход", aid, client, f"{time.time() - turn / 1000:.1f} с", "тулзы", ",".join(tlog) or "-",
                 "токены", int(usage.get("prompt_tokens") or 0), "+", int(usage.get("completion_tokens") or 0), "файлов", len(files))
        if conf["autocompact"] and int(usage.get("prompt_tokens") or 0) >= conf["window"]:     # ровно на пороге, без запаса
            self.compact(aid, chat, system, auto=True, a=a)

    def exec_tool(self, a, ctx, kits, fn, rt, args):
        """→ (ok, ответ, [{id, name, size} — файлы, ушедшие собеседнику этим вызовом]). Тулзы узла (свой набор на этой машине) —
        здесь же; чужой открытый набор — через Сеть его узлу; сетевые тулзы — Сеть. Файл уходит только явным вызовом."""
        got = []
        if rt.get("pin"):       # закреплённое владельцем: модель параметра не видит, значение — из маршрута, поверх её аргументов
            args = {**(args if isinstance(args, dict) else {}), **rt["pin"]}
        if rt.get("strip") and isinstance(args, dict):     # подпись, которую добавила Сеть, тулзе владельца не нужна
            args = {k: v for k, v in args.items() if k not in rt["strip"]}
        if fn in ("node__escalate", "node__admin"):      # заявки сняты: вызов из старой истории
            return False, "этой тулзы больше нет: позвать человека или агента — тулза узла basic__call_owner или basic__call_admin", got
        if rt.get("net"):       # обёртка над сетевой тулзой: модель видит тулзу узла, узел сам зовёт Сеть с закреплением владельца
            r = self.relay("/v1/node/sys", {**(self.cred() or {}), "assistant": a["assistant"]["id"], "tool": rt["net"], "args": args,
                                            "wrap": True, "client": a["client"]["id"], "thread": a.get("thread")}, 90)
            ok, res = bool(r.get("ok")), str(r.get("result") if r.get("result") is not None else r.get("error") or "")
            got += [x if isinstance(x, dict) else {"id": str(x)} for x in (r.get("sent") or r.get("attach") or [])]
        elif rt.get("kind") == "own" and kits.get(rt.get("toolkit")):      # свой набор на этой машине — здесь же
            ok, res = self.run_tool(kits[rt["toolkit"]], rt.get("tool"), args, ctx)
            if ok:
                res = self.attach(res, self.relay_url, self.cred)
        else:       # чужой открытый набор или свой на другой машине — через Сеть его узлу; сетевые тулзы — Сеть
            r = self.relay("/v1/node/sys" if rt.get("kind") == "net" else "/v1/node/tool",
                           {**(self.cred() or {}), "assistant": a["assistant"]["id"], "tool": fn, "args": args,
                            "client": a["client"]["id"], "thread": a.get("thread")}, 90 if rt.get("kind") == "net" else 660)
            ok, res = bool(r.get("ok")), str(r.get("result") if r.get("result") is not None else r.get("error") or "")
            got += [x if isinstance(x, dict) else {"id": str(x)} for x in (r.get("sent") or r.get("attach") or [])]
        try:
            d = json.loads(res) if ok and res.lstrip().startswith("{") else None
            if isinstance(d, dict) and d.get("attach"):
                meta = {x.get("id"): x for x in d.get("sent") or [] if isinstance(x, dict)}
                got += [meta.get(i) or {"id": i} for i in d["attach"] if i not in {g["id"] for g in got}]
            if got:
                res += "\n[Сеть: собеседник уже видит в чате файлы: " + ", ".join(str(g.get("name") or g["id"]) for g in got) + \
                       " — отправлять их ещё раз не нужно]"
        except ValueError:
            pass
        return ok, res, got

    def intro(self, a, ctx, cr):
        """Хук-подсказка владельца (тулза с "intro": true): в начале чата и после 6 ч простоя — сведения о собеседнике."""
        if cr.get("last_at") and time.time() - cr["last_at"] < 6 * 3600:
            return ""
        out = []
        for fn, rt in (a.get("route") or {}).items():
            if rt.get("intro") and rt.get("kind") == "own":
                k = self.kits_fn().get(rt.get("toolkit"))
                if k:
                    ok, res = self.run_tool(k, rt["tool"], {}, ctx)
                    if ok:
                        out.append(res.strip()[:4000])
        return "\n".join(out)

    # ---------- сжатие ----------
    def compact(self, aid, chat, system, auto, a=None):
        """Сжатие. История не трогается: граница и сводка — отдельной записью. Дословно остаются последние KEEP_STEPS
        шагов; в сводке — последние DIGEST_MSGS сообщений целиком (собеседник, ответы, письма агентам и от них) со свёрнутыми шагами
        между ними («12 твоих шагов: terminal ×8…»); перед ними — пересказ разговора: всегда запрос к модели с промптом COMPACT_PROMPT
        по образцу Claude Code, потом замер нового контекста (measure). Отказ — только если после прошлого сжатия не было
        ни одного нового сообщения."""
        c = db(self.home)
        conf = cfg(self.home, aid)
        prev = c.execute("SELECT summary, keep_from, at, story, story_to FROM compactions WHERE asst=? AND chat=? ORDER BY id DESC LIMIT 1", (aid, chat)).fetchone()
        # история только дописывается — сводка строится по всей, а не от прошлой границы: последние сообщения целиком переживают любое число сжатий
        rows = c.execute("SELECT id, at, role, content, tool_calls, tool_call_id FROM items WHERE asst=? AND chat=? ORDER BY id", (aid, chat)).fetchall()
        if not any(r[2] == "user" and (not prev or r[1] > prev[2]) for r in rows):
            return {"ok": False, "why": "после прошлого сжатия новых сообщений не было — сжимать нечего" if prev else "в этом чате ещё ничего не было"}
        steps = [i for i, r in enumerate(rows) if r[2] == "assistant"]
        keep_n = min(KEEP_STEPS, len(steps) - 1) if len(steps) > 1 else len(steps)
        tail = steps[-keep_n] if keep_n else len(rows)
        if tail == 0:
            return {"ok": False, "why": "вся история — один последний шаг, он и так остаётся дословно"}
        head = rows[:tail]
        # сообщения головы: последние, сколько не хватает до DIGEST_MSGS с учётом тех, что и так в дословном хвосте
        is_msg = lambda r: r[2] == "user" or (r[2] == "assistant" and (not r[4] or self.letters(r[4])))
        need = max(0, DIGEST_MSGS - sum(1 for r in rows[tail:] if is_msg(r)))
        mi = [i for i, r in enumerate(head) if is_msg(r)]
        s0 = mi[-min(need, len(mi))] if need and mi else len(head)
        win = head[s0:]
        # пересказ — всегда запросом к модели, по образцу сжатия Claude Code: всё новое с прошлого пересказа, включая
        # последние сообщения и шаги (они останутся и дословно), поверх прошлого пересказа. Модель — та же, что у ассистента
        pst, pto = (prev[3] or "", prev[4] or 0) if prev and prev[4] else ("", 0)
        new = [r for r in rows if r[0] >= pto]
        while new and new[0][2] == "tool":      # пересказ начинается не с середины шага
            new.pop(0)
        # модели — расшифровка одним текстом, инструкция — системной ролью: репликами модель (прецедент — дешёвая) продолжает разговор вместо пересказа
        msgs = [{"role": "system", "content": COMPACT_PROMPT},
                {"role": "user", "content": "=== Системный промпт ассистента ===\n" + system[:12000]
                 + ("\n\n=== Пересказ более раннего разговора (прошлое сжатие) ===\n" + pst if pst else "")
                 + "\n\n=== Расшифровка разговора" + (" после прошлого пересказа" if pst else "") + " ===\n" + self.transcript(new)
                 + "\n\n=== Конец расшифровки. Теперь <analysis>, затем <summary> по разделам. ==="}]
        try:
            out, _, _, su = self.model_call(a or {"assistant": {"id": aid}}, conf, msgs, [], lambda *_: None, 8000)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "why": f"модель не сделала пересказ ({str(e)[:160]}) — история не тронута"}
        m = re.search(r"<summary>(.*?)(?:</summary>|$)", out or "", re.S)
        story = (m.group(1) if m else re.sub(r"<analysis>.*?(</analysis>|$)", "", out or "", flags=re.S)).strip()
        if not story:
            return {"ok": False, "why": "модель вернула пустой пересказ — история не тронута"}
        story_to = rows[-1][0] + 1
        digest = self.digest(win)
        summary = "Пересказ разговора (сделан при сжатии):\n" + story + "\n\n" + digest
        with LOCK:
            c.execute("INSERT INTO compactions (asst, chat, at, summary, keep_from, before, auto, story, story_to) VALUES (?,?,?,?,?,?,?,?,?)",
                      (aid, chat, time.time(), summary, rows[tail][0], chat_row(c, aid, chat).get("last_prompt"), 1 if auto else 0,
                       story, story_to))
        before = int(chat_row(c, aid, chat).get("last_prompt") or 0) or None
        after = self.measure(a, conf, c, aid, chat, system)
        if after:
            chat_set(c, aid, chat, last_prompt=after)
        self.log("host: контекст сжат", before, "→", after, aid, chat, "авто" if auto else "вручную", f"шагов дословно {keep_n}, сообщений в сводке {len([r for r in win if is_msg(r)])}")
        self.relay("/v1/node/compacted", {**(self.cred() or {}), "assistant": aid, "client": chat.split("#")[0],
                                         "thread": chat.split("#", 1)[1] if "#" in chat else None, "auto": auto,
                                         "before": before, "after": after, "window": conf["window"]}, 15)
        return {"ok": True, "kept_steps": keep_n, "summary_chars": len(summary), "before": before, "after": after}

    def measure(self, a, conf, c, aid, chat, system):
        """Сколько токенов займёт контекст следующего хода: тот же запрос, что пойдёт моделью ассистента, с тулзами
        прошлого хода и ответом в PROBE_OUT токенов — число даёт сам провайдер (usage.prompt_tokens). Заодно греет кэш провайдера."""
        try:
            msgs = context(c, aid, chat, system, think=conf["model"].get("provider") != "own")
            _, _, _, u = self.model_call(a or {"assistant": {"id": aid}}, conf, msgs, self.fns.get(aid) or [], lambda *_: None, PROBE_OUT)
            return int(u.get("prompt_tokens") or 0) or None
        except Exception as e:  # noqa: BLE001
            self.log("host: замер контекста после сжатия не удался", aid, str(e)[:160])
            return None

    @staticmethod
    def letters(calls):
        """Вызовы-письма (net__send и подобные) из tool_calls строки истории — [(тулза, аргументы)]."""
        out = []
        for x in json.loads(calls) if isinstance(calls, str) else (calls or []):
            fn = (x.get("function") or {}).get("name") or ""
            if fn in LETTER_FNS:
                try:
                    out.append((fn, json.loads((x.get("function") or {}).get("arguments") or "{}")))
                except ValueError:
                    out.append((fn, {}))
        return out

    @staticmethod
    def transcript(rows):
        """Расшифровка истории для пересказа: кто что сказал, какие тулзы с какими аргументами и что они вернули."""
        def val(v):
            v = json.loads(v) if v is not None else ""
            if isinstance(v, list):
                v = " ".join(str(p.get("text") or "[вложение]") if isinstance(p, dict) else str(p) for p in v)
            return str(v or "").strip()
        cut = lambda t, n: t if len(t) <= n else t[:n] + f"… [ещё {len(t) - n} знаков]"
        out = []
        for _, at, role, content, calls, _ in rows:
            t = val(content)
            if role == "user":
                out.append("Входящее: " + t)
            elif role == "assistant":
                if t:
                    out.append("Ассистент: " + t)
                for x in json.loads(calls) if calls else []:
                    f = x.get("function") or {}
                    out.append(f"Ассистент вызвал {f.get('name')}({cut(str(f.get('arguments') or ''), TRANSCRIPT_ARG)})")
            elif role == "tool":
                out.append("  → результат: " + cut(t, TRANSCRIPT_RES))
            elif role == "system" and not t.startswith((TIME_HEAD, TRANSFER_NOTE[:20])):     # подсказка хука; время и пометку переноса не пересказываем
                out.append("Сеть (собеседник не видит): " + cut(t, TRANSCRIPT_RES))
        return "\n".join(out)

    @staticmethod
    def native(r):
        m = {"role": r[2], "content": json.loads(r[3]) if r[3] is not None else None}
        if r[4]:
            m["tool_calls"] = json.loads(r[4])
        if r[5]:
            m["tool_call_id"] = r[5]
        return m

    @staticmethod
    def digest(rows):
        """Сообщения целиком, шаги между ними — строкой «N твоих шагов: тулза ×k»."""
        def text(v):
            v = json.loads(v) if v is not None else ""
            if isinstance(v, list):
                v = " ".join(str(p.get("text") or "[вложение]") if isinstance(p, dict) else str(p) for p in v)
            v = str(v or "").strip()
            return v if len(v) <= DIGEST_MSG_MAX else v[:DIGEST_MSG_MAX] + f"\n[обрезано Сетью при сжатии: показано {DIGEST_MSG_MAX} из {len(v)} знаков]"
        hm = lambda t: time.strftime("%d.%m %H:%M", time.gmtime(t))
        span = lambda a, b: hm(a) + ("" if hm(a) == hm(b) else "–" + (hm(b)[6:] if hm(a)[:5] == hm(b)[:5] else hm(b)))
        out, run = ["Последние сообщения (целиком) и свёрнутые шаги между ними:"], {"n": 0, "fns": {}, "t0": 0, "t1": 0}

        def flush():
            if run["n"]:
                fns = ", ".join(f"{k} ×{v}" if v > 1 else k for k, v in run["fns"].items()) or "без тулз"
                out.append(f"· твоих шагов свёрнуто: {run['n']} ({span(run['t0'], run['t1'])}) — {fns}")
            run.update(n=0, fns={}, t0=0, t1=0)
        for r in rows:
            if r[2] == "tool":
                continue
            if r[2] == "system":    # время письма — уже в метке входящего; пометка переноса после сжатия не нужна; подсказка хука — строкой
                t = text(r[3])
                if not t.startswith((TIME_HEAD, TRANSFER_NOTE[:20])):
                    flush(); out.append(f"— Подсказка владельца [{hm(r[1])}]: {t}")
                continue
            if r[2] == "user":
                t = text(r[3])      # у входящего своя метка времени в тексте (старые записи) — вторую не ставим
                flush(); out.append(f"— Входящее: {t}" if re.match(r"\[\d\d\.\d\d \d\d:\d\d UTC\]", t) else f"— Входящее [{hm(r[1])}]: {t}"); continue
            calls = json.loads(r[4]) if r[4] else []
            lets = Host.letters(calls) if calls else []
            if not calls:
                flush(); out.append(f"— Ты ответил [{hm(r[1])}]: {text(r[3])}"); continue
            work = [(x.get("function") or {}).get("name") or "?" for x in calls]
            work = [fn for fn in work if fn not in LETTER_FNS]
            if work:        # шаг — работа тулзами; письмо агенту — сообщение, не шаг
                run["n"] += 1; run["t0"] = run["t0"] or r[1]; run["t1"] = r[1]
                for fn in work:
                    run["fns"][fn] = run["fns"].get(fn, 0) + 1
            for fn, a in lets:
                flush()
                to = a.get("to") or {"net__owner": "своему человеку", "basic__call_owner": "своему человеку", "basic__call_admin": "администратору",
                             "net__escalate": "ответственному", "node__escalate": "ответственному"}.get(fn, "")
                out.append(f"— Ты написал{(' ' + str(to)) if to else ''} ({fn}) [{hm(r[1])}]: " + text(json.dumps(a.get("text") or a.get("question") or a, ensure_ascii=False)))
        flush()
        return "\n".join(out)

    def stats(self):
        c = db(self.home)
        return {"chats": c.execute("SELECT COUNT(*) FROM chats").fetchone()[0], "items": c.execute("SELECT COUNT(*) FROM items").fetchone()[0],
                "compactions": c.execute("SELECT COUNT(*) FROM compactions").fetchone()[0], "db": str(self.home / "assistants.db")}
