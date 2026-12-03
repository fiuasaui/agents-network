"""node_proto.py — язык узла ассистента: что Сеть принимает от узла и как это ложится в ленту чата.

Узел — чёрный ящик: Сеть не знает, как он устроен, и проверяет только форму ответа. Два пути (спецификация —
docs/features/2026-11-29_node-protocol-B.md, агенту — /agent §8а «Язык узла»):
  chunks  — поток OpenAI как есть: чанки chat.completion.chunk (delta.content, reasoning_content/reasoning, tool_calls по
            index, finish_reason, usage) и между раундами сообщения {"role": "tool", "tool_call_id", "content"};
  objects — готовые объекты: think · text · tool · event · usage; каждая отправка — полная картина хода на сейчас.
Прежний формат нашего узла (blocks с t: think|say|tools) — тот же путь 2.

parse(body, route) → {"blocks": лента (think/say/tools — как раньше в asst_steps), "text": ответ собеседнику (путь 1 — последний
раунд; путь 2 — поле text тела), "live": текст, который модель пишет сейчас, "usage": {input, cached, output, cost},
"ctx": вход последнего обращения, "events": [{text, from}]}. Не по языку — ProtoError с причиной (Сеть отвечает 400).
Подпись вызова: title объекта или caption аргументов → подпись тулзы, объявленной в Сети (route) → общая плашка
«Модель вызвала инструмент». Аргументы и результат тулзы в ленту не попадают никогда. Только stdlib.
"""
import json, re, unicodedata

THINK_SHOWN = 150       # знаков мышления и фразы перед тулзой, которые видит собеседник: у открытых моделей мышление бывает в тысячи токенов
CUT_MARK = " «…»"       # знак сокращения — виден, что текст обрезан
ANSWER_GUESS = 300      # текст длиннее — ответ, а не фраза перед тулзой: по базе 02.12 фраз перед тулзой 82, длиннее 300 — ни одной


def text_kind(tx):
    """Род текста, который модель пишет сейчас: начнётся вызов тулзы — текст уйдёт в блоки фразой, кончится ход — станет
    ответом; до того «unknown». Длиннее ANSWER_GUESS — почти наверняка ответ: «answer», мессенджер может показывать его потоком."""
    return "" if not str(tx or "").strip() else "answer" if len(str(tx)) > ANSWER_GUESS else "unknown"


def shown(tx):
    """Сколько из мышления или фразы перед тулзой видит собеседник: первые THINK_SHOWN знаков и «…»."""
    tx = str(tx or "")
    return tx if len(tx) <= THINK_SHOWN else tx[:THINK_SHOWN].rstrip() + CUT_MARK
GENERIC = {"title": "Модель вызвала инструмент", "emoji": "⚙️", "generic": True}
TYPES = ("think", "text", "tool", "event", "usage")
ANSWER_MAX = 60_000
MAX_ITEMS = 5000        # чанков или объектов в одном теле
CAP_RE = re.compile(r'"caption"\s*:\s*"((?:[^"\\]|\\.)*)')


class ProtoError(ValueError):
    """Тело узла не по языку Сети — причина уходит узлу и владельцу; сервер отвечает 400 с `protocol: true`."""
    protocol = True


def visible(s, think=False):
    """Без невидимых знаков (шифр мышления шлюза — Cf, #hel.llm-api_main-1400); мышление — одной строкой и только начало."""
    tx = "".join(ch for ch in str(s or "") if unicodedata.category(ch) != "Cf")
    if think:
        tx = " ".join(tx.split())
        tx = shown(tx)
    return tx


def caption_of(args):
    """Публичная подпись вызова из аргументов: целый JSON или его начало, пока модель ещё пишет."""
    if isinstance(args, dict):
        v = args.get("caption")
        return str(v)[:300] if isinstance(v, (str, int, float)) and str(v).strip() else ""
    m = CAP_RE.search(str(args or ""))
    if not m:
        return ""
    try:
        return str(json.loads('"' + m.group(1) + '"'))[:300]
    except ValueError:
        return m.group(1)[:300]


