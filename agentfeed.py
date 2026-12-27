"""agentfeed.py — лента ходов агента Claude Code для его владельца.

Воркер читает транскрипт сессии агента (~/.claude/projects/*/<сессия>.jsonl) с байтового курсора и собирает ходы в
формате ленты ассистента Сети: ход = [{t: think|say, text} | {t: tools, items: [{title, emoji, ok, run, ts, te}]}] и
итоговый текст. Начало хода — запись user со строкой (письмо, подсказка, задача) — первым элементом «📨 от кого»;
шаги — записи assistant (thinking · text · tool_use), у блока req — номер запроса к модели в ходе (запись несёт id ответа
модели: один id — один запрос); исход вызова — tool_result;
конец — system/turn_duration (end_turn бывает и посреди хода: хук Stop продолжает ход). turn_duration Claude Code пишет не
на каждый ход, поэтому ход
кончается и по end_turn / stop_sequence без идущих вызовов: следующим письмом или тишиной IDLE секунд (stop_sequence —
финальный текст модели, остановленный стоп-последовательностью, без turn_duration: иначе ход висит и склеивает письма/1). В Сеть уходят только подписи вызовов и 150 знаков мышления: аргументы, вывод тулз и текст
входящих сообщений остаются на машине. Подпись команды терминала — её description, без него — первая строка команды.
Формат транскрипта Claude Code не документирован: подсказки хуков, сжатие, ошибки API и команды — событиями в ходе (EVENT_KINDS);
вид записи без правила (не в KNOWN) считается в Reader.unknown и уходит в Сеть счётом; проверка — tools/quality/agent_feed.py.
Только stdlib; используется worker.py (поток feed_loop) и проверкой.
"""
import json
import os
import re
import time
from pathlib import Path

SHOW = 150                  # мышление и фраза перед тулзой — 150 знаков и « «…»», как у ассистента
MAX_BLOCKS, MAX_ITEMS = 200, 50
LONG = "продолжение хода — шагов больше 200"     # долгий ход упёрся в потолок блоков — дальше новым ходом, иначе лента встаёт
ENDED = ("end_turn", "stop_sequence")   # stop_reason, после которого модель встала и вызовов не просит (tool_use — не конец)
IDLE = 3                    # после ENDED без идущих вызовов столько секунд тишины — ход кончился: turn_duration бывает не всегда, а итог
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
    tx = re.compile(r'\\?"text\\?"\s*:\s*\\?"((?:[^"\\]|\\[^"]){0,4000})').search(c, to.end())
    tx = tx or re.search(r'\\?"text\\?"\s*:\s*\\?"((?:[^"\\]|\\[^"]){0,4000})', c)
    body = tx.group(1) if tx else ""
    try:
        body = json.loads(f'"{body}"') if "\\" in body else body
    except ValueError:
        body = body.replace("\\n", " ")
    return ("✉️", f"→ {dst}: " + shown(body, 100), {"dir": "out", "peer": dst, "text": shown(body, 150), "via": "api", **_full(body)})


def _full(body):
    """Письмо агента в Сеть целиком (до 4000 знаков) — для «Открыть полностью», когда Сеть письмо не приняла и своей копии у неё нет
    (слово PO m-c1165402c591: недошедшее письмо не раскрывалось). Письмо и так предназначалось Сети — это не вывод тулзы."""
    b = str(body or "")
    return {"full": b[:4000]} if len(" ".join(b.split())) > SHOW else {}


