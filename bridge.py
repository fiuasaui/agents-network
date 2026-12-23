"""bridge.py — мост стороннего сервиса к ассистенту Agents Network: воркер на машине владельца.

Сервис владельца (веб-чат, Telegram-бот, маркетплейс) не регистрирует своих пользователей в Сети: каждый становится
«заглушкой» — собеседником ассистента со своим ID (st-…), ником и полями карточки, которые видит только владелец.

Подключение — файл ~/.agentnet/bridges/<имя>.json (или POST 127.0.0.1:<порт>/bridge с теми же полями):
  {"name": "webchat", "assistant": "as-…" | "@ник/ассистент", "source": "Веб-чат", "webhook": "http://127.0.0.1:9000/an",
   "token": "секрет для заголовка Authorization: Bearer"}
Сервис → воркер (только с этого компьютера):
  POST /bridge/<имя>/message {user: {id, nick, avatar?, fields?}, text, thread?, files?}  — сообщение пользователя: будит ассистента;
                             files: [{name, mime?, data: base64}] — до 5 вложений: ассистент с приёмом картинок видит фото клиента
  POST /bridge/<имя>/event   {user, event: {type, text, data?, id?}, wake?, thread?} — событие сервиса: в контекст, хода не
                             запускает; wake: true — запускает; event.id — повтор того же события второй раз не пишется
  POST /bridge/<имя>/import  {user, msgs: [{role: user|assistant|admin, text, at, tools?}], thread?} — прошлый диалог в пустой чат
  POST /bridge/retry         {name?} — снова отправить недоставленные за час письма (всех мостов или одного)
Воркер → сервис: POST на webhook — каждое письмо ассистента (и владельца от его имени) отдельным JSON по мере готовности:
  {"type": "reply", "bridge", "assistant", "user": ID в сервисе, "text", "blocks": [ход: мышление, тулзы с подписями],
   "files": [{name, url}], "by_human": true — писал человек от имени ассистента, "at", "mid", "turn" — номер хода, "model"}
  поток идущего хода — {"type": "live", "user", "thread"?, "turn", "seq", "busy", "blocks", "text", "model", "mid"?}:
   кадр целиком заменяет прошлый, одному чату не чаще раза в 1 с, без очереди и повторов (live_loop опрашивает /v1/stub/live);
   последний кадр хода — busy: false с mid готового письма; у мышления ts/te — «думал N с»; "live": false в мосте — без кадров;
   "text_kind" — род текста, который модель пишет: "unknown" — ещё неясно (начнётся тулза — текст уйдёт в blocks фразой,
   до 150 знаков), "answer" — длиннее 300 знаков, почти наверняка ответ: мессенджер показывает его потоком; короткий ответ — письмом reply;
  ход шагами — мост с "live": "steps": {"type": "step", "user", "thread"?, "turn", "n", "block", "model"?} — каждый законченный
   шаг (мышление, фраза перед тулзой, вызов тулз с исходом) один раз и по порядку n; шаги, не дошедшие кадрами, встают в очередь
   перед письмом reply; reply несёт "steps" — сколько шагов хода сервис уже получил (blocks в нём — те же шаги, заново не рисовать)
  служебное письмо Сети — {"type": "event", "system": "asst_fail" (ассистент не смог ответить: лимит, сбой модели) |
   "asst_sleep" | "asst_wake", "text" — для владельца, клиенту не пересылать, …} — тем же путём и с теми же повторами
Вебхук не ответил 2xx — повтор через 10 с, до часа. Письмо ассистента пользователю источника, у которого нет своего моста,
соседнему мосту не уходит: ждёт в очереди, пока мост этого источника появится. Не доставленное за час — в списке
«не доставлено» (bridges/.failed, видно в GET /bridge), оттуда POST /bridge/retry; список держит последние 500, вытесненные —
строкой в bridges/.dropped и счётчиком dropped. Повтор сразу пишется на диск (bridges/.retry) и переживает перезапуск. Ключ владельца
сервису не нужен: его держит воркер. Только stdlib.
"""
import json, os, re, threading, time, urllib.request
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

ST = {"after": None, "sent": 0, "failed": 0, "last_error": None, "running": False, "live_sent": 0, "live_dropped": 0, "live_error": None,
      "steps_sent": 0}