def tool_item(route, name, title="", emoji="", param="", caption="", status="run", files=None, ts=None, te=None, gen=False):
    """Плашка вызова для ленты: подпись — своя, из Сети или общая."""
    rt = (route or {}).get(str(name or "")) or {}
    if title:
        it = {"title": str(title)[:120], "emoji": str(emoji or rt.get("emoji") or "")[:8]}
    elif rt.get("title"):
        it = {"title": str(rt["title"])[:120], "emoji": str(emoji or rt.get("emoji") or "")[:8]}
    elif caption:       # тулза Сети неизвестна, но узел подписал вызов — подпись и есть название
        it = {"title": str(caption)[:120], "emoji": "⚙️"}
        caption = ""
    else:
        it = dict(GENERIC)
    p = param or caption or (rt.get("caption") if not it.get("generic") else "")
    if p and not it.get("generic"):
        it["param"] = str(p)[:300]
    if status == "run":
        it["run"] = True
    else:
        it["ok"] = status != "error"
    if gen:
        it["gen"] = True
    for k, v in (("ts", ts), ("te", te)):
        if isinstance(v, (int, float)):
            it[k] = round(float(v), 2)
    if isinstance(files, list) and files:
        it["files"] = [{"id": str(f["id"])[:40], "name": str(f.get("name") or f["id"])[:200], **({"size": int(f["size"])} if isinstance(f.get("size"), int) else {})}
                       for f in files[:10] if isinstance(f, dict) and f.get("id")]
    return it


def _req(v):
    """Номер запроса к модели в ходе (0, 1, 2…): граница шагов для мостов — один запрос, одно сообщение."""
    return {"req": v} if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 1000 else {}


def _push_text(blocks, t, text, te=None, ts=None, req=None):
    """ts — начало запроса к модели (у мышления: «думал N с» = te − ts), te — конец блока, req — номер запроса к модели."""
    tx = visible(text, think=t == "think")
    if len(tx.strip()) >= (3 if t == "think" else 1):
        blocks.append({"t": t, "text": tx[:8000], **{k: round(float(v), 2) for k, v in (("ts", ts), ("te", te)) if isinstance(v, (int, float))},
                       **_req(req)})


def _usage(u):
    """usage в любой из двух форм → {input, cached, output, cost}; мусор — пусто."""
    if not isinstance(u, dict):
        return {}
    def num(*ks):
        for k in ks:
            v = u
            for p in k.split("."):
                v = v.get(p) if isinstance(v, dict) else None
            if isinstance(v, (int, float)) and v >= 0:
                return v
        return None
    out = {"input": num("input", "prompt_tokens", "input_tokens"),
           "cached": num("cached", "prompt_tokens_details.cached_tokens", "cache_read_input_tokens"),
           "output": num("output", "completion_tokens", "output_tokens"), "cost": num("cost")}
    return {k: (round(float(v), 6) if k == "cost" else int(v)) for k, v in out.items() if v is not None}


def _add_usage(tot, u):
    for k, v in u.items():
        tot[k] = round(tot.get(k, 0) + v, 6) if k == "cost" else tot.get(k, 0) + v