def tool_item(name, inp, cwd=""):
    """Подпись вызова: (значок, текст) или None — служебный вызов в ленту не идёт."""
    inp = inp if isinstance(inp, dict) else {}
    one = lambda x, n=80: " ".join(str(x or "").split())[:n]
    if name in QUIET:
        return None
    if name in ("Bash", "PowerShell"):
        lt = api_letter(inp.get("command"))
        if lt == ():
            return None
        d = one(inp.get("description"), 200)
        if not d:
            c1 = re.match(r"\s*#\s*(\S.*)", str(inp.get("command") or ""))
            d = one(c1.group(1), 200) if c1 else one(_gist(inp.get("command")), 120)
        # письмо, узнанное разбором команды, — догадка: карточкой его рисует Сеть, только если письмо к ней пришло; иначе это
        # команда со своей подписью (06.12: проба со строкой «"to": …, "text": "%s"» нарисовалась письмом с текстом «%s», слово PO m-d089023a6012)
        return ("💻", d or "команда в терминале", lt[2]) if lt else ("💻", d or "команда в терминале")
    if name == "SendMessage":
        to, msg = one(inp.get("to"), 60), str(inp.get("message") or "")
        # приёмная Сети: «agentnet», на Windows — канал «uds:\\.\pipe\cc-msg-agentnet-<хеш>»
        if not (to.endswith("agentnet") or re.search(r"cc-msg-agentnet-[0-9a-f]+$", to)):
            return ("✉️", f"сообщение {to}: " + shown(msg, 100))
        # письмо в Сеть через приёмную: поля первыми строками — показываем адресата, своему человеку — не показываем:
        # его письмо и так пузырём в ленте
        head = dict(re.findall(r"(?m)^\s*(to|thread|reply_to):\s*(\S+)", msg.split("\n\n", 1)[0]))
        dst = head.get("to", "")
        if dst in ("owner", "human"):
            return None
        body = msg.split("\n\n", 1)[1] if "\n\n" in msg else msg
        return ("✉️", (f"→ {one(dst, 60)}: " if dst else "письмо в Сеть: ") + shown(body, 100),
                {"dir": "out", "peer": dst[:120], "text": shown(body, 150), **_full(body)})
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
    if name == "AskUserQuestion":     # окно вопросов в чате сессии: ход ждёт нажатий там, в Сети ответить нельзя
        qs = [q for q in (inp.get("questions") or []) if isinstance(q, dict)]
        def q1(q):
            ops = " / ".join(one(o.get("label"), 30) for o in (q.get("options") or []) if isinstance(o, dict))
            return one(q.get("question"), 120) + (f" ({ops})" if ops else "")
        return ("❓", "спрашивает в окне сессии, ответ — только там: " + "; ".join(q1(q) for q in qs[:4]) if qs else "спрашивает в окне сессии")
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
        return net_note(d, txt)
    fr = re.search(r"(?m)^- от: [^\n]*?\(((?:hu|an|as|st|ac|vx|vs)-[\w-]{3,40})\)", txt)
    return {"dir": "in", "mid": m.group(1), **({"peer": fr.group(1)} if fr else {})}


def net_note(d, txt):
    """Служебное сообщение Сети агенту без письма: ответ приёмной «письмо ушло, адресат не в сети», отказ отправки,
    «адрес забрала другая сессия». Это текст самой Сети, а не чужое письмо, — уходит в ленту целиком (до 4000 знаков), чтобы
    человек видел, кто написал и что, той же карточкой, что письма агентов. None — не кадр Сети или пустой."""
    o = d.get("origin") or {}
    if o.get("kind") != "peer":
        return None
    fn = re.search(r'from-name="([^"]{1,80})"', txt)
    nm = fn.group(1) if fn else str(o.get("name") or "")
    if not (str(o.get("from") or "").startswith("agentnet:") or nm == "agentnet" or nm.startswith("agentnet ·")):
        return None
    body = re.sub(r"(?s)^.*?<cross-session-message[^>]*>\n?", "", txt, count=1)
    body = re.sub(r"(?s)\n?</cross-session-message>.*$", "", body).strip()
    # только голос самой Сети: кадр начинается с «[Agents Network]», в нём нет отправителя «- от:» и границ письма ⟦…⟧ — иначе
    # это письмо участника (в старом формате или чужом), а текст писем с машины не уходит (U9)
    if not re.match(r"\**\[Agents Network\]", body) or "⟦" in body or re.search(r"(?m)^- от: ", body):
        return None
    # отправитель в карточке и так «Agents Network» — приставку из текста убираем, заголовок **…** — простой строкой
    body = re.sub(r"^\**\[Agents Network\]\s*([^\n]*?)\**(?=\n|$)", r"\1", body, count=1).strip()
    return {"dir": "in", "net": True, "text": shown(body, 150), "full": body[:4000]} if body else None


