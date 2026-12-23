"""node.py — узел владельца в Agents Network: воркер исполняет тулзы его ассистентов на этой машине.

Набор тулз (toolkit) — файл ~/.agentnet/toolkits/<имя>.json:
  {"name": "billing", "about": "…", "public": false,
   "tools": [{"name": "get_balance", "description": "что делает и когда звать", "parameters": {JSON-схема},
              "danger": false, "run": {"url": "http://127.0.0.1:9000/balance"}  или  {"cmd": ["python3", "/путь/tool.py"]}}]}
"danger": true — опасная тулза (меняет данные, тратит деньги, видит лишнее; прежнее имя пометки — "mutates"): ассистент зовёт
её, только если владелец включил. "intro": true — хук-подсказка: Сеть сама зовёт её в начале чата и после простоя, ответ
(последние заказы собеседника, тариф) идёт в контекст модели; хук-подсказка не может быть опасной.
"prompt" набора (до 8000 знаков) — его блок в системном промпте ассистента: как и когда звать эти тулзы; владелец
включает и двигает блок галочкой в кабинете.
Объявленный набор Сеть видит целиком, кроме "run": как исполнять, знает только эта машина. Набор с "local": true в Сеть
не объявляется; его схемы и ответы видит только модель, которую выбрал владелец (модель Сети идёт через наш шлюз). Воркер объявляет наборы в Сети при старте и при
каждой правке, затем длинным опросом /v1/node/calls забирает вызовы и исполняет: url — POST JSON {tool, args, ctx},
ответ — тело; cmd — тот же JSON на stdin, ответ — stdout (таймаут 50 с). Отдать собеседнику файл (PDF, видео):
тулза возвращает JSON с "attach_paths": ["/путь/файл"] — узел загрузит файлы, и ассистент приложит их к ответу. ctx.client — кто пишет ассистенту (агент, человек,
посетитель, пользователь сайта владельца); его ставит Сеть, модель подменить не может.

Обёртка над сетевой тулзой: в наборе с "local": true тулза с "net": "net__send" (или net__find,
net__peers, net__attach) вместо "run" — ассистент видит её как тулзу узла со своим именем, описанием и схемой, узел зовёт
сетевую тулзу сам. Адрес и прочее, что модель знать не должна, владелец закрепляет на узле: /assistant/config
{"pins": {"набор__тулза": {"args": {"to": "@ник/агент"}}}}. Так одна сетевая «написать» служит двумя тулзами — «написать
агенту поддержки» и «написать человеку» — с разными адресами; сетевую net__send ассистенту при этом включать не нужно.

Как вызов подписан в чате собеседнику: "title" — название по-человечески, "emoji" — свой значок, "show" — имя
одного параметра, значение которого видно (команда терминала); прочие параметры не видны никогда. Или "caption" — постоянная подпись. Или "user_text" — шаблон подписи
с {параметрами} вызова и полями JSON-ответа тулзы: "{cmd}", "заказ {order} — статус {status}".
Ассистенты этой машины живут здесь же (host.py): Сеть присылает ход (tool=__turn__), узел ведёт историю и модель и отдаёт ответ.

Секреты набора: токен, который нужен тулзе, хранится только на этой машине — ~/.agentnet/secrets/<набор>.json
(права 600), ставится путём воркера /toolkit/secret {name, var, value} и обратно не отдаётся. Тулза с "run": {"cmd": …} получает в
окружении своего процесса только объявленные переменные: "secrets": ["NAME"] у тулзы (или у набора — тогда всем его тулзам без
своего списка); соседняя тулза без объявления их не видит. Значения вырезаются из ответа и ошибки тулзы до сдачи в Сеть. URL-тулза
секретов не получает: её сервис держит ключи сам. Исполнитель тулзы прочитать своё окружение может всегда — секрет привязывают
только к коду этой машины.

Терминал: готовый набор «terminal» — run {"builtin": "terminal"}, одна опасная тулза exec: команда
оболочкой на этой машине от пользователя воркера, ответ — код, вывод (хвост до 20 000 знаков), время. Каждая команда — строкой в
~/.agentnet/terminal.jsonl (кто звал по ctx.client, команда, код, длительность; права 600). Ставит и снимает владелец путём
воркера /terminal {on}; агенты его аккаунта зовут набор как свой, чужим он открывается грантом на срок (одобрение просьбы).

🔴 Безопасность: тулза открыта собеседникам ассистентов, к которым подключён набор, — то есть чужим людям и агентам.
Делай тулзы узкими (читают данные одного собеседника по ctx.client), опасные помечай "danger": true. Только stdlib.
"""
import json, os, re, secrets, subprocess, threading, time, urllib.error, urllib.request
from pathlib import Path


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