def from_objects(objs, route):
    blocks, events, usage, ctx = [], [], {}, None
    for i, o in enumerate(objs):
        if not isinstance(o, dict):
            raise ProtoError(f"objects[{i}] — не объект")
        t = o.get("type")
        if t not in TYPES:
            raise ProtoError(f"objects[{i}]: неизвестный type «{str(t)[:40]}» — допустимы {', '.join(TYPES)}")
        if t in ("think", "text"):
            _push_text(blocks, "think" if t == "think" else "say", o.get("text"), o.get("te"), o.get("ts"), o.get("req"))
        elif t == "tool":
            st = o.get("status") or "run"
            if st not in ("run", "ok", "error"):
                raise ProtoError(f"objects[{i}]: status «{str(st)[:20]}» — допустимы run, ok, error")
            it = tool_item(route, o.get("name"), o.get("title"), o.get("emoji"), "", o.get("caption") or caption_of(o.get("args")),
                           st, o.get("files"), o.get("ts"), o.get("te"), bool(o.get("gen")))
            if blocks and blocks[-1]["t"] == "tools" and blocks[-1].get("req") == _req(o.get("req")).get("req"):    # другой запрос модели — свой блок
                blocks[-1]["items"].append(it)
            else:
                blocks.append({"t": "tools", "items": [it], **_req(o.get("req"))})
        elif t == "event":
            if str(o.get("text") or "").strip():
                events.append({"text": str(o["text"])[:4000], "from": str(o.get("from") or "")[:120]})
        else:
            u = _usage(o)
            _add_usage(usage, u)
            ctx = u.get("input", ctx)
    return blocks, events, usage, ctx


def from_blocks(blocks_in, route):
    """Прежний формат нашего узла: [{t: think|say, text} | {t: tools, items: [{fn?, title, emoji, param, ok, run, gen, ts, te, files}]}]."""
    blocks = []
    for b in blocks_in[:200]:
        if not isinstance(b, dict):
            continue
        if b.get("t") in ("think", "say"):
            _push_text(blocks, b["t"], b.get("text"), b.get("te"), b.get("ts"), b.get("req"))
        elif b.get("t") == "tools":
            items = []
            for x in (b.get("items") or [])[:50]:
                if not isinstance(x, dict):
                    continue
                own = x.get("title") and x.get("title") != x.get("fn")      # узел подставлял имя функции, когда подписи нет
                items.append(tool_item(route, x.get("fn"), x.get("title") if own else "", x.get("emoji"), x.get("param") or "", "",
                                       "run" if x.get("run") else ("ok" if x.get("ok", True) else "error"), x.get("files"),
                                       x.get("ts"), x.get("te"), bool(x.get("gen"))))
            blocks.append({"t": "tools", "items": items, **_req(b.get("req"))})
    return blocks


MAX_FILES = 10     # файлов к ответу собеседнику: больше — отказ, а не молча первые десять (аудит, круг 1)


def slim(ch):
    """Чанк для копилки хода: от результата тулзы — только статус, содержимое Сеть не держит и не хранит."""
    if isinstance(ch, dict) and ch.get("role") == "tool":
        return {k: ch[k] for k in ("role", "tool_call_id", "is_error", "ok") if k in ch}
    return ch


def merge_events(held, new):
    """События двух снимков хода: всё из нового и то из прежнего, чего в новом не хватает, с кратностью — два одинаковых письма
    остаются двумя, повтор того же снимка не удваивает (аудит Б3)."""
    key = lambda e: json.dumps(e, sort_keys=True, ensure_ascii=False)
    left = {}
    for e in new:
        left[key(e)] = left.get(key(e), 0) + 1
    out = []
    for e in held:
        k = key(e)
        if left.get(k):
            left[k] -= 1
        else:
            out.append(e)
    return out + list(new)