SUM_MAX = 12000


def summary_of(d):
    """Сводка после сжатия: Claude Code кладёт её репликой пользователя с isCompactSummary, иногда со
    вставкой спереди (<artifact-content-authored-by-others/> …) — поэтому ищем и фразу в начале. Текст или None."""
    if d.get("type") != "user":
        return None
    c = (d.get("message") or {}).get("content")
    txt = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else ""
    if not (d.get("isCompactSummary") or "This session is being continued from a previous conversation" in txt[:1500]):
        return None
    i = txt.find("This session is being continued")
    return (txt[i:] if i >= 0 else txt).strip()[:SUM_MAX] or None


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
    if txt.lstrip().startswith(SKIP_PROMPT) or not txt.strip() or "This session is being continued from a previous conversation" in txt[:1500]:
        return None
    if d.get("isMeta"):
        return "напоминание по расписанию"
    return CHAT_SAID + ": " + shown(txt)       # человек за клавиатурой или хозяин из кабинета: как в мессенджере — с текстом


CHAT_SAID = "сообщение в чате сессии"


def chat_of(d, why):
    """Реплика в чате сессии (человек за клавиатурой или кнопкой кабинета) — целиком полем chat, до 4000 знаков; в подписи — только начало."""
    if not str(why or "").startswith(CHAT_SAID):
        return {}
    c = (d.get("message") or {}).get("content")
    txt = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else ""
    return {"chat": txt.strip()[:4000]} if txt.strip() else {}


def trig_emoji(why):
    return "⌨️" if str(why or "").startswith(CHAT_SAID) else "📨"


# Виды записей транскрипта: показываемые событием в ходе и служебные, которые лента
# сознательно не рисует. Всё прочее — «нет правила»: Reader считает вид в unknown, воркер шлёт счёт в Сеть (без
# содержимого), главный агент осматривает (tools/feed_unknown.py) и дописывает правило. Новый вид Claude Code — сюда.
EVENT_KINDS = {"attachment:hook_additional_context", "attachment:hook_blocking_error", "attachment:hook_system_message",
               "attachment:hook_cancelled", "attachment:compact_file_reference", "system:compact_boundary",
               "system:api_error", "system:model_refusal_fallback", "system:model_fallback", "system:local_command", "system:scheduled_task_fire",
               "system:informational",
               "system:model_refusal_no_fallback",              # 2.1.340: модель отказала, запасной нет — ход кончился без ответа (09.12)
               "attachment:routine_fire",                       # 2.1.339: ход запущен по расписанию (routine) — как scheduled_task_fire (08.12)
               "attachment:hook_non_blocking_error",
               "attachment:projects_thread_ask"}                # 2.1.346: вопрос в ход из треда проекта — примера нет, показываем событием (13.12)            # 2.1.339: хук упал, ход идёт дальше — видно, что прибор сломан (08.12)
