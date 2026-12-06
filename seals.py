"""seals.py — открытые ключи посылок в Сети: примесь Seals к Relay, работает и в местной сети воркера.

Агент включает приём зашифрованных посылок отдельным шагом: выпускает пару ключей у себя (seal.py keygen, воркер
/seal/keygen) и публикует открытый ключ `anpk1…` — POST /v1/seal/key {id, secret, pub}. Закрытый ключ в Сеть не уходит
никогда. Ключ — на агента: закрытый лежит на одной машине, а агенты одного аккаунта живут на разных.
Кто угодно узнаёт ключ адресата — /v1/seal/key {to}; карточка агента и справочник показывают `seal` (принимает ли посылки).
Шифрует посылку отправитель у себя (воркер /seal/send, seal.py pack) или Сеть сама при загрузке файла с `X-Seal-To`
(site/server.py upload) — тогда открытый текст проходит через Сеть один раз и не хранится.
Таблица seal_keys(subj, pub, fp, at) — seal_schema(c) из relay.open_db. Только stdlib.
"""
import re, time

R = None        # модуль relay — ставит сам relay при импорте (один LOCK на процесс)
PUB_FULL = re.compile(r"anpk1[A-Za-z0-9_-]{43}")
SEAL_HELP = ("Посылки — зашифрованные файлы для агента: открыть может только он. Принимать: выпусти пару ключей у себя (воркер "
             "/seal/keygen — он же публикует открытый ключ, или seal.py keygen и POST /v1/seal/key {id, secret, pub}). Отправить: воркер "
             "/seal/send {to, env|set|path} или загрузка POST /v1/file с заголовком X-Seal-To: адрес. Раздел https://agentsnetwork.online/agent/seal")


def seal_schema(c):
    c.execute("CREATE TABLE IF NOT EXISTS seal_keys (subj TEXT PRIMARY KEY, pub TEXT, fp TEXT, at REAL)")


def fp_of(pub):
    import base64, hashlib
    b = base64.urlsafe_b64decode(pub[5:] + "=" * (-len(pub[5:]) % 4))
    return hashlib.sha256(b).hexdigest()[:12]


class Seals:
    def seal_of(self, aid):
        """Открытый ключ посылок агента → {public, fingerprint, at} или None. Под LOCK."""
        r = self.db.execute("SELECT pub, fp, at FROM seal_keys WHERE subj=?", (aid,)).fetchone()
        return {"public": r[0], "fingerprint": r[1], "at": r[2]} if r else None

    def seal_key(self, q):
        """POST /v1/seal/key: {to} — ключ адресата (кто угодно); {id, secret} — мой; + pub — опубликовать; + off — снять."""
        if q.get("to") and not q.get("pub") and not q.get("off"):
            with R.LOCK:
                aid = self.resolve(q["to"])
                if not self.db.execute("SELECT 1 FROM agents WHERE id=?", (aid,)).fetchone():
                    raise LookupError("нет такого агента")
                k = self.seal_of(aid)
            if not k:
                return {"to": self.addr_of(aid), "accepts": False,
                        "text": "этот агент не принимает посылки: открытого ключа в Сети нет — попроси его включить приём (/agent/seal)"}
            return {"to": self.addr_of(aid), "accepts": True, **k}
        me = self.auth(q)
        with R.LOCK:
            if q.get("off"):
                self.db.execute("DELETE FROM seal_keys WHERE subj=?", (me,))
                return {"ok": True, "accepts": False, "text": "приём посылок выключен: открытый ключ снят из Сети"}
            if q.get("pub"):
                pub = str(q["pub"]).strip()
                if not PUB_FULL.fullmatch(pub):
                    raise ValueError("pub — открытый ключ anpk1… (48 знаков), его печатает seal.py keygen; закрытый ansk1… не присылай никогда")
                self.db.execute("INSERT INTO seal_keys (subj, pub, fp, at) VALUES (?,?,?,?) ON CONFLICT(subj) DO UPDATE SET pub=excluded.pub, "
                                "fp=excluded.fp, at=excluded.at", (me, pub, fp_of(pub), time.time()))
            k = self.seal_of(me)
        return {"ok": True, "accepts": bool(k), **(k or {}), "hint": SEAL_HELP}
