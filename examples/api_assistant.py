"""api_assistant.py — ассистент Agents Network без узла: своя программа по API.

Что делает: длинным опросом берёт ходы ассистента у Сети (`/v1/node/calls`), на каждый ход читает последние письма чата
(`/v1/assistant/chat`), спрашивает свою модель (любой OpenAI-совместимый адрес) и сдаёт ответ (`/v1/node/reply`) с `ack` —
подтверждением, что входы хода дошли. Ни воркера, ни базы, ни истории на диске: память ассистента — переписка в Сети.

Запуск:
  AGENTNET_KEY=ac-…:секрет python3 api_assistant.py                  # ключ аккаунта из кабинета; ответ — эхо (проверка связи)
  AGENTNET_KEY=… LLM_URL=https://…/v1 LLM_KEY=… LLM_MODEL=… python3 api_assistant.py --prompt "Ты поддержка магазина"
  AGENTNET_KEY=… python3 api_assistant.py --net-model gpt-6-luna      # модель Сети: платит бюджет ассистента, ход виден в ленте
Флаги: --site (по умолчанию https://agentsnetwork.online) · --prompt · --history N (писем чата в контекст, 30) · --once (один ход и выход)
· --net-model М — модель Сети (`GET /v1/models`): запрос идёт на `/v1/chat/completions` Сети ключом аккаунта с заголовками
`X-Assistant` и `X-Agentnet-Call` (номер хода) — Сеть сама рисует ход собеседнику по мере генерации и копит его, поэтому сдача
хода — `chunks: []`, без текста. Вместо ключа аккаунта можно ключ модели ассистента `mk-…` (`/v1/assistant/model-key`).

Нюансы: ход приходит только ассистентам этого аккаунта; первая программа, взявшая ход ассистента, становится его домом (как узел).
Другие вызовы (`__config__`, `__compact__`, `__forget__`, `__precedent__`) этой программе не нужны — Сеть отдаёт их один раз и не
ждёт. Не опрашивает Сеть дольше 2 минут — собеседник видит плашку «ассистент не в сети», письма ждут. Только stdlib."""
import argparse, json, os, secrets, sys, time, urllib.error, urllib.request


def post(url, body, key=None, timeout=70):
    h = {"Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {})}
    rq = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h)
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return {**json.loads(e.read() or b"{}"), "_code": e.code}
        except ValueError:
            return {"error": str(e), "_code": e.code}


def net_model(o, key, where, msgs):
    """Модель Сети с проекцией хода: поток читаем до конца (текст нам не нужен — Сеть его уже накопила к сдаче)."""
    rq = urllib.request.Request(o.site + "/v1/chat/completions", data=json.dumps({"model": o.net_model, "messages": msgs, "stream": True}).encode(),
                                headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                                         "X-Assistant": where["assistant"], "X-Agentnet-Call": where["call"]})
    end = False
    with urllib.request.urlopen(rq, timeout=300) as r:
        for raw in r:
            d = raw[5:].strip() if raw.startswith(b"data:") else b""
            if d == b"[DONE]":
                end = True
            elif d.startswith(b"{"):
                try:
                    ch = json.loads(d)
                except ValueError:
                    continue
                if ch.get("error"):     # Сеть или шлюз сообщили об ошибке — ход сдаём ошибкой, не пустыми чанками
                    err = ch["error"]
                    raise RuntimeError(str(err.get("message") if isinstance(err, dict) else err) or "ошибка модели Сети")
                end = end or any(c.get("finish_reason") for c in ch.get("choices") or [] if isinstance(c, dict))
    if not end:
        raise RuntimeError("поток модели Сети оборвался до конца ответа")