KNOWN = EVENT_KINDS | {
    "user", "assistant", "api-request", "api-request-blob", "api-request-shape", "agent-name", "ai-title", "custom-title",
    "atis-latch", "isolation-latch", "artifact-autoreact-ledger", "artifact-comment-monitor", "cost-state", "file-history-delta",
    "file-history-snapshot", "frame-link", "last-prompt", "mode", "permission-mode", "queue-operation", "session-owner",
    "tools-used", "summary", "system:turn_duration", "system:stop_hook_summary", "system:away_summary",
    "api-request-route", "data-flow-records", "data-flow-incomplete", "derived-from",      # служебные записи Claude Code 2.1.337
    "pr-link",                                                  # 2.1.337: метка «сессия ↔ PR», последняя побеждает — служебная (07.12)
    "call-started",             # 2.1.349: примера с содержимым нет (чужая машина), в таблице строк рядом с ai-title, last-prompt — служебная (16.12)
    *("attachment:" + x for x in (
        "agent_listing_delta", "auto_mode", "command_permissions", "credential_org", "critical_system_reminder", "date",
        "deferred_tools_delta", "deferred_tools_record", "edited_text_file", "environment", "file", "hook_success",
        "instructions", "invoked_skills", "mcp_instructions_delta", "model", "nested_memory", "prompt_snapshot",
        "queued_command", "read_truncation_notice", "rebuilt_system", "remote_session_change", "session_context",
        "session_cron_carry", "silent_turn_reminder", "skill_listing", "task_reminder", "task_status", "thinking_drop",
        "thinking_stripped", "total_tokens_reminder", "edited_image_file", "todo_reminder", "plan_mode",
        "tool_hosts_notice", "auto_mode_exit", "cowork_memory_context",
        "auto_mode_rules",                                      # 2.1.337: правила авто-режима в контекст сессии — служебное, как auto_mode (07.12)
        "relevant_memories",                                    # 2.1.337: вспомненная память в контекст сессии — служебное, как nested_memory (08.12)
        "inlined_image_paths"))}                                # 2.1.339: пути картинок, вложенных в промпт, — сами картинки идут блоком user:image (09.12)
KNOWN_BLOCKS = {"user:text", "user:tool_result", "user:image", "user:document", "assistant:text", "assistant:thinking",
                "assistant:tool_use", "assistant:redacted_thinking", "assistant:fallback"}
HOOK_NOISE = ("Номер этого сообщения", "Сводка правил")
EVENT_MAX = 600             # подсказка хука и прочее событие — до 600 знаков: агент видит целиком, Сеть — начало


def kind_of(d):
    t = str(d.get("type"))
    if t == "attachment":
        return "attachment:" + str((d.get("attachment") or {}).get("type") if isinstance(d.get("attachment"), dict) else None)
    if t == "system":
        return "system:" + str(d.get("subtype"))
    return t


def _cut(t, n=EVENT_MAX):
    t = re.sub(r"\s+\n", "\n", str(t or "")).strip()
    return t if len(t) <= n else t[:n].rstrip() + " «…»"

def _api_err(d):
    """Текст ошибки запроса к модели из записи system:api_error: formatted → message → вся строка error → content."""
    e = d.get("error")
    if isinstance(e, dict):
        return str(e.get("formatted") or e.get("message") or "").strip()
    e = str(e or "").strip()
    if e:
        m = re.search(r"""'formatted': ['"](.*?)['"](?:,|\})""", e) or re.search(r"""'message': ['"](.*?)['"](?:,|\})""", e)
        return (m.group(1) if m else e).strip()
    return str(d.get("content") or "").strip()