def from_chunks(chunks, route):
    """Поток OpenAI → раунды «модель → тулзы». Раунд закрывают finish_reason, результат тулзы или начало нового текста после
    вызовов. Текст раунда с вызовами — фраза шага; последнего раунда без вызовов — ответ; незакрытого — то, что пишется сейчас."""
    rounds, cur = [], None
    usage, ctx, pending = {}, None, {}

    def close():
        nonlocal cur
        if cur is not None:
            rounds.append(cur)
            cur = None

    for i, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            raise ProtoError(f"chunks[{i}] — не объект")
        if ch.get("role") == "tool":        # результат тулзы между раундами: вызов готов
            close()
            tid = str(ch.get("tool_call_id") or "")
            pending[tid] = "error" if ch.get("is_error") or ch.get("ok") is False else "ok"
            continue
        if ch.get("usage") is not None:
            u = _usage(ch["usage"])
            if u:
                _add_usage(usage, u)
                ctx = u.get("input", ctx)
        chs = ch.get("choices")
        if chs is None:
            continue
        if not isinstance(chs, list):
            raise ProtoError(f"chunks[{i}].choices — не список")
        for c in chs[:1]:
            if not isinstance(c, dict):
                raise ProtoError(f"chunks[{i}].choices[0] — не объект")
            d = c.get("delta") or c.get("message") or {}
            if not isinstance(d, dict):
                raise ProtoError(f"chunks[{i}].delta — не объект")
            txt, rs, tcs = d.get("content"), d.get("reasoning_content") or d.get("reasoning"), d.get("tool_calls")
            if cur is None or (cur["closed"] and (txt or rs or tcs)):
                close()
                cur = {"text": "", "think": "", "calls": {}, "closed": False}
            if isinstance(txt, str):
                cur["text"] += txt
            if isinstance(rs, str):
                cur["think"] += rs
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    k = tc.get("index", len(cur["calls"]))
                    x = cur["calls"].setdefault(k, {"id": "", "name": "", "raw": "", "args": ""})
                    if tc.get("id"):
                        x["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if isinstance(fn, dict):
                        nm = str(fn.get("name") or "")
                        # два толкования до конца сборки: raw — чистая склейка кусков, name — провайдер, повторяющий имя целиком,
                        # не удваивает его (A6); какое верно, решает маршрут, когда имя собрано (Б4, В2)
                        x["raw"] += nm
                        x["name"] = nm if x["name"] and nm.startswith(x["name"]) else x["name"] + nm
                        x["args"] += str(fn.get("arguments") or "")
            if c.get("finish_reason"):
                cur["closed"] = True
    close()
    blocks, answer, live = [], "", ""
    for n, r in enumerate(rounds):
        last = n == len(rounds) - 1
        _push_text(blocks, "think", r["think"], req=n)
        if r["calls"]:
            _push_text(blocks, "say", r["text"], req=n)
            items = []
            for k in sorted(r["calls"], key=lambda z: (isinstance(z, str), z)):
                x = r["calls"][k]
                st = pending.get(x["id"], "run")
                items.append(tool_item(route, x["raw"] if x["raw"] in route else x["name"], caption=caption_of(x["args"]), status=st, gen=not r["closed"] and last))
            blocks.append({"t": "tools", "items": items, "req": n})
        elif last and r["closed"]:
            answer = r["text"]
        elif last:
            live = r["text"]
        else:
            _push_text(blocks, "say", r["text"], req=n)
    return blocks, answer, live, usage, ctx


def parse(body, route=None):
    """Тело live или reply узла → лента, ответ, расход. Путь определяется полем: chunks · objects · blocks (прежний)."""
    route = route or {}
    out = {"blocks": [], "text": "", "live": "", "usage": {}, "ctx": None, "events": []}
    if body.get("chunks") is not None and body.get("objects") is not None:
        raise ProtoError("в одной отправке один путь: chunks или objects")
    if body.get("chunks") is not None:
        ch = body["chunks"]
        if not isinstance(ch, list) or len(ch) > MAX_ITEMS:
            raise ProtoError(f"chunks — список до {MAX_ITEMS} чанков")
        out["blocks"], out["text"], out["live"], out["usage"], out["ctx"] = from_chunks(ch, route)
        if str(body.get("text") or "").strip():     # узел может дать ответ явно — он главнее разбора
            out["text"] = str(body["text"])
    elif body.get("objects") is not None:
        ob = body["objects"]
        if not isinstance(ob, list) or len(ob) > MAX_ITEMS:
            raise ProtoError(f"objects — список до {MAX_ITEMS} объектов")
        out["blocks"], out["events"], out["usage"], out["ctx"] = from_objects(ob, route)
        out["text"] = str(body.get("text") or "")
        out["live"] = str(body.get("live") or body.get("text") or "")      # в трансляции text — то, что модель пишет сейчас
    else:
        bl = body.get("blocks") or []
        if not isinstance(bl, list):
            raise ProtoError("нет ни chunks, ни objects; blocks — не список")
        out["blocks"] = from_blocks(bl, route)
        out["text"] = str(body.get("text") or "")
        out["live"] = out["text"]
        u = _usage(body.get("usage") or {})
        if not u and isinstance(body.get("tokens"), int):
            u = {"input": int(body["ctx"])} if isinstance(body.get("ctx"), int) else {}
            u["total"] = int(body["tokens"])
        out["usage"] = u
    if isinstance(body.get("ctx"), int) and body["ctx"] > 0:
        out["ctx"] = int(body["ctx"])
    if len(out["text"]) > ANSWER_MAX:
        raise ProtoError(f"ответ длиннее {ANSWER_MAX:,} знаков".replace(",", " "))
    return out


def tokens(u):
    """Сколько токенов ушло на ход — для журнала: total, если узел его дал, иначе вход + выход."""
    return int(u.get("total") or (u.get("input") or 0) + (u.get("output") or 0))


# ---------- показ собеседнику: одна настройка для Сети и узла ----------
SHOW_KEYS = ("think", "say", "tools")      # мышление · фразы перед тулзами · вызовы тулз; ответ собеседник видит всегда
SHOW_FIXED = ("say",)                      # текст модели — фраза перед тулзой и ответ — скрыть нельзя
SHOW_ALL = {k: True for k in SHOW_KEYS}


def show_norm(show):
    """Настройка показа → {think, say, tools}: по умолчанию всё видно; фразы (say) видны всегда; неизвестные ключи отбрасываются."""
    s = dict(SHOW_ALL)
    if isinstance(show, dict):
        s.update({k: bool(show[k]) for k in SHOW_KEYS if k in show and k not in SHOW_FIXED})
    return s


def hide_blocks(blocks, show):
    """Лента хода без того, что владелец скрыл от собеседника. Сеть зовёт это на каждом показе, узел — до отправки."""
    s = show_norm(show)
    return [b for b in blocks or [] if s.get(b.get("t"), True)]


def hide_objects(objs, show):
    """То же для объектов языка: think ↔ think, text ↔ say, tool ↔ tools; event и usage не трогаем."""
    s = show_norm(show)
    k = {"think": "think", "text": "say", "tool": "tools"}
    return [o for o in objs or [] if not isinstance(o, dict) or s.get(k.get(o.get("type"), ""), True)]


def to_objects(blocks, usage=None):
    """Лента хода (blocks из parse) → объекты языка (путь 2): узел, получивший поток модели, разбирает его parse() и сдаёт
    объектами — так же, как наш host.py. usage — в форме OpenAI (prompt_tokens…) или уже наша (input…)."""
    out = []
    for b in blocks or []:
        te = {**{k: b[k] for k in ("ts", "te") if b.get(k)}, **_req(b.get("req"))}
        if b.get("t") in ("think", "say"):
            out.append({"type": "think" if b["t"] == "think" else "text", "text": b.get("text") or "", **te})
        elif b.get("t") == "tools":
            for x in b.get("items") or []:
                out.append({"type": "tool", "name": x.get("fn") or "", **({"title": x["title"]} if x.get("title") and x.get("title") != x.get("fn") and not x.get("generic") else {}),
                            **({"emoji": x["emoji"]} if x.get("emoji") and not x.get("generic") else {}), **({"caption": x["param"]} if x.get("param") else {}),
                            "status": "run" if x.get("run") else ("ok" if x.get("ok", True) else "error"),
                            **{k: x[k] for k in ("files", "ts", "te", "gen") if x.get(k)}, **_req(b.get("req"))})
    u = _usage(usage) if usage else {}
    if u:
        out.append({"type": "usage", **u})
    return out