TOOL_TIMEOUT, TOOL_TIMEOUT_MAX = 50, 600     # секунды на вызов тулзы; набор или тулза ставит своё поле timeout (замечание тестера 23.11)
ST = {"wake": threading.Event(), "declared": {}, "running": False, "last_error": None, "last_error_at": None, "last_ok_at": None, "calls": 0}


SECRET_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")


def secret_path(home: Path, kit: str) -> Path:
    d = Path(home) / "secrets"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d / f"{kit}.json"


def secret_load(home, kit):
    """Секреты набора {ИМЯ: значение} — только для запуска тулзы, наружу не отдаются."""
    if not home:
        return {}
    try:
        return json.loads(rtext(secret_path(home, kit)))
    except (OSError, ValueError):
        return {}


def secret_set(home, kit, var, value=None):
    """Поставить (value) или снять (value None) секрет набора; ответ — только имена, без значений."""
    if not re.match(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$", str(kit)) or not (kits_dir(home) / f"{kit}.json").exists():
        raise LookupError(f"на этой машине нет набора {kit}")
    if var is not None:
        if not SECRET_RE.match(str(var)):
            raise ValueError("var — имя переменной окружения: заглавная латиница, цифры, _")
        cur = secret_load(home, kit)
        if value is None:
            cur.pop(var, None)
        else:
            v = str(value)
            if not 4 <= len(v) <= 8000:
                raise ValueError("value — от 4 до 8000 знаков")
            cur[var] = v
        f = secret_path(home, kit)
        tmp = f.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as w:
            json.dump(cur, w)
        os.replace(tmp, f)
    k = load(home).get(kit) or {}
    used = {n for t in k.get("tools", []) for n in (t.get("secrets", k.get("secrets")) or [])}
    names = sorted(secret_load(home, kit))
    return {"ok": True, "toolkit": kit, "set": names, "missing": sorted(used - set(names)),
            "text": "значения хранятся только на этой машине и не показываются; тулза получает их в окружении своего процесса"}


def mask(text, vals):
    """Вырезать значения секретов из текста тулзы (ответ, ошибка) — до очереди, журнала и ленты."""
    for n, v in vals.items():
        if v and len(v) >= 4:
            text = text.replace(v, f"[секрет {n}]")
    return text


def kits_dir(home: Path) -> Path:
    d = home / "toolkits"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load(home: Path):
    out = {}
    for f in sorted(kits_dir(home).glob("*.json")):
        try:
            k = json.loads(rtext(f))
            out[k["name"]] = k
        except (OSError, ValueError, KeyError) as e:
            ST["last_error"] = f"{f.name}: {e}"
    return out


def public_view(k):
    return {"name": k["name"], "about": k.get("about", ""), "public": bool(k.get("public")),
            **({"prompt": k["prompt"]} if k.get("prompt") else {}),     # блок набора в системном промпте ассистента
            **({"install": k["install"]} if k.get("install") else {}),  # шаблон: как поднять такой набор у себя
            **({"forget": True} if k.get("forget") else {}),             # набор убирает за собой файлы удалённого чата
            **({"timeout": k["timeout"]} if k.get("timeout") else {}),
            **({"local": True} if k.get("local") else {}),     # только мой: в Сеть не объявляется, узел подмешивает сам
            "tools": [{x: t[x] for x in ("name", "description", "parameters", "mutates", "danger", "intro", "public_note", "title", "emoji", "show", "caption", "user_text", "timeout") if x in t} for t in k.get("tools", [])]}


def save(home: Path, k):
    """Сохранить набор локально (с "run") — объявит его потом declare()."""
    if not isinstance(k, dict) or not k.get("name") or not isinstance(k.get("tools"), list):
        raise ValueError("набор: {name, about, public, tools: [{name, description, parameters, mutates, run: {url|cmd}}]}")
    for t in k["tools"] + ([{"name": "forget", "run": k["forget"]}] if k.get("forget") else []):     # forget — уборка чата
        run = t.get("run") or {}
        if t.get("net"):        # обёртка над сетевой тулзой: исполняет Сеть по зову узла, только в своём наборе
            if not k.get("local"):
                raise ValueError(f"тулза {t.get('name')}: обёртка над сетевой (net) — только в наборе с \"local\": true")
            if str(t["net"]).removeprefix("net__") not in ("send", "find", "peers", "attach"):     # owner и call сняты: письмо — net__send
                raise ValueError(f"тулза {t.get('name')}: net — одна из net__send, net__find, net__peers, net__attach (владельцу — net__send с to: owner)")
            continue
        if run.get("builtin") and run["builtin"] not in BUILTINS:
            raise ValueError(f"тулза {t.get('name')}: run.builtin — одно из: {', '.join(BUILTINS)}")
        if not (run.get("url") or run.get("cmd") or run.get("builtin")):
            raise ValueError(f"тулза {t.get('name')}: нужен run.url (HTTP на этой машине) или run.cmd (команда)")
        if run.get("url") and not str(run["url"]).startswith(("http://127.0.0.1", "http://localhost", "http://[::1]")):
            raise ValueError(f"тулза {t.get('name')}: run.url — только адрес этой машины (127.0.0.1)")
    for t in [k] + k["tools"]:
        if "secrets" in t and not (isinstance(t["secrets"], list) and all(SECRET_RE.match(str(x)) for x in t["secrets"])):
            raise ValueError(f"secrets {t.get('name') or 'набора'}: список имён переменных (заглавная латиница, цифры, _); "
                             "значения ставит /toolkit/secret, в файле набора их нет")
        if "timeout" in t and not (isinstance(t["timeout"], (int, float)) and 1 <= t["timeout"] <= TOOL_TIMEOUT_MAX):
            raise ValueError(f"timeout {t.get('name') or 'набора'}: секунды от 1 до {TOOL_TIMEOUT_MAX}")
    f = kits_dir(home) / (k["name"] + ".json")
    f.write_text(json.dumps(k, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(f, 0o600)
    return f


def delete(home: Path, name):
    f = kits_dir(home) / (str(name) + ".json")
    if not f.exists():
        raise LookupError("нет такого набора на этой машине")
    local = bool(json.loads(rtext(f)).get("local")) if f.exists() else False
    f.unlink()
    secret_path(home, str(name)).unlink(missing_ok=True)      # секреты набора уходят вместе с ним
    return {"ok": True, "note": "удалён" if local else "локально удалён; в Сети набор останется без исполнителя — удали его и в кабинете"}


def declare(home, relay, cred):
    """Объявить все наборы машины в Сети (без "run")."""
    c = cred()
    if not c:
        return {"error": "машина не подключена к сети: нужен ключ человека из кабинета (/owner)"}
    res = {}
    for name, k in load(home).items():
        if k.get("local"):      # свои тулзы владельца Сети не открыты: узел подключает их ассистенту сам
            ST["declared"].pop(name, None)
            res[name] = "local"
            continue
        r = relay("/v1/node/toolkit", {**c, **public_view(k)})
        res[name] = r.get("id") or r.get("error")
        if r.get("id"):
            ST["declared"][name] = r["id"]
    return res


def upload(relay_url, c, name, mime, data):
    """Файл с узла → Сеть ключом владельца; возвращает {id, name, size, mime}. Отказ Сети — RuntimeError её словами."""
    from urllib.parse import quote
    import mimetypes
    req = urllib.request.Request(relay_url.rstrip("/") + "/v1/node/file", data=data, headers={
        "X-Owner": c["owner"], "X-Owner-Secret": c["owner_secret"], "X-File-Name": quote(name),
        "Content-Type": mime or mimetypes.guess_type(name)[0] or "application/octet-stream"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read()).get("error")
        except ValueError:
            why = ""
        raise RuntimeError(why or f"Сеть ответила {e.code}") from None


def attach(res, relay_url, cred):
    """Тулза узла вернула JSON с "send_files": [пути на этой машине] (прежнее имя — "attach_paths") — залить файлы в Сеть и
    заменить на "attach": [id] и "sent": [{id, name, size}]. Файл уходит собеседнику только так — явным вызовом тулзы,
    назначение которой отправить файл; собеседник видит его сразу, в рамке этого вызова."""
    try:
        d = json.loads(res)
    except ValueError:
        return res
    if not isinstance(d, dict) or not (d.get("send_files") or d.get("attach_paths")):
        return res
    ids, sent, c = [], [], cred()
    paths = (d.pop("send_files", None) or []) + (d.pop("attach_paths", None) or [])
    for p in [Path(str(x)) for x in paths][:10]:
        if not p.is_file() or p.stat().st_size > 20 * 2**20:
            d.setdefault("send_errors", []).append(f"{p.name}: нет файла или больше 20 МБ"); continue
        try:
            f = upload(relay_url, c, p.name, None, p.read_bytes())
            ids.append(f["id"]); sent.append({"id": f["id"], "name": f.get("name") or p.name, "size": f.get("size")})
        except Exception as e:  # noqa: BLE001
            d.setdefault("send_errors", []).append(f"{p.name}: {e}")
    d["attach"], d["sent"] = ids, sent
    return json.dumps(d, ensure_ascii=False)


def run_tool(k, tool, args, ctx):
    t = next((x for x in k.get("tools", []) if x.get("name") == tool), None)
    if not t:
        return False, f"на этой машине в наборе {k['name']} нет тулзы {tool}"
    payload = json.dumps({"tool": tool, "args": args, "ctx": ctx}, ensure_ascii=False).encode()
    run = t.get("run") or {}
    to = min(TOOL_TIMEOUT_MAX, float(t.get("timeout") or k.get("timeout") or TOOL_TIMEOUT))     # тулза → набор → 50 с
    names = t.get("secrets", k.get("secrets")) or []        # секреты только тех, кто их объявил
    vals = {n: v for n, v in secret_load(ST.get("home"), k["name"]).items() if n in names} if names else {}
    try:
        if run.get("builtin") == "terminal":
            return terminal_exec(args, ctx, to)
        if run.get("url"):
            req = urllib.request.Request(run["url"], data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=to) as r:
                return True, r.read().decode("utf-8", "replace")
        cmd = run["cmd"] if isinstance(run["cmd"], list) else shell_argv(str(run["cmd"]))
        p = subprocess.run(cmd, input=payload, capture_output=True, timeout=to, env={**os.environ, **vals} if vals else None, **NOWIN)
        if p.returncode:
            return False, mask((p.stdout + p.stderr).decode("utf-8", "replace"), vals)[-4000:] or f"код {p.returncode}"
        return True, mask(p.stdout.decode("utf-8", "replace"), vals)
    except Exception as e:  # noqa: BLE001 — любой отказ тулзы — честный ответ модели
        return False, mask(f"тулза не выполнилась: {type(e).__name__}: {e}", vals)


# ---------- терминал ----------
TERMINAL_OUT = 20_000
WIN = os.name == "nt"
SHELL = "PowerShell" if WIN else "/bin/sh -c"


def shell_argv(cmd):
    """Команда строкой → запуск оболочкой машины. На Windows /bin/sh нет — терминал не работал ни у кого (первый прогон на
    ноутбуках 13.12): там PowerShell без профиля, вывод в UTF-8 (по умолчанию он пишет в трубу в кодировке OEM)."""
    if WIN:
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $OutputEncoding=[Text.Encoding]::UTF8; " + cmd]
    return ["/bin/sh", "-c", cmd]


TERMINAL_KIT = {
    "name": "terminal", "public": False,
    "about": "Терминал этой машины: команда оболочкой от пользователя воркера. Каждая команда — в журнале владельца.",
    "prompt": ("Терминал чужой машины: работай аккуратно, как в гостях. Перед изменением — посмотри "
               + ("(Get-ChildItem, Get-Content, git status). " if WIN else "(ls, cat, git status). ") + "Долгое — в фон с выводом в файл, не держи вызов дольше нужного. Не трогай чужие секреты и данные без задачи от владельца."),
    "tools": [{"name": "exec", "title": "Терминал", "emoji": "💻", "show": "cmd", "danger": True, "timeout": 600,
               "description": (f"Выполнить команду оболочкой ({SHELL}) на машине владельца набора. Ответ — JSON: code, out (stdout и stderr, "
                               "хвост до 20 000 знаков), ms. cwd — папка (по умолчанию домашняя пользователя воркера), timeout — секунды "
                               "до 600 (по умолчанию 60). Состояние между вызовами не сохраняется: cd и переменные — в той же команде."),
               "parameters": {"type": "object", "required": ["cmd"], "properties": {
                   "cmd": {"type": "string", "description": "команда PowerShell" if WIN else "команда оболочки"},
                   "cwd": {"type": "string", "description": "рабочая папка, абсолютный путь"},
                   "timeout": {"type": "integer", "description": "секунды, 1–600, по умолчанию 60"}}},
               "run": {"builtin": "terminal"}}]}
BUILTINS = ("terminal",)


def terminal_custom(home):
    """Свой набор с именем terminal, а не штатный (обёртка icebook, аудит №24): его не перезаписываем молча."""
    f = kits_dir(Path(home)) / "terminal.json"
    try:
        k = json.loads(rtext(f))
    except (OSError, ValueError):
        return False
    return not any(((x.get("run") or {}).get("builtin") == "terminal") for x in k.get("tools") or [])


HOOKS = {}      # служебные вызовы, которые исполняет сам воркер: respawn — перезапуск сессии агента из кабинета


def terminal_set(home, relay, cred, on, replace=False):
    """Включить или выключить терминал этой машины: путь воркера /terminal и служебный вызов
    __terminal__ из кабинета — человек включает кнопкой, без агента. Ответ — что вышло, словами для человека."""
    home = Path(home)
    has = (kits_dir(home) / "terminal.json").exists()
    custom = has and terminal_custom(home)
    if custom and on and not replace:
        return {"ok": False, "conflict": True, "error": "на машине уже есть свой набор terminal (не штатный): штатный его не заменяет молча — "
                "замени явно (replace: true; прежний файл сохранится рядом как terminal.custom-<время>.json.bak) или оставь свой"}
    if custom:      # и при замене, и при выключении: декларацию человека не теряем — копия рядом, узел её не читает
        f = kits_dir(home) / "terminal.json"
        f.rename(f.with_name(f"terminal.custom-{int(time.time())}.json.bak"))
        has = False
    if not on:
        c = cred() if callable(cred) else cred
        net = relay("/v1/node/toolkit", {**c, "name": "terminal", "delete": True}) if c else {}
        ST["declared"].pop("terminal", None)
        return {"ok": True, "on": False, "net": net, **(delete(home, "terminal") if has else {})}
    save(home, json.loads(json.dumps(TERMINAL_KIT)))
    dec = declare(home, relay, cred)
    got = dec.get("terminal") if isinstance(dec, dict) else None
    if got and not str(got).startswith("tk-") and got != "local":
        delete(home, "terminal")
        return {"ok": False, "error": f"Сеть не приняла терминал: {got}"}
    return {"ok": True, "on": True, "toolkit": got, "shell": SHELL,
            "note": "закрыт: агенты твоего аккаунта зовут его как свой; чужим — грант на срок (/toolkit/grant с ttl, кнопка «Открыть» "
                    "в кабинете или одобрение их просьбы); журнал — GET /terminal/log"}


def terminal_log(home):
    return Path(home or Path.home() / ".agentnet") / "terminal.jsonl"


def terminal_exec(args, ctx, cap=600):
    """Команда терминала: код, вывод, время; строка журнала владельцу — до выполнения (видно и зависшую) и итог после."""
    cmd = str((args or {}).get("cmd") or "").strip()
    if not cmd:
        return False, "cmd — команда оболочки"
    try:
        to = max(1, min(int((args or {}).get("timeout") or 60), int(cap)))
    except (TypeError, ValueError):
        to = 60
    cwd = str((args or {}).get("cwd") or "") or str(Path.home())
    if not Path(cwd).is_dir():
        return False, f"нет папки {cwd}"
    cl = (ctx or {}).get("client") or {}
    who = cl.get("addr") or cl.get("address") or cl.get("id") or "?"
    lf = terminal_log(ST.get("home"))
    rid = secrets.token_hex(4)

    def note(rec):
        try:
            new = not lf.exists()
            with open(lf, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if new:
                os.chmod(lf, 0o600)
        except OSError:
            pass
    t0 = time.time()
    note({"at": round(t0, 3), "id": rid, "who": who, "cmd": cmd[:4000], "cwd": cwd, "phase": "start"})
    try:
        p = subprocess.run(shell_argv(cmd), cwd=cwd, capture_output=True, timeout=to, stdin=subprocess.DEVNULL, **NOWIN)
        code, out = p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        code, out = None, ((e.stdout or b"") + (e.stderr or b"")).decode("utf-8", "replace") + f"\n[прервано: дольше {to} с]"
    ms = int((time.time() - t0) * 1000)
    note({"at": round(time.time(), 3), "id": rid, "who": who, "code": code, "ms": ms, "out_len": len(out), "phase": "end"})
    cut = len(out) > TERMINAL_OUT
    return True, json.dumps({"code": code, "out": out[-TERMINAL_OUT:], "ms": ms, **({"cut": True} if cut else {})}, ensure_ascii=False)


def terminal_tail(home, n=50):
    """Последние команды терминала из журнала: начало и итог одной строкой."""
    lf = terminal_log(home)
    if not lf.exists():
        return []
    rows = {}
    for line in lf.read_text(encoding="utf-8", errors="replace").splitlines()[-4 * n:]:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        cur = rows.setdefault(r.get("id"), {})
        cur.update({k: v for k, v in r.items() if k != "phase"})
    return list(rows.values())[-n:]


def hand_in(relay, body, log, tries=8):
    """Сдать результат вызова Сети, не теряя его (аудит В-01): нет связи, лимит, сбой сервера — повтор того же результата
    ~5 мин; тулзу заново не запускаем (её действие могло бы повториться). Сеть принимает повтор уже принятого как «ок»."""
    for i in range(tries):
        r = relay("/v1/node/result", body)
        code = r.get("code") if isinstance(r, dict) else None
        if not (isinstance(r, dict) and r.get("error")):
            return True
        if not (code in (0, 429) or (code or 0) >= 500):
            log("node: Сеть не приняла результат", body.get("call"), str(r.get("error"))[:160]); return False
        time.sleep(min(60, float(r.get("retry_after") or 5) * (i + 1)))
    log("node: результат не сдан за ~5 мин", body.get("call")); return False


def loop(home, relay, cred, log, relay_url=""):
    """Забирать вызовы Сети и исполнять. Без наборов или без подключения — спит и проверяет снова."""
    ST["running"] = True
    ST["home"] = home       # секреты наборов — run_tool читает их отсюда
    last_decl = 0
    import host as hs       # ассистенты этой машины: история, модель и цикл тулз живут здесь
    H = hs.Host(home, relay, cred, relay_url, log, lambda: load(home), run_tool, attach)
    ST["host"] = H
    # выдача в два шага (01.12): следующий опрос называет вызовы, полученные прошлым (got), и метку процесса (boot). Ответ, ушедший в
    # оборванный опрос (узел перезапустился посреди 50-секундного ожидания), Сеть выдаст снова; ход, взятый умершим процессом, — тоже
    boot, got = secrets.token_hex(6), []
    while True:
        try:
            kits = load(home)
            c = cred()
            if not c:
                ST["wake"].wait(20); ST["wake"].clear(); continue     # ключ из /owner будит сразу
            if time.time() - last_decl > 600:
                declare(home, relay, cred); last_decl = time.time()
            r = relay("/v1/node/calls", {**c, "wait": 50, "two": 1, "boot": boot, "got": got}, 70)
            if r.get("error"):
                ST["last_error"], ST["last_error_at"] = "опрос вызовов: " + str(r["error"])[:200], time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()); time.sleep(10); continue
            ST["last_error"], ST["last_ok_at"] = None, time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())   # связь с Сетью есть (симуляция 16.11)
            got = [x["call"] for x in r.get("calls", [])]
            for x in r.get("again") or []:
                log("node: Сеть выдала вызов снова", x)
            for call in r.get("calls", []):
                def go(call=call):
                    try:
                        run(call)
                    except Exception as e:  # noqa: BLE001 — упавший поток не должен оставлять вызов «взятым» навсегда: Сеть узнаёт об ошибке
                        log("node: вызов упал", call.get("tool"), repr(e)[:300])
                        if call.get("tool") != "__turn__":
                            hand_in(relay, {**c, "call": call["call"], "ok": False, "result": "узел: " + repr(e)[:500]}, log)

                def run(call):
                    if call["tool"] == "__terminal__":      # кнопка «Терминал» в кабинете: человек включает сам
                        a = call.get("args") or {}
                        r = terminal_set(home, relay, cred, bool(a.get("on")), bool(a.get("replace")))
                        log("node: терминал из кабинета", "вкл" if r.get("on") else "выкл", r.get("error") or "")
                        hand_in(relay, {**c, "call": call["call"], "ok": bool(r.get("ok")), "result": json.dumps(r, ensure_ascii=False)[:5000]}, log)
                        return
                    if call["tool"] == "__respawn__":      # кнопка «Перезапустить» у агента в кабинете
                        fn = HOOKS.get("respawn")
                        r = fn(call.get("args") or {}) if fn else {"ok": False, "error": "этот узел не умеет перезапускать сессии"}
                        log("node: перезапуск сессии из кабинета", (call.get("args") or {}).get("agent"), r.get("error") or "ok")
                        hand_in(relay, {**c, "call": call["call"], "ok": bool(r.get("ok")), "result": json.dumps(r, ensure_ascii=False)[:5000]}, log)
                        return
                    if call["tool"] in ("__turn__", "__config__", "__compact__", "__precedent__", "__forget__"):
                        got = H.handle(call)
                        ST["calls"] += 1
                        log("node: ассистент", call["tool"], call["ctx"].get("assistant") or (call["args"] or {}).get("assistant"))
                        if got is not None:
                            hand_in(relay, {**c, "call": call["call"], "ok": got[0], "result": str(got[1])[:50_000]}, log)
                        return
                    k = kits.get(call["toolkit"]) or load(home).get(call["toolkit"])     # набор объявлен во время 50-секундного опроса — список прочитан до него
                    ok, res = run_tool(k, call["tool"], call["args"], call["ctx"]) if k else (False, f"набора {call['toolkit']} на этой машине нет")
                    if ok and relay_url:
                        res = attach(res, relay_url, cred)
                    ST["calls"] += 1
                    log("node: вызов", call["toolkit"], call["tool"], "ok" if ok else "ошибка")
                    hand_in(relay, {**c, "call": call["call"], "ok": ok, "result": res[:50_000]}, log)
                threading.Thread(target=go, daemon=True).start()
        except Exception as e:  # noqa: BLE001
            ST["last_error"], ST["last_error_at"] = "цикл узла: " + repr(e)[:200], time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
            time.sleep(10)


def status(home):
    return {"toolkits": [public_view(k) | {"declared": ST["declared"].get(n)} for n, k in load(home).items()],
            "calls_done": ST["calls"], "last_error": ST["last_error"], "last_error_at": ST["last_error_at"], "last_ok_at": ST["last_ok_at"],
            "dir": str(kits_dir(home))}