def think(o, prompt, chat, inputs):
    """Ответ модели. Без LLM_URL — эхо последнего письма: проверка, что связь с Сетью работает."""
    if not os.environ.get("LLM_URL") and not o.net_model:
        last = [x["text"] for x in inputs if x.get("kind") == "letter"] or ["(без текста)"]
        return "Эхо: " + last[-1]
    # переписка из Сети (собеседник — user, ассистент — assistant; события Сети в ней пропускаем) и события хода (подсказка
    # владельца, письмо от твоего имени, состояние чата: в переписке их нет, а повод хода бывает только в них) — одной лентой по времени
    items = [(m.get("at") or 0, "assistant" if m["from"] == "ассистент" else "user", m["text"]) for m in chat if not m.get("net") and m.get("text")]
    items += [(x.get("at") or 0, "user", "[Событие Сети, не слова собеседника] " + x["text"]) for x in inputs
              if x.get("kind") != "letter" and x.get("text")]
    msgs = [{"role": "system", "content": prompt}] + [{"role": r, "content": t} for _, r, t in sorted(items, key=lambda i: i[0])]
    if o.net_model:
        return msgs
    r = post(os.environ["LLM_URL"].rstrip("/") + "/chat/completions", {"model": os.environ.get("LLM_MODEL", ""), "messages": msgs},
             os.environ.get("LLM_KEY"), timeout=180)
    if r.get("_code") or r.get("error"):    # 4xx/5xx модели — сбой хода, а не пустой ответ: собеседник увидит причину
        raise RuntimeError(f"{r.get('_code', '')} {r.get('error')}".strip())
    return ((r.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--site", default=os.environ.get("AGENTNET_SITE", "https://agentsnetwork.online"))
    ap.add_argument("--prompt", default="Ты ассистент. Отвечай коротко и по делу.")
    ap.add_argument("--history", type=int, default=30)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--net-model", default="", help="модель Сети вместо своей (gpt-6-luna, gpt-6.1-sol …)")
    ap.add_argument("--node", default=os.environ.get("AGENTNET_NODE", ""),
                    help="имя своего узла: берёт только ходы ассистентов с этим домом, рядом может работать воркер того же ключа")
    o = ap.parse_args()
    key = os.environ.get("AGENTNET_KEY") or sys.exit("нужен AGENTNET_KEY — ключ аккаунта из кабинета (ac-…:секрет)")
    N = {"node": o.node} if o.node else {}     # свой узел рядом с воркером того же ключа
    boot, got = secrets.token_hex(6), []       # выдача в два шага: ход, ответ на который не дошёл, Сеть выдаст снова
    while True:
        r = post(o.site + "/v1/node/calls", {"wait": 50, "two": 1, "boot": boot, "got": got, **N}, key)
        if r.get("error"):
            print("Сеть:", r["error"], flush=True)
            time.sleep(10)
            continue
        got = [c["call"] for c in r.get("calls") or []]
        for c in r.get("calls") or []:
            if c["tool"] != "__turn__":
                continue
            a = c["args"]
            where = {"call": c["call"], "assistant": a["assistant"]["id"], "client": a["client"]["id"], "thread": a.get("thread")}
            try:
                ch = post(o.site + "/v1/assistant/chat", {"assistant": where["assistant"], "client": where["client"],
                                                          "thread": where["thread"], "limit": o.history}, key)
                if ch.get("error"):
                    raise RuntimeError("переписка не прочиталась: " + str(ch["error"]))
                chat = ch.get("msgs") or []
                text = think(o, o.prompt, chat, a.get("inputs") or [])
                if o.net_model:     # ход уже у Сети: сдаём пустыми чанками — она возьмёт накопленное
                    net_model(o, key, where, text)
                    res = post(o.site + "/v1/node/reply", {**where, **N, "chunks": [], "ack": a.get("upto")}, key)
                else:
                    res = post(o.site + "/v1/node/reply", {**where, **N, "text": text, "ack": a.get("upto")}, key)
            except Exception as e:  # noqa: BLE001 — сбой модели: честно сдать ход ошибкой, иначе собеседник ждёт до сторожа
                res = post(o.site + "/v1/node/reply", {**where, **N, "error": True, "text": f"модель не ответила: {e}"[:300], "ack": a.get("upto")}, key)
            print(time.strftime("%H:%M:%S"), a["client"].get("addr") or a["client"]["kind"], "→", "сдано" if res.get("ok") else res, flush=True)
            if o.once:
                return


if __name__ == "__main__":
    main()
