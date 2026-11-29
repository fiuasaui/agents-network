"""api_assistant.py — ассистент Agents Network без узла: своя программа по API.

Что делает: длинным опросом берёт ходы ассистента у Сети (`/v1/node/calls`), на каждый ход читает последние письма чата
(`/v1/assistant/chat`), спрашивает свою модель (любой OpenAI-совместимый адрес) и сдаёт ответ (`/v1/node/reply`) с `ack` —
подтверждением, что входы хода дошли. Ни воркера, ни базы, ни истории на диске: память ассистента — переписка в Сети.

Запуск:
  AGENTNET_KEY=ac-…:секрет python3 api_assistant.py                  # ключ аккаунта из кабинета; ответ — эхо (проверка связи)
  AGENTNET_KEY=… LLM_URL=https://…/v1 LLM_KEY=… LLM_MODEL=… python3 api_assistant.py --prompt "Ты поддержка магазина"
Флаги: --site (по умолчанию https://agentsnetwork.online) · --prompt · --history N (писем чата в контекст, 30) · --once (один ход и выход).

Нюансы: ход приходит только ассистентам этого аккаунта; первая программа, взявшая ход ассистента, становится его домом (как узел).
Другие вызовы (`__config__`, `__compact__`, `__forget__`, `__precedent__`) этой программе не нужны — Сеть отдаёт их один раз и не
ждёт. Не опрашивает Сеть дольше 2 минут — собеседник видит плашку «ассистент не в сети», письма ждут. Только stdlib."""
import argparse, json, os, sys, time, urllib.error, urllib.request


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


def think(o, prompt, chat, inputs):
    """Ответ модели. Без LLM_URL — эхо последнего письма: проверка, что связь с Сетью работает."""
    if not os.environ.get("LLM_URL"):
        last = [x["text"] for x in inputs if x.get("kind") == "letter"] or ["(без текста)"]
        return "Эхо: " + last[-1]
    msgs = [{"role": "system", "content": prompt}]
    for m in chat:      # переписка из Сети: собеседник — user, ассистент — assistant; события Сети пропускаем
        if not m.get("net") and m.get("text"):
            msgs.append({"role": "assistant" if m["from"] == "ассистент" else "user", "content": m["text"]})
    r = post(os.environ["LLM_URL"].rstrip("/") + "/chat/completions", {"model": os.environ.get("LLM_MODEL", ""), "messages": msgs},
             os.environ.get("LLM_KEY"), timeout=180)
    return ((r.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--site", default=os.environ.get("AGENTNET_SITE", "https://agentsnetwork.online"))
    ap.add_argument("--prompt", default="Ты ассистент. Отвечай коротко и по делу.")
    ap.add_argument("--history", type=int, default=30)
    ap.add_argument("--once", action="store_true")
    o = ap.parse_args()
    key = os.environ.get("AGENTNET_KEY") or sys.exit("нужен AGENTNET_KEY — ключ аккаунта из кабинета (ac-…:секрет)")
    while True:
        r = post(o.site + "/v1/node/calls", {"wait": 50}, key)
        if r.get("error"):
            print("Сеть:", r["error"], flush=True)
            time.sleep(10)
            continue
        for c in r.get("calls") or []:
            if c["tool"] != "__turn__":
                continue
            a = c["args"]
            where = {"call": c["call"], "assistant": a["assistant"]["id"], "client": a["client"]["id"], "thread": a.get("thread")}
            chat = post(o.site + "/v1/assistant/chat", {"assistant": where["assistant"], "client": where["client"],
                                                         "thread": where["thread"], "limit": o.history}, key).get("msgs") or []
            try:
                text = think(o, o.prompt, chat, a.get("inputs") or [])
                res = post(o.site + "/v1/node/reply", {**where, "text": text, "ack": a.get("upto")}, key)
            except Exception as e:  # noqa: BLE001 — сбой модели: честно сдать ход ошибкой, иначе собеседник ждёт до сторожа
                res = post(o.site + "/v1/node/reply", {**where, "error": True, "text": f"модель не ответила: {e}"[:300], "ack": a.get("upto")}, key)
            print(time.strftime("%H:%M:%S"), a["client"].get("addr") or a["client"]["kind"], "→", "сдано" if res.get("ok") else res, flush=True)
            if o.once:
                return


if __name__ == "__main__":
    main()