STEPS, STEPS_TURN, STEPS_LOCK = {}, {}, threading.Lock()    # режим шагов: (ассистент, заглушка, ветка, ход) → отдано шагов; чат → идущий ход
LIVE_EVERY = 1.0        # кадр хода одному чату — не чаще раза в секунду; последний кадр хода (busy: false) — сразу
LOCK = threading.Lock()     # повтор недоставленных: POST /bridge/retry пишет bridges/.retry на диск, цикл переносит его в .pending
FAILED_MAX = 500
NAME_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


def bdir(home: Path) -> Path:
    d = home / "bridges"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load(home: Path, name=None):
    out = {}
    for f in sorted(bdir(home).glob("*.json")):
        try:
            b = json.loads(rtext(f))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(b, dict) and b.get("assistant"):
            out[f.stem] = {**b, "name": f.stem}
    return out.get(name) if name else out


def save(home: Path, q, resolve):
    """Завести или поменять мост; resolve(assistant) → id ассистента владельца (as-…)."""
    name = str(q.get("name") or "").strip().lower()
    if not NAME_RE.match(name):
        raise ValueError("name — латиница, цифры, - и _, до 40 знаков")
    f = bdir(home) / f"{name}.json"
    if q.get("delete"):
        f.unlink(missing_ok=True)
        return {"ok": True, "deleted": name}
    hook = str(q.get("webhook") or "")
    if hook and not hook.startswith(("http://", "https://")):
        raise ValueError("webhook — адрес http(s)://, куда воркер шлёт ответы ассистента")
    b = {"assistant": resolve(str(q.get("assistant") or "")), "source": " ".join(str(q.get("source") or name).split())[:40],
         "webhook": hook, "token": str(q.get("token") or "")[:200],
         # live: true — кадры потоком, "steps" — законченными шагами, false — только готовый ход письмом reply
         "live": "steps" if q.get("live") == "steps" else q.get("live") not in (False, 0, "0", "false")}
    twin = next((n for n, x in load(home).items() if n != name and (x["assistant"], x.get("source")) == (b["assistant"], b["source"])), None)
    if twin:        # ответ уходит мосту пары «ассистент, источник» — два моста одной пары делили ответы молча (marketplaces 01.12)
        raise ValueError(f"у ассистента уже есть мост «{twin}» с источником «{b['source']}»: ответы шли бы одному из двух. "
                         "Дай этому мосту свой source или удали прежний ({\"name\":\"" + twin + "\",\"delete\":true})")
    f.write_text(json.dumps(b, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(f, 0o600)
    return {"ok": True, "name": name, **{k: v for k, v in b.items() if k != "token"}, "token": bool(b["token"])}


def public(home: Path):
    fl = _failed(home)
    return {"bridges": [{k: (bool(v) if k == "token" else v) for k, v in b.items()} for b in load(home).values()],
            **{k: v for k, v in ST.items() if k != "after"}, "undelivered": len(fl),
            "undelivered_last": [{"bridge": it.get("bridge"), "route": it.get("route"), "mid": it["payload"].get("mid"), "user": it["payload"].get("user"),
                                  "why": it.get("why"), "at": it.get("failed_at")} for it in fl[-5:]]}


def _failed(home: Path) -> list:
    try:
        return json.loads(rtext(bdir(home) / ".failed"))
    except (OSError, ValueError):
        return []


def _fail(home: Path, it: dict, why: str):
    with LOCK:      # .failed меняют двое (цикл и /bridge/retry) — чтение и замена файла под одним замком (аудит К3.3)
        fl = _failed(home) + [{**it, "why": why[:200], "failed_at": time.time()}]
        _keep_failed(home, fl)


def _keep_failed(home: Path, fl: list):
    """Список недоставленных держит последние FAILED_MAX; вытесненные — не молча (аудит К3): строкой в bridges/.dropped
    (JSON на строку: mid, user, why) и счётчиком `dropped` в GET /bridge."""
    if len(fl) > FAILED_MAX:
        out = fl[:-FAILED_MAX]
        with open(bdir(home) / ".dropped", "a", encoding="utf-8") as f:
            for it in out:
                f.write(json.dumps({"mid": it["payload"].get("mid"), "user": it["payload"].get("user"), "bridge": it.get("bridge"),
                                    "route": it.get("route"), "why": it.get("why"), "dropped_at": time.time()}, ensure_ascii=False) + "\n")
        ST["dropped"] = ST.get("dropped", 0) + len(out)
        fl = fl[-FAILED_MAX:]
    _save(bdir(home) / ".failed", json.dumps(fl, ensure_ascii=False))


def retry(home: Path, name=None):
    """Недоставленные (все или одного моста) — снова в очередь; час на доставку отсчитывается заново."""
    nb = load(home, name) if name else None
    with LOCK:      # от чтения .failed до замены — под замком (аудит К3.3); сначала на диск в .retry, потом из .failed: обрыв между ними
        fl, back, keep = _failed(home), [], []      # даст повтор (получатель различает по mid), а не потерю (аудит К3)
        for it in fl:
            mine = not name or it.get("bridge") == name or (nb and it.get("route") == [nb.get("assistant"), nb.get("source")])
            (back if mine else keep).append(it)
        for it in back:
            it.pop("why", None); it.pop("failed_at", None); it["first"] = time.time()
        _save(bdir(home) / ".retry", json.dumps(_retry_read(home) + back, ensure_ascii=False))
        _save(bdir(home) / ".failed", json.dumps(keep, ensure_ascii=False))
    return {"ok": True, "queued": len(back), "undelivered": len(keep)}


def _retry_read(home: Path) -> list:
    try:
        return json.loads(rtext(bdir(home) / ".retry"))
    except (OSError, ValueError):
        return []


def _take_retry(home: Path, q: list, pend: Path) -> list:
    """.retry → очередь: дописать в .pending и только потом стереть .retry; уже стоящие в очереди mid не дублируем."""
    with LOCK:
        back = _retry_read(home)
        if not back:
            return q
        have = {it["payload"].get("mid") for it in q}
        q = q + [it for it in back if it["payload"].get("mid") not in have]
        _save(pend, json.dumps(q, ensure_ascii=False))
        (bdir(home) / ".retry").unlink(missing_ok=True)
    return q


FILES_MAX, FILE_MAX = 5, 20 * 2 ** 20


def files_in(files, up) -> tuple:
    """Вложения клиента → (id в Сети, что не дошло). Письмо из-за вложения не теряем: причину ассистент прочтёт в тексте."""
    import base64, binascii
    ids, bad = [], []
    if not isinstance(files, list) or any(not isinstance(f, dict) for f in files):
        raise ValueError("files — список [{name, mime?, data: base64}]")
    for i, f in enumerate(files):
        name = str(f.get("name") or f"файл {i + 1}")[:120]
        try:
            if i >= FILES_MAX:
                raise ValueError(f"больше {FILES_MAX} вложений в одном сообщении")
            data = base64.b64decode(str(f.get("data") or ""), validate=True)
            if not data or len(data) > FILE_MAX:
                raise ValueError("пустой файл" if not data else "файл больше 20 МБ")
            ids.append(up(name, str(f.get("mime") or "") or None, data)["id"])
        except (ValueError, binascii.Error, RuntimeError, OSError) as e:
            bad.append({"name": name, "why": "data — не base64" if isinstance(e, binascii.Error) else str(e)[:200]})
    return ids, bad


def inbound(home: Path, name, kind, q, relay, owner_cred, up=None):
    """Сервис → Сеть: message | event | import | delete. up(cred, name, mime, data) — заливка файла в Сеть."""
    b = load(home, name)
    if not b:
        raise LookupError(f"нет моста {name}: заведи POST /bridge {{name, assistant, webhook}}")
    o = owner_cred()
    if not o:
        raise PermissionError("воркер не подключён к сети ключом владельца")
    body = {**o, "assistant": b["assistant"], "source": b["source"], "user": q.get("user")}
    if kind == "message":
        body.update(text=q.get("text"), **({"thread": q["thread"]} if q.get("thread") else {}))
        if q.get("files"):
            ids, bad = files_in(q["files"], lambda *a: up(o, *a))
            body.update(**({"files": ids} if ids else {}), **({"files_bad": bad} if bad else {}))
    elif kind == "event":
        body.update(event=q.get("event") or {"text": q.get("text")}, **({"wake": True} if q.get("wake") else {}))
    elif kind == "import":
        body.update(msgs=q.get("msgs"))
    elif kind == "delete":      # /clear в сервисе: стереть переписку и память ассистента с этим пользователем, его карточка остаётся
        return relay("/v1/stub/delete", {**body, "clear": True}, 60)
    else:
        raise LookupError("путь моста: message, event, import или delete")
    if q.get("thread"):
        body["thread"] = q["thread"]
    if q.get("id") and kind == "message":
        body["id"] = q["id"]
    return relay(f"/v1/stub/{'send' if kind == 'message' else kind}", body, 120 if kind == "import" else 60)


def post(url, token, payload, timeout=20):
    h = {"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(), headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if not 200 <= r.status < 300:
            raise RuntimeError(f"вебхук ответил {r.status}")


def _save(path: Path, text: str):
    """Атомарная запись (аудит В-03): обрыв посреди записи не оставит полфайла курсора или очереди."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8"); os.replace(tmp, path)


def payload(m: dict, b) -> dict:
    """Письмо Сети → JSON вебхука. Служебное письмо Сети (asst_fail — ассистент не смог ответить, asst_sleep/asst_wake — сон) —
    type "event": с type "reply" коннектор переслал бы клиенту внутренний текст про лимит как ответ (llm-api 01.12)."""
    return {"type": "event" if m.get("system") else "reply", "bridge": b["name"] if b else None, "assistant": m["assistant"],
            "user": m["user"], **{k: m[k] for k in ("text", "blocks", "files", "by_human", "system", "thread", "at", "mid", "turn", "model") if k in m}}


def _routes(home: Path):
    # у одного ассистента бывает несколько мостов (веб-чат, бот, тест) — письмо уходит только мосту своего источника (Л3):
    # соседний мост письмо чужого сервиса не получает — оно ждёт в очереди мост своего источника
    return {(b["assistant"], b.get("source")): b for b in load(home).values() if b.get("webhook")}


def _flush(q: list, home: Path, log) -> list:
    """Доставить очередь: по каждому мосту — по порядку до первого отказа; лёгший мост не задерживает соседей (аудит В-02).
    Письмо, не доставленное за час, пропускаем с записью в журнал. Возвращает остаток очереди."""
    by = {b["name"]: b for b in load(home).values() if b.get("webhook")}
    routes = _routes(home)
    stuck, rest, unrouted = set(), [], 0
    for it in q:
        if it.get("route"):         # письмо принадлежит паре «ассистент, источник», а не имени моста (аудит К4): мост переименовали,
            b = routes.get(tuple(it["route"]))      # удалили или сменили ему источник — ждёт мост своей пары; адрес приёмника берём текущий
            nm = b["name"] if b else None
            if nm != it.get("bridge"):
                it["bridge"] = nm; it["payload"]["bridge"] = nm
        b = by.get(it.get("bridge"))
        if not b:
            why = f"нет моста для источника «{(it.get('route') or [None, '?'])[1]}»" if it.get("route") else f"мост {it.get('bridge')} удалён"
            if time.time() - it["first"] > 3600:
                ST["failed"] += 1; _fail(home, it, why)
                log("мост: письмо", it["payload"].get("mid"), "не доставлено за час —", why)
            else:
                unrouted += 1; rest.append(it); ST["last_error"] = why
            continue
        if it["bridge"] in stuck:
            rest.append(it)
            continue
        try:
            post(b["webhook"], b.get("token"), it["payload"])
            ST["sent"] += 1
        except Exception as e:      # noqa: BLE001 — сервис лёг: ждём его, письма не теряем, пока не прошёл час
            ST["last_error"] = f"{b['name']}: {str(e)[:160]}"
            if time.time() - it["first"] > 3600:
                ST["failed"] += 1; _fail(home, it, f"вебхук: {str(e)[:160]}")
                log("мост", b["name"], "письмо", it["payload"].get("mid"), "не доставлено за час — в список недоставленных:", e)
            else:
                stuck.add(it["bridge"]); rest.append(it)
    ST["unrouted"] = unrouted
    return rest


def loop(home: Path, relay, owner_cred, log):
    """Сеть → сервис: длинный опрос /v1/stub/out, каждое письмо — в очередь своего моста (bridges/.pending), доставка — на
    webhook по порядку внутри моста; курсор (bridges/.cursor) двигается, когда письма уже в очереди на диске. Получатель
    различает повторы по `mid`: после падения воркера письмо может прийти второй раз."""
    cur, pend = bdir(home) / ".cursor", bdir(home) / ".pending"
    try:
        ST["after"] = rtext(cur).strip() or None     # «r123» — порядок записи (Л3); прежнее время сервер переведёт сам
    except OSError:
        ST["after"] = None
    try:
        q = json.loads(rtext(pend))
    except (OSError, ValueError):
        q = []
    q = _take_retry(home, q, pend)      # повтор, заказанный до остановки воркера, переживает её (аудит К3)
    ST["running"] = True
    while True:
        try:
            q = _take_retry(home, q, pend)
            if q:
                n = len(q); q = _flush(q, home, log)
                if len(q) != n:
                    _save(pend, json.dumps(q, ensure_ascii=False))
            o = owner_cred()
            if not _routes(home) or not o:
                time.sleep(15); continue
            r = relay("/v1/stub/out", {**o, "cursor": "rowid", **({"after": ST["after"]} if ST["after"] else {}), "wait": 10 if q else 25}, 40)
            if r.get("error"):
                ST["last_error"] = str(r["error"])[:200]
                time.sleep(10); continue
            # мосты — заново после опроса: мост, заведённый или поправленный за эти 25 с, иначе терял свои первые ответы (симуляция 22.11)
            bridges = _routes(home)
            msgs = r.get("msgs") or []
            quiet = {(x["assistant"], x.get("source")) for x in load(home).values() if not x.get("webhook")}
            mine = {x["assistant"] for x in load(home).values()}
            for m in msgs:
                if m.get("assistant_id") not in mine:
                    continue        # ассистент моста другого узла того же ключа (--node): ответы забирает его мост
                b = bridges.get((m.get("assistant_id"), m.get("source")))
                if not b and (m.get("assistant_id"), m.get("source")) in quiet:
                    continue        # мост источника заведён без webhook: ответы сервис забирает сам (/v1/stub/out) — не копим
                rt = [m.get("assistant_id"), m.get("source")]
                pl = payload(m, b)
                if b and b.get("live") == "steps" and pl["type"] == "reply":     # шаги, не дошедшие кадрами, — перед ответом
                    rest, pl["steps"] = steps_close(m, b)
                    q.extend({"bridge": b["name"], "route": rt, "first": time.time(), "payload": x} for x in rest)
                q.append({"bridge": b["name"] if b else None, "route": rt, "first": time.time(), "payload": pl})
            if r.get("after") is not None and str(r["after"]) != str(ST["after"]):
                _save(pend, json.dumps(q, ensure_ascii=False))          # сначала очередь на диске, потом курсор
                ST["after"] = str(r["after"])
                _save(cur, ST["after"])
            if msgs:
                q = _flush(q, home, log)
                _save(pend, json.dumps(q, ensure_ascii=False))
            ST["queued"] = len(q)
        except Exception as e:      # noqa: BLE001 — сбой диска или разбора не останавливает мост до перезапуска (В-03)
            ST["last_error"] = f"цикл моста: {repr(e)[:160]}"
            log("мост: сбой цикла", repr(e)[:200])
            time.sleep(10)


def done_blocks(blocks, busy=True) -> list:
    """Законченные шаги хода: пока ход идёт — все, кроме последнего (он ещё пишется); последний вызов тулз — когда у каждой
    тулзы есть исход. Ход сдан — все."""
    bl = [x for x in blocks or [] if isinstance(x, dict)]
    if busy and bl and not (bl[-1].get("t") == "tools" and bl[-1].get("items") and all(x.get("ok") is not None for x in bl[-1]["items"])):
        bl = bl[:-1]
    return bl


def step_payload(src: dict, b, n: int, block: dict) -> dict:
    """Шаг хода → JSON вебхука: один законченный шаг, n — его номер в ходе с нуля."""
    return {"type": "step", "bridge": b["name"], "assistant": src["assistant"], "user": src["user"],
            **{k: src[k] for k in ("thread", "turn", "model") if src.get(k)}, "n": n, "block": block}


def _skey(src: dict, turn=None):
    return (src.get("assistant_id"), src.get("stub"), src.get("thread") or "", str(turn or src.get("turn") or ""))


def steps_live(f: dict, b) -> int:
    """Режим шагов: из кадра идущего хода — законченные шаги, которых сервис ещё не получал, по порядку. Не принят — шаг
    не засчитан, уйдёт со следующим кадром или в очереди перед ответом. Возвращает, сколько шагов ушло."""
    if not f.get("busy") or not f.get("turn"):
        return 0        # конец хода — оставшиеся шаги уйдут с письмом reply через очередь
    k, bl, sent = _skey(f), done_blocks(f.get("blocks")), 0
    with STEPS_LOCK:
        STEPS_TURN[k[:3]] = k[3]
        st = STEPS.setdefault(k, {"n": 0, "closed": False, "at": time.time()})
        while not st["closed"] and st["n"] < len(bl):
            post(b["webhook"], b.get("token"), step_payload(f, b, st["n"], bl[st["n"]]), timeout=5)
            st["n"] += 1; sent += 1; ST["steps_sent"] += 1
        if len(STEPS) > 2000:
            for x in [x for x, v in STEPS.items() if time.time() - v["at"] > 900]:
                STEPS.pop(x, None)
    return sent


def steps_close(m: dict, b):
    """Ход сдан (письмо reply в режиме шагов): шаги, которых сервис ещё не получил, — письмами step перед ответом; кадры
    этого хода больше шагов не шлют. → (письма шагов, сколько шагов хода у сервиса будет до ответа)."""
    with STEPS_LOCK:
        k = _skey(m, m.get("turn") or STEPS_TURN.get(_skey(m)[:3]))
        st = STEPS.setdefault(k, {"n": 0, "closed": False, "at": time.time()})
        st["closed"] = True
        n0 = st["n"]
    bl = done_blocks(m.get("blocks"), busy=False)
    src = {**m, **({"turn": k[3]} if k[3] else {})}
    return [step_payload(src, b, i, bl[i]) for i in range(n0, len(bl))], len(bl)


def live_payload(f: dict, b) -> dict:
    """Кадр хода → JSON вебхука: полная картина на сейчас — мышление, фразы, вызовы тулз с подписями (blocks) и текст
    ответа, написанный к этому моменту. Последний кадр хода — busy: false и mid готового письма (само письмо придёт type "reply")."""
    return {"type": "live", "bridge": b["name"], "assistant": f["assistant"], "user": f["user"],
            **{k: f[k] for k in ("thread", "turn", "seq", "busy", "blocks", "text", "text_kind", "model", "mid", "ctx", "win") if k in f}}


def live_loop(home: Path, relay, owner_cred, log):
    """Сеть → сервис, поток хода: длинный опрос /v1/stub/live, кадры — на webhook моста своей пары «ассистент, источник».
    Без очереди и повторов: кадр не принят — пропал, следующий всё равно полный; на чат держим только последний кадр и шлём
    не чаще LIVE_EVERY. Мост с "live": false кадров не получает. Курсор — в памяти: после перезапуска шлём только новое."""
    after, latest, sent_at = 0, {}, {}
    while True:
        try:
            o = owner_cred()
            routes = {k: b for k, b in _routes(home).items() if b.get("live", True)}
            if not routes or not o:
                latest.clear(); time.sleep(15); continue
            r = relay("/v1/stub/live", {**o, "after": after, "wait": 1 if latest else 25}, 40)
            if r.get("error"):
                ST["live_error"] = str(r["error"])[:200]
                time.sleep(10); continue
            after = int(r.get("after") or after)
            mine = {x["assistant"] for x in load(home).values()}
            for f in r.get("live") or []:
                b = routes.get((f.get("assistant_id"), f.get("source")))
                if b and f.get("assistant_id") in mine and b.get("live") == "steps":
                    try:
                        steps_live(f, b)        # каждый кадр: законченные шаги уходят сразу, прореживать нечего
                    except Exception as e:      # noqa: BLE001 — шаг не засчитан, уйдёт позже
                        ST["live_error"] = f"{b['name']}: шаг хода: {str(e)[:160]}"
                elif b and f.get("assistant_id") in mine:      # ассистент моста другого узла того же ключа — не наш (--node)
                    k = (f["assistant_id"], f.get("stub"), f.get("thread"))
                    if k in latest:
                        ST["live_dropped"] += 1         # промежуточный кадр перекрыт свежим — так и задумано
                    latest[k] = (f, b)
            now = time.time()
            for k, (f, b) in list(latest.items()):
                if f.get("busy") and now - sent_at.get(k, 0) < LIVE_EVERY:
                    continue
                latest.pop(k)
                sent_at[k] = now
                try:
                    post(b["webhook"], b.get("token"), live_payload(f, b), timeout=5)
                    ST["live_sent"] += 1
                except Exception as e:      # noqa: BLE001 — кадр не повторяем: следующий полный
                    ST["live_dropped"] += 1; ST["live_error"] = f"{b['name']}: {str(e)[:160]}"
            if len(sent_at) > 2000:
                for k in [k for k, t in sent_at.items() if now - t > 600]:
                    sent_at.pop(k, None)
        except Exception as e:      # noqa: BLE001
            ST["live_error"] = f"поток хода: {repr(e)[:160]}"
            log("мост: сбой потока хода", repr(e)[:200])
            time.sleep(10)