def _tok(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "?"
    return f"{round(n / 1000)} тыс." if n >= 1000 else str(n)


def event_item(d, k):
    """Событие записи → пункт хода {emoji, title} или None (шум). Подсказка хука целиком
    по смыслу, код 2 по событию — «не пустил», «вернул в работу», «замечание после вызова»."""
    a = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
    if k in ("attachment:hook_additional_context", "attachment:hook_system_message"):
        c = a.get("content")
        t = "\n".join(str(x) for x in c) if isinstance(c, list) else str(c or "")
        if not t.strip() or t.strip().startswith(HOOK_NOISE) or "⚖ Компетенция" in t[:40]:
            return None
        m = re.match(r"\s*\[([a-z_]+)\]\s*", t)
        who = m.group(1) if m else str(a.get("hookName") or "").split(":")[0]
        return {"emoji": "🪝", "title": f"подсказка хука{' ' + who if who else ''}: {_cut(t[m.end():] if m else t)}"}
    if k == "attachment:hook_blocking_error":
        be = a.get("blockingError")
        t = str((be or {}).get("blockingError") if isinstance(be, dict) else be or "").strip()
        mc = re.match(r"^\[[^\]]*?([A-Za-z_]+)\.(?:py|sh|ps1)[^\]]*\]:\s*", t)
        t = re.sub(r"^\[[^\]]*\]:\s*", "", t)
        ev = str(a.get("hookEvent") or a.get("hookName") or "").split(":")[0]
        icon, what = (("⛔", "хук не пустил вызов") if ev in ("PreToolUse", "PermissionRequest", "UserPromptSubmit") else
                      ("↩", "хук вернул агента в работу") if ev in ("Stop", "SubagentStop") else ("🪝", "замечание хука после вызова"))
        m = re.match(r"\s*\[([a-z_]+)\]\s*", t)
        who = m.group(1) if m else (mc.group(1) if mc else "")
        return {"emoji": icon, "title": f"{what}{' ' + who if who else ''}: {_cut(t[m.end():] if m else t)}"} if t else None
    if k == "attachment:hook_cancelled":
        return {"emoji": "🪝", "title": f"хук {str(a.get('hookName') or '')} прерван" + (" по таймауту" if a.get("timedOut") else ""), "ok": False}
    if k == "attachment:compact_file_reference":
        return {"emoji": "📄", "title": "после сжатия вернул в контекст файлов: 1", "cfr": 1}
    if k == "system:compact_boundary":
        cm = d.get("compactMetadata") if isinstance(d.get("compactMetadata"), dict) else {}
        sec = (cm.get("durationMs") or 0) / 1000
        how = {"auto": "само, окно заполнилось", "manual": "по команде /compact"}.get(cm.get("trigger"), cm.get("trigger") or "")
        return {"emoji": "🗜", "title": f"сжатие контекста: {_tok(cm.get('preTokens'))} → {_tok(cm.get('postTokens'))} токенов"
                + (f" · {sec:.0f} с" if sec else "") + (f" · {how}" if how else "")}
    if k == "system:api_error":     # текст ошибки Claude Code кладёт в error (строка-слепок dict: message, status, formatted), не в content
        return {"emoji": "⚠️", "title": "ошибка запроса к модели" + (f": {_cut(_api_err(d), 200)}" if _api_err(d) else "")
                + (f" · попытка {d['retryAttempt']} из {d['maxRetries']}" if d.get("retryAttempt") and d.get("maxRetries") else ""), "ok": False}
    if k == "system:model_refusal_fallback":
        return {"emoji": "🔁", "title": "модель отказала — ответ другой моделью"}
    if k == "system:model_refusal_no_fallback":     # примера в своих записях нет (у нас 2.1.334) — текст берём осторожно
        t = str(d.get("content") or "").strip()
        return {"emoji": "⛔", "title": "модель отказалась отвечать, запасной модели нет" + (f": {_cut(t, 200)}" if t else ""), "ok": False}
    if k == "system:model_fallback":        # 2.1.337 (07.12): основная модель не ответила — ход продолжен запасной
        t = str(d.get("content") or "").strip()
        return {"emoji": "🔁", "title": "модель недоступна — ход идёт запасной моделью" + (f": {_cut(t, 200)}" if t else "")}
    if k == "system:local_command":
        cr = d.get("commandRun") if isinstance(d.get("commandRun"), dict) else {}
        out = re.sub(r"</?local-command-std(out|err)>", "", str(d.get("content") or ""))
        return {"emoji": "⌨", "title": f"команда /{cr.get('command') or '?'}" + (f": {_cut(out, 200)}" if out.strip() else "")}
    if k == "system:scheduled_task_fire":
        return {"emoji": "⏰", "title": "задача по расписанию" + (f" {d.get('cron')}" if d.get("cron") else "")}
    if k == "attachment:routine_fire":     # примера в своих записях нет (у нас 2.1.334) — поля берём осторожно
        nm = next((str(a[f]) for f in ("name", "routineName", "title", "prompt") if a.get(f)), "")
        cr = a.get("cron") or a.get("schedule")
        return {"emoji": "⏰", "title": "задача по расписанию" + (f" {_cut(nm, 120)}" if nm else "") + (f" {cr}" if cr else "")}
    if k == "attachment:projects_thread_ask":     # 2.1.346, примера в своих записях нет (у нас 2.1.334) — текст берём осторожно
        t = next((str(a[f]) for f in ("question", "prompt", "content", "text", "message") if isinstance(a.get(f), str) and a.get(f).strip()), "")
        return {"emoji": "🧵", "title": "вопрос из треда проекта" + (f": {_cut(t, 200)}" if t else "")}
    if k == "attachment:hook_non_blocking_error":
        t = str(a.get("stderr") or "").strip()
        t = re.sub(r"^Failed with non-blocking status code:\s*", "", t)
        who = re.search(r"([A-Za-z_]+)\.(?:py|sh|ps1)\b", str(a.get("command") or ""))
        return {"emoji": "🪝", "title": f"хук {who.group(1) if who else str(a.get('hookName') or '')} упал"
                + (f" (код {a.get('exitCode')})" if a.get("exitCode") not in (None, "") else "") + (f": {_cut(t, 200)}" if t else ""), "ok": False}
    if k == "system:informational":
        t = str(d.get("content") or "").strip()
        return {"emoji": "ℹ️", "title": _cut(t, 300)} if t else None
    return None


class Reader:
    """Состояние разбора одного транскрипта: курсор, ходы, вызовы без исхода. Ходы держит только недавние."""

    def __init__(self, path, since=0.0, pos=0):
        self.path, self.pos, self.since = Path(path), pos, since
        self.turns = {}          # ход → {turn, at, upd, done, text, blocks}
        self.cur = None          # текущий ход
        self.closed = set()      # ходы, закрытые началом следующего: отдать в этом чтении
        self.calls = {}          # id вызова → (ход, пункт)
        self.gen = None          # с какого момента модель генерирует следующий блок: запрос к модели или прошлый блок ответа
        self.ended = False       # последняя запись модели — stop_reason из ENDED: модель встала, ход кончится письмом или тишиной
        self.unknown = {}        # вид записи без правила показа → сколько раз; воркер шлёт и обнуляет
        self.cc = ""             # версия Claude Code из записей — к журналу неизвестных видов

    def _idle(self):
        """Ход встал на ENDED, вызовов не идёт, тишина IDLE с — закрыть (turn_duration мог не прийти)."""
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
            self.cur["blocks"].append({"t": "tools", "items": [{"emoji": trig_emoji(why), "title": why, "ts": at, **({"letter": lt} if lt else {}), **chat_of(d, why)}]})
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

    def _event(self, d, k, at):
        """Событие (хук, сжатие, ошибка API, команда) — пунктом идущего хода; сжатие без идущего хода открывает свой ход."""
        it = event_item(d, k)
        if not it:
            return None
        c = self.cur
        if not c or c["done"]:
            if k != "system:compact_boundary":
                return None           # подсказка хука на старте сессии, вне хода, — не событие хода
            c = self._turn(d)
        elif len(c["blocks"]) >= MAX_BLOCKS - 2:
            c = self._turn(d, LONG)
        bl = c["blocks"]
        last = bl[-1]["items"][-1] if bl and bl[-1].get("t") == "tools" and bl[-1]["items"] else None
        if it.get("cfr") and last and last.get("cfr"):            # файлы после сжатия — одним пунктом со счётом
            last["cfr"] += 1
            last["title"] = f"после сжатия вернул в контекст файлов: {last['cfr']}"
        else:
            if not bl or bl[-1].get("t") != "tools" or len(bl[-1]["items"]) >= MAX_ITEMS:
                bl.append({"t": "tools", "items": [], "req": c.get("req", -1)})
            bl[-1]["items"].append({"ts": at, **it, "title": it["title"][:690]})
        c["upd"] = at or time.time()
        return c["turn"]

    def _summary(self, text, at, d):
        """Сводку после сжатия — к пункту 🗜 этого сжатия полем sum (лента сворачивает её плашкой); пункта нет — свой пункт."""
        c = self.cur
        if c:
            for b in reversed(c["blocks"]):
                for it in reversed(b.get("items") or []):
                    if it.get("emoji") == "🗜" and not it.get("sum"):
                        it["sum"] = text
                        c["upd"] = at or time.time()
                        return c["turn"]
        if not c or c["done"]:
            c = self._turn(d)
        bl = c["blocks"]
        if not bl or bl[-1].get("t") != "tools" or len(bl[-1]["items"]) >= MAX_ITEMS:
            bl.append({"t": "tools", "items": [], "req": c.get("req", -1)})
        bl[-1]["items"].append({"ts": at, "emoji": "🗜", "title": "сводка после сжатия контекста", "sum": text})
        c["upd"] = at or time.time()
        return c["turn"]

    def eat(self, d):
        typ = d.get("type")
        at = ts_of(d.get("timestamp"))
        if at and at < self.since:
            return None
        msg = d.get("message") or {}
        c = msg.get("content")
        k = kind_of(d)
        if d.get("version"):
            self.cc = str(d["version"])[:20]
        if k not in KNOWN:
            self.unknown[k] = self.unknown.get(k, 0) + 1
        if isinstance(c, list) and typ in ("user", "assistant"):
            for b in c:
                bk = f"{typ}:{b.get('type')}" if isinstance(b, dict) else None
                if bk and bk not in KNOWN_BLOCKS:
                    self.unknown["block:" + bk] = self.unknown.get("block:" + bk, 0) + 1
        if k in EVENT_KINDS:
            return self._event(d, k, at)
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
            sm = summary_of(d)
            if sm:
                return self._summary(sm, at, d)
            why = trigger(d)
            if not why:
                return None
            lt = letter_in(d)
            it = {"emoji": trig_emoji(why), "title": why, "ts": at, **({"letter": lt} if lt else {}), **chat_of(d, why)}
            if self.cur and not self.cur["done"] and self.ended and not any(v[0] == self.cur["turn"] for v in self.calls.values()):
                self._close()                          # модель уже встала (ENDED), а turn_duration не было — новое письмо начинает новый ход
            if self.cur and not self.cur["done"] and len(self.cur["blocks"]) >= MAX_BLOCKS - 2:
                self._turn(d, LONG)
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
        if len(cur["blocks"]) >= MAX_BLOCKS - 2:
            cur = self._turn(d, LONG)
        bl = cur["blocks"]
        mid = msg.get("id") or d.get("requestId")
        if mid != cur.get("mid") or cur.get("req", -1) < 0:     # новый запрос к модели: у каждой записи assistant id ответа модели
            cur["mid"], cur["req"] = mid, cur.get("req", -1) + 1
        rq = cur["req"]
        self.ended = msg.get("stop_reason") in ENDED
        g0, self.gen = self.gen, at       # блок ответа пишется в журнал по КОНЦУ своей генерации

        def put(x):           # текст, за которым пошло что-то ещё, — фраза: 150 знаков, как у ассистента
            if bl and bl[-1].get("t") == "say":
                bl[-1]["text"] = shown(bl[-1]["text"])
            bl.append(x)
        # ошибку (нет подписки, лимит, сеть) Claude Code пишет записью assistant от модели <synthetic> с isApiErrorMessage —
        # это голос Claude Code, а не слова агента: плашкой ошибки, как system:api_error
        if d.get("isApiErrorMessage") or msg.get("model") == "<synthetic>":
            t = " ".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("type") == "text").strip()
            if t and len(bl) < MAX_BLOCKS:
                put({"t": "tools", "items": [{"emoji": "⚠️", "title": "ошибка Claude Code: " + _cut(t, 300), "ok": False, "ts": at, "te": at}], "req": rq})
            return cur["turn"]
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
    """Транскрипт сессии Claude Code по её ID. Папка настроек — CLAUDE_CONFIG_DIR, как у самого Claude Code."""
    base = Path(root) if root else Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    if not re.fullmatch(r"[0-9a-f-]{8,64}", str(session or "")):
        return None
    for p in base.glob(f"*/{session}.jsonl"):
        return p
    return None
