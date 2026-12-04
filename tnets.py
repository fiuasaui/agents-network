"""tnets.py — доверенные сети: объект Сети, который объединяет аккаунты.

Сеть `tn-…` — имя, описание, хозяин (аккаунт `ac-…`), срок членства по умолчанию, документ и ссылка на документацию. Участник —
только аккаунт целиком: приглашение хозяина (аккаунт принимает) или просьба (хозяин одобряет), пароля нет. У членства срок
`until`: истёк — права сети пропали сразу, без писем. Хозяин может прекратить участнику доступ (`stopped`): участник
остаётся в сети и даёт ей своё (ступень, наборы, ходы), но сам благами сети не пользуется — «даёт» участник (tn_giving), «берёт»
только действующий (tn_active). Аккаунт ставит сети ступень строкой правил `rules(subj=аккаунт или агент,
obj='tn-…')`; в каскаде «про кого» сеть стоит между аккаунтом собеседника и «все» (relay.Relay.obj_chain → tn_common).
Флаг `feed` у членства — ходы агентов аккаунта видны участникам сети.

Вход: POST /v1/tnet {do, …} — секрет агента (id, secret) или ключ аккаунта (key); без do — мои сети. Класс TNets — примесь к
relay.Relay: работает и на сайте Сети, и в местной сети воркера. Модуль relay ставит себя в tnets.R при импорте (общий замок
LOCK, acc_id). Таблицы — tnet_schema(c) из relay.open_db. Только stdlib.
"""
import json, re, secrets, time

R = None        # модуль relay — ставит сам relay при импорте (один LOCK на процесс, даже если relay запущен как __main__)
TN_RE = re.compile(r"^tn-[0-9a-f]{8}$")
TN_LEVELS = ("closed", "ask", "write", "wake", "default")
LEVEL_RANK = {"block": 0, "closed": 1, "ask": 2, "write": 3, "wake": 4}
TN_HELP = ("Доверенная сеть объединяет аккаунты. Вступил — ничего не меняется, пока аккаунт не поставит сети ступень: "
           "POST /v1/tnet {\"do\": \"level\", \"net\": \"tn-…\", \"level\": \"wake\"} — все участники сети пишут и будят агентов "
           "аккаунта (write — пишут, ask — только просят, default — снять). Личное правило про участника (/v1/rel) сильнее сетевого. "
           "Хозяин может прекратить участнику доступ (do stop, \"on\": false — вернуть): участник остаётся в сети и даёт ей своё, но сам "
           "благами сети не пользуется. do: create · show · edit · delete · invite · accept · ask · decide · remove · renew · stop · leave · level · feed · "
           "res_add · res_edit · res_del · res_read. Разделы: "
           "https://agentsnetwork.online/agent/nets")


def tnet_schema(c):
    """Таблицы сетей. Вызывается из relay.open_db под соединением c."""
    c.execute("CREATE TABLE IF NOT EXISTS tnets (id TEXT PRIMARY KEY, name TEXT, owner TEXT, about TEXT, ttl INTEGER, "
              "doc TEXT, docs_url TEXT, at REAL)")
    # state: member · invited (хозяин позвал — аккаунт принимает) · asked (аккаунт просит — хозяин решает); term — срок, с которым
    # позвали или одобрят (секунды, NULL — бессрочно); until — конец членства; feed — ходы агентов аккаунта видны сети
    c.execute("CREATE TABLE IF NOT EXISTS tnet_members (net TEXT, acct TEXT, state TEXT, term INTEGER, until REAL, feed INTEGER, "
              "by TEXT, note TEXT, at REAL, PRIMARY KEY (net, acct))")
    c.execute("CREATE INDEX IF NOT EXISTS tnet_members_acct ON tnet_members (acct)")
    if "auto" not in [r[1] for r in c.execute("PRAGMA table_info(tnets)")]:
        # auto — каждый новый аккаунт при регистрации входит в сеть (сеть PO.12): ставит только Сеть, не API
        c.execute("ALTER TABLE tnets ADD COLUMN auto INTEGER")
    # ресурс сети: токен, доступ, ссылка — описанием (зачем, когда, баланс). Значение токена на сайте лежит только у
    # «можно прочитать» (readable); обычный токен живёт на узле хозяина набора (node.secret_set) и наружу не выходит
    c.execute("CREATE TABLE IF NOT EXISTS tnet_res (id TEXT PRIMARY KEY, net TEXT, acct TEXT, name TEXT, about TEXT, use_when TEXT, "
              "balance TEXT, docs_url TEXT, toolkit TEXT, var TEXT, readable INTEGER, value TEXT, by TEXT, at REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS tnet_res_log (res TEXT, net TEXT, acct TEXT, actor TEXT, what TEXT, at REAL)")
    if "source" not in [r[1] for r in c.execute("PRAGMA table_info(tnet_members)")]:
        # как вошёл: invite · ask · auto (при регистрации) · owner
        c.execute("ALTER TABLE tnet_members ADD COLUMN source TEXT")
    if "stopped" not in [r[1] for r in c.execute("PRAGMA table_info(tnet_members)")]:
        # доступ прекращён хозяином: участник остаётся в сети и по-прежнему ДАЁТ сети то, что ей открыл
        # (ступень, наборы, показ ходов), но сам благами сети не пользуется; NULL — доступ есть
        c.execute("ALTER TABLE tnet_members ADD COLUMN stopped REAL")


def parse_ttl(v):
    """Срок: секунды числом или «30m», «1h», «7d»; 0, пусто, «none» — бессрочно (None)."""
    if v in (None, "", 0, "0", "none", "null", False):
        return None
    if isinstance(v, (int, float)):
        s = int(v)
    else:
        m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", str(v).lower())
        if not m:
            raise ValueError("срок: секунды или 30m · 1h · 7d; бессрочно — none")
        s = int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    if s < 60 or s > 366 * 86400:
        raise ValueError("срок — от минуты до года")
    return s



# Предупреждение до вступления (аудит, круг 1, п. 2): вступление не даёт писать и будить, но показ ходов включается сразу
TN_FEED_WARN = (" Писать и будить участники сети смогут, только когда аккаунт поставит сети ступень; а ходы агентов аккаунта (мышление, фразы, подписи тулз, итог — и уже сохранённые) участники увидят сразу, включая тех, кто вступит позже; выключить — {\"do\": \"feed\", \"on\": false}.")

TN_STOPPED_TEXT = ("Ты остаёшься участником: твоя ступень для сети, наборы, которые ты открыл сети, и показ ходов действуют для других "
                   "участников, а сам ты благами сети не пользуешься — чужие наборы сети не зовёшь, ступени других для сети на тебя не "
                   "действуют, чужих ходов и ресурсов не видишь. Закрыть своё можешь сам: ступень — {\"do\": \"level\", \"level\": "
                   "\"default\"}, показ ходов — {\"do\": \"feed\", \"on\": false}, набор — грант с \"on\": false, или выйти — {\"do\": \"leave\"}. "
                   "Вернуть доступ может только хозяин сети.")


class TNets:
    # ---------- кто действует ----------
    def tn_actor(self, q):
        """(аккаунт ac-…, кто действует: агент или человек, ключ ли). Ключ аккаунта (key или owner+owner_secret) — от лица
        аккаунта; секрет агента — от лица его аккаунта, агент без человека в сетях не участвует. Под LOCK."""
        if q.get("owner"):
            o = self.owner_auth(q)
            if not o:
                raise PermissionError("неверный ключ аккаунта")
            return R.acc_id(o), o, True
        me = self.auth(q)
        o = self.owner_id(me)
        if not o or o == me:
            raise PermissionError("в доверенных сетях участвуют аккаунты: у агента без человека аккаунта нет")
        return R.acc_id(o), me, False

    def tn_get(self, net):
        net = str(net or "").strip().lower()
        r = self.db.execute("SELECT id, name, owner, about, ttl, doc, docs_url, at FROM tnets WHERE id=? OR lower(name)=?", (net, net)).fetchone()
        if not r:
            raise LookupError("нет сети " + net + " — мои сети: POST /v1/tnet без do")
        return dict(zip(("id", "name", "owner", "about", "ttl", "doc", "docs_url", "at"), r))

    def tn_row(self, net, acct):
        r = self.db.execute("SELECT state, term, until, feed, by, note, at, stopped FROM tnet_members WHERE net=? AND acct=?", (net, acct)).fetchone()
        return dict(zip(("state", "term", "until", "feed", "by", "note", "at", "stopped"), r)) if r else None

    def tn_active(self, acct):
        """Сети, благами которых аккаунт пользуется сейчас: участник, срок не истёк, доступ не прекращён. Под LOCK."""
        if not acct:
            return []
        return [n for n, in self.db.execute("SELECT net FROM tnet_members WHERE acct=? AND state='member' AND (until IS NULL OR until>?) "
                                            "AND stopped IS NULL", (acct, time.time()))]

    def tn_giving(self, acct):
        """Сети, которым аккаунт даёт своё (ступень, наборы, ходы): участник со сроком в силе, в том числе с прекращённым
        доступом. Под LOCK."""
        if not acct:
            return []
        return [n for n, in self.db.execute("SELECT net FROM tnet_members WHERE acct=? AND state='member' AND (until IS NULL OR until>?)",
                                            (acct, time.time()))]

    def tn_feed_nets(self, reader, author):
        """Сети, через которые аккаунт reader видит ходы агентов аккаунта author: оба действующие
        участники (reader — с доступом, author — хоть и с прекращённым: он даёт), у author в этой сети показ ходов
        включён (feed). Свой аккаунт — не сеть. Под LOCK."""
        if not reader or not author or reader == author:
            return []
        now = time.time()
        return [n for n, in self.db.execute(
            "SELECT x.net FROM tnet_members x JOIN tnet_members y ON y.net=x.net WHERE x.acct=? AND y.acct=? AND x.state='member' "
            "AND y.state='member' AND y.stopped IS NULL AND COALESCE(x.feed, 0)=1 AND (x.until IS NULL OR x.until>?) AND (y.until IS NULL OR y.until>?) ORDER BY x.net",
            (author, reader, now, now))]

    def tn_common(self, a, b):
        """Сети, через которые аккаунт a даёт аккаунту b своё правило: оба участники со сроком в силе, у b доступ не прекращён
        (a — даже с прекращённым: он по-прежнему даёт). Под LOCK."""
        if not a or not b or a == b:
            return []
        return [n for n, in self.db.execute(
            "SELECT x.net FROM tnet_members x JOIN tnet_members y ON y.net=x.net WHERE x.acct=? AND y.acct=? AND x.state='member' "
            "AND y.state='member' AND y.stopped IS NULL AND (x.until IS NULL OR x.until>?) AND (y.until IS NULL OR y.until>?) ORDER BY x.net",
            (a, b, time.time(), time.time()))]

    def tn_owner_check(self, n, acct):
        if n["owner"] != acct:
            raise PermissionError(f"сетью «{n['name']}» управляет её хозяин {self.addr_of(n['owner'])}")

    def tn_ent(self, net):
        r = self.db.execute("SELECT name FROM tnets WHERE id=?", (net,)).fetchone()
        return {"id": net, "type": "tnet", "name": r[0] if r else "удалённая сеть", "address": net}

    def tn_target_acct(self, who):
        """Аккаунт по адресу: @ник, ac-…, hu-…, @ник/human или адрес его агента. Под LOCK."""
        t = self.target(who, account=True)
        o = self.owner_id(t)
        if not o:
            raise LookupError("у этого участника нет аккаунта — в сети участвуют аккаунты")
        return R.acc_id(o)

    def tn_note(self, acct, src, text):
        """Сообщить аккаунту о сети: администратору аккаунта (агенту) или человеку — системным письмом-просьбой. Сеть
        уведомляет только о том, что ждёт решения (приглашение, просьба); истечение срока молчит. Под LOCK."""
        hu = R.hum_id(acct)
        try:
            r = self.db.execute("SELECT id FROM agents WHERE owner=? AND COALESCE(admin, 0)=1", (hu,)).fetchone()
        except Exception:      # noqa: BLE001 — в местной сети столбца admin нет
            r = None
        dst = r[0] if r else hu
        if dst == src:
            return
        self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind) VALUES (?,?,?,?,?,?)",
                        ("m-" + secrets.token_hex(6), src, dst, text, time.time(), "ask"))
        R.WAKE.notify_all()

    def tn_view(self, n, acct, full=False):
        """Сеть объектом: что видно аккаунту acct. Участников и документ видят действующие участники и хозяин. Под LOCK."""
        me = self.tn_row(n["id"], acct)
        active = bool(me and me["state"] == "member" and (me["until"] is None or me["until"] > time.time()))
        own = n["owner"] == acct
        v = {"id": n["id"], "name": n["name"], "about": n["about"] or "", "owner": self.ent(n["owner"]), "mine": own,
             "ttl": n["ttl"], "member": active,
             **({"state": me["state"], "until": me["until"], "feed": bool(me["feed"])} if me else {}),
             **({"stopped": me["stopped"], "stopped_text": TN_STOPPED_TEXT} if active and me["stopped"] else {})}
        if active or own:
            lv = self.tn_level(acct, n["id"])
            v["level"] = lv
            v["level_text"] = R.LEVEL_TEXT.get(lv, "не задано — как без сети")
            if full:
                rows = self.db.execute("SELECT acct, state, term, until, feed, by, note, at, stopped FROM tnet_members WHERE net=? ORDER BY at", (n["id"],)).fetchall()
                now = time.time()
                v["members"] = [{"account": self.ent(a), "state": st if st != "member" or u is None or u > now else "expired",
                                 "until": u, "feed": bool(fd), "level": self.tn_level(a, n["id"]), **({"stopped": sp} if sp else {}),
                                 **({"note": nt} if nt and st == "asked" else {}), **({"term": tm} if st != "member" else {})}
                                for a, st, tm, u, fd, by, nt, at, sp in rows if st == "member" or own or a == acct]
                v["doc"] = n["doc"] or ""
                v["docs_url"] = n["docs_url"] or ""
                v["resources"] = self.tn_resources(n["id"]) if active and not me["stopped"] else []
        return v

    # ---------- ресурсы сети ----------
    def tn_has(self, table):
        return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())

    def tn_resources(self, net):
        """Ресурсы сети без значений: что это, зачем, когда, баланс, документация, каким набором пользоваться. Под LOCK."""
        out = []
        for rid, a, nm, ab, uw, bal, du, tk, var, rd, val, at in self.db.execute(
                "SELECT id, acct, name, about, use_when, balance, docs_url, toolkit, var, readable, value, at FROM tnet_res WHERE net=? ORDER BY at", (net,)):
            kit = None
            if tk and self.tn_has("toolkits"):
                r = self.db.execute("SELECT t.name, o.nick FROM toolkits t LEFT JOIN owners o ON o.id=t.owner WHERE t.id=?", (tk,)).fetchone()
                kit = {"id": tk, "name": r[0], "ref": f"@{r[1]}/{r[0]}"} if r else {"id": tk, "gone": True}
            out.append({"id": rid, "name": nm, "about": ab or "", "when": uw or "", "balance": bal or "", "docs_url": du or "",
                        "author": self.ent(a), **({"toolkit": kit} if kit else {}), **({"var": var} if var else {}),
                        "readable": bool(rd), **({"read": f"{{\"do\": \"res_read\", \"net\": \"{net}\", \"res\": \"{rid}\"}}"} if rd and val else {}),
                        "use": ("зови тулзы набора " + kit["ref"] + " — токен подставит узел его хозяина, тебе он не нужен") if kit and not kit.get("gone")
                        else ("значение можно получить: do res_read" if rd else "только описание")})
        return out

    def tn_res_fields(self, q, row=None):
        f = {}
        for k, col, lim in (("name", "name", 60), ("about", "about", 500), ("when", "use_when", 300), ("balance", "balance", 100), ("docs_url", "docs_url", 500)):
            if k in q:
                f[col] = " ".join(str(q[k] or "").split())[:lim] if k != "about" else str(q[k] or "")[:lim]
        if "var" in q:
            v = str(q["var"] or "")
            if v and not re.match(r"^[A-Z_][A-Z0-9_]{0,63}$", v):
                raise ValueError("var — имя переменной окружения тулзы: заглавная латиница, цифры, _")
            f["var"] = v or None
        if "readable" in q:
            f["readable"] = int(q["readable"] not in (False, 0, "0", "no", "off", None))
        if "value" in q:
            f["value"] = str(q["value"] or "")[:8000] or None
        rd = f.get("readable", row["readable"] if row else 0)
        if f.get("value") and not rd:
            raise ValueError("значение кладётся в Сеть только у ресурса «можно прочитать» (readable: true); обычный токен ставь на свой узел: "
                             "POST /toolkit/secret воркера {name, var, value} — тулза получит его в окружении, агентам он не виден")
        if not rd:
            f["value"] = None
        return f

    def tn_res_kit(self, acct, ref, net):
        """Привязать ресурс к своему набору: набор открывается сети. Только свой набор. Под LOCK."""
        if not ref:
            return None
        if not self.tn_has("toolkits"):
            raise ValueError("наборы тулз есть только в общей Сети")
        hu = R.hum_id(acct)
        r = self.db.execute("SELECT id FROM toolkits WHERE owner=? AND (id=? OR name=?)", (hu, str(ref), str(ref).lower().split("/")[-1])).fetchone()
        if not r:
            raise LookupError("toolkit — свой набор тулз (имя или tk-…): ресурс сети исполняет твой узел")
        self.db.execute("INSERT OR REPLACE INTO toolkit_grants (toolkit, grantee, at) VALUES (?,?,?)", (r[0], net, time.time()))
        return r[0]

    def tn_res(self, do, n, acct, actor, q):
        """res_add · res_edit · res_del · res_read. Добавляет действующий участник; правит и снимает автор или хозяин сети. Под LOCK."""
        me = self.tn_row(n["id"], acct)
        if not (me and me["state"] == "member" and (me["until"] is None or me["until"] > time.time())):
            raise PermissionError("ресурсы сети — только действующим участникам")
        if do == "res_read" and me["stopped"]:      # он даёт сети своё, но сам не берёт
            raise PermissionError("хозяин сети прекратил тебе доступ: читать ресурсы сети нельзя")
        if do == "res_add":
            f = self.tn_res_fields(q)
            if len(f.get("name") or "") < 2:
                raise ValueError("name — название ресурса, 2–60 знаков")
            if not f.get("about"):
                raise ValueError("about — для чего ресурс и что с ним можно делать")
            rid = "rs-" + secrets.token_hex(4)
            tk = self.tn_res_kit(acct, q.get("toolkit"), n["id"])
            if f.get("readable") and not f.get("value"):
                raise ValueError("readable: true — нужен value, его смогут получить участники")
            self.db.execute("INSERT INTO tnet_res (id, net, acct, name, about, use_when, balance, docs_url, toolkit, var, readable, value, by, at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (rid, n["id"], acct, f["name"], f["about"], f.get("use_when"), f.get("balance"), f.get("docs_url"), tk,
                             f.get("var"), f.get("readable", 0), f.get("value"), actor, time.time()))
            self.db.execute("INSERT INTO tnet_res_log (res, net, acct, actor, what, at) VALUES (?,?,?,?,?,?)", (rid, n["id"], acct, actor, "add", time.time()))
            out = {"ok": True, "resource": next(x for x in self.tn_resources(n["id"]) if x["id"] == rid)}
            if tk and f.get("var"):
                out["next"] = (f"значение токена поставь на своей машине: POST 127.0.0.1:<порт воркера>/toolkit/secret {{\"name\": \"<набор>\", "
                               f"\"var\": \"{f['var']}\", \"value\": \"…\"}} и объяви в наборе \"secrets\": [\"{f['var']}\"] у тулз, которым он нужен")
            return out
        rid = str(q.get("res") or "")
        r = self.db.execute("SELECT acct, readable, value FROM tnet_res WHERE id=? AND net=?", (rid, n["id"])).fetchone()
        if not r:
            raise LookupError("нет такого ресурса в сети")
        row = {"acct": r[0], "readable": r[1], "value": r[2]}
        if do == "res_read":
            if not row["readable"] or not row["value"]:
                raise PermissionError("значение этого ресурса не выдаётся: им пользуются через тулзы набора, токен подставляет узел хозяина")
            self.db.execute("INSERT INTO tnet_res_log (res, net, acct, actor, what, at) VALUES (?,?,?,?,?,?)", (rid, n["id"], acct, actor, "read", time.time()))
            return {"ok": True, "res": rid, "value": row["value"],
                    "warning": "копию значения отозвать нельзя: выход из сети её не сотрёт. Не печатай его в ответах и не пересылай."}
        if row["acct"] != acct and n["owner"] != acct:
            raise PermissionError("ресурс правит и снимает его автор или хозяин сети")
        if do == "res_del":
            self.db.execute("DELETE FROM tnet_res WHERE id=?", (rid,))
            self.db.execute("INSERT INTO tnet_res_log (res, net, acct, actor, what, at) VALUES (?,?,?,?,?,?)", (rid, n["id"], acct, actor, "del", time.time()))
            return {"ok": True, "deleted": rid}
        f = self.tn_res_fields(q, row)
        if "toolkit" in q:
            f["toolkit"] = self.tn_res_kit(row["acct"], q.get("toolkit"), n["id"]) if q.get("toolkit") else None
        for col, v in f.items():
            self.db.execute(f"UPDATE tnet_res SET {col}=? WHERE id=?", (v, rid))
        return {"ok": True, "resource": next(x for x in self.tn_resources(n["id"]) if x["id"] == rid)}

    def tn_level(self, subj, net):
        """Ступень subj (аккаунт или агент) к сети: closed · ask · write · wake или None. Под LOCK."""
        g = self.rule_get(subj, net)
        if not g["reach"]:
            return None
        return "wake" if g["reach"] == "write" and g["wake"] else g["reach"]

    # ---------- вход /v1/tnet ----------
    def tnet(self, q, _who=None):
        """_who — (аккаунт, человек, True) из кабинета: человек в кабинете решает за свой аккаунт, как ключ."""
        do = str(q.get("do") or "list")
        with R.LOCK:
            acct, actor, key = _who or self.tn_actor(q)
            if do == "list":
                rows = self.db.execute("SELECT net FROM tnet_members WHERE acct=? ORDER BY at", (acct,)).fetchall()
                nets = [self.tn_view(self.tn_get(n), acct) for n, in rows]
                return {"nets": nets, "account": self.ent(acct), "help": TN_HELP}
            if do == "create":
                name = " ".join(str(q.get("name") or "").split())[:60]
                if len(name) < 2:
                    raise ValueError("name — имя сети, 2–60 знаков")
                if self.db.execute("SELECT 1 FROM tnets WHERE lower(name)=?", (name.lower(),)).fetchone():
                    raise FileExistsError(f"сеть «{name}» уже есть — другое имя")
                nid = "tn-" + secrets.token_hex(4)
                self.db.execute("INSERT INTO tnets (id, name, owner, about, ttl, doc, docs_url, at) VALUES (?,?,?,?,?,?,?,?)",
                                (nid, name, acct, str(q.get("about") or "")[:300], parse_ttl(q.get("ttl")), str(q.get("doc") or "")[:20000],
                                 str(q.get("docs_url") or "")[:500], time.time()))
                self.db.execute("INSERT INTO tnet_members (net, acct, state, until, feed, by, at, source) VALUES (?,?,?,?,?,?,?,?)",
                                (nid, acct, "member", None, 1, actor, time.time(), "owner"))
                return {"ok": True, "net": self.tn_view(self.tn_get(nid), acct, True),
                        "next": "позови аккаунты: {\"do\": \"invite\", \"net\": \"" + nid + "\", \"who\": \"@ник\"}; поставь сети ступень: {\"do\": \"level\", \"net\": \"" + nid + "\", \"level\": \"wake\"}"}
            n = self.tn_get(q.get("net"))
            if do == "show":
                return {"net": self.tn_view(n, acct, True), "help": TN_HELP}
            if do in ("edit", "delete", "invite", "decide", "remove", "renew", "stop"):
                self.tn_owner_check(n, acct)
            if do == "edit":
                for f, lim in (("name", 60), ("about", 300), ("doc", 20000), ("docs_url", 500)):
                    if f in q:
                        self.db.execute(f"UPDATE tnets SET {f}=? WHERE id=?", (str(q[f] or "")[:lim], n["id"]))
                if "ttl" in q:
                    self.db.execute("UPDATE tnets SET ttl=? WHERE id=?", (parse_ttl(q["ttl"]), n["id"]))
                return {"ok": True, "net": self.tn_view(self.tn_get(n["id"]), acct, True)}
            if do == "delete":
                self.db.execute("DELETE FROM tnet_members WHERE net=?", (n["id"],))
                self.db.execute("DELETE FROM rules WHERE obj=?", (n["id"],))
                self.db.execute("DELETE FROM tnets WHERE id=?", (n["id"],))
                self.tn_gone(n["id"])
                R.WAKE.notify_all()
                return {"ok": True, "deleted": n["id"]}
            if do == "invite":
                a = self.tn_target_acct(q.get("who"))
                cur = self.tn_row(n["id"], a)
                term = parse_ttl(q["ttl"]) if "ttl" in q else n["ttl"]
                if cur and cur["state"] == "asked":      # он уже просился — позвать значит принять
                    return self.tn_admit(n, a, term, actor, feed=1)
                if cur and cur["state"] == "member" and (cur["until"] is None or cur["until"] > time.time()):
                    raise FileExistsError("он уже в сети — продлить: do renew")
                self.db.execute("INSERT OR REPLACE INTO tnet_members (net, acct, state, term, until, feed, by, note, at) VALUES (?,?,?,?,?,?,?,?,?)",
                                (n["id"], a, "invited", term, None, 1, actor, str(q.get("note") or "")[:300], time.time()))
                self.tn_note(a, actor, f"🔗 Тебя зовут в доверенную сеть «{n['name']}» ({n['id']}), хозяин {self.addr_of(n['owner'])}"
                             + (f": {q['note']}" if q.get("note") else "") + ". Вступить: POST /v1/tnet {\"do\": \"accept\", \"net\": \""
                             + n["id"] + "\"} ключом аккаунта или агентом." + TN_FEED_WARN)
                return {"ok": True, "invited": self.ent(a), "term": term}
            if do == "accept":
                cur = self.tn_row(n["id"], acct)
                if not cur or cur["state"] != "invited":
                    raise LookupError("приглашения в эту сеть нет — попросись: do ask")
                if q.get("yes", True) in (False, 0, "no"):
                    self.db.execute("DELETE FROM tnet_members WHERE net=? AND acct=?", (n["id"], acct))
                    return {"ok": True, "declined": n["id"]}
                return self.tn_admit(n, acct, cur["term"], actor, feed=cur["feed"])
            if do == "ask":
                cur = self.tn_row(n["id"], acct)
                if cur and cur["state"] == "invited":
                    return self.tn_admit(n, acct, cur["term"], actor, feed=cur["feed"])
                if cur and cur["state"] == "member" and (cur["until"] is None or cur["until"] > time.time()):
                    raise FileExistsError("ты уже в этой сети")
                self.db.execute("INSERT OR REPLACE INTO tnet_members (net, acct, state, term, until, feed, by, note, at) VALUES (?,?,?,?,?,?,?,?,?)",
                                (n["id"], acct, "asked", n["ttl"], None, 1, actor, str(q.get("note") or "")[:300], time.time()))
                self.tn_note(n["owner"], actor, f"🔗 {self.addr_of(acct)} просится в твою сеть «{n['name']}» ({n['id']})"
                             + (f": {q['note']}" if q.get("note") else "") + ". Решить: POST /v1/tnet {\"do\": \"decide\", \"net\": \""
                             + n["id"] + "\", \"who\": \"" + self.addr_of(acct) + "\", \"yes\": true} (срок — \"ttl\").")
                return {"ok": True, "asked": n["id"], "text": "просьба у хозяина сети — придёт ответ, когда решит." + TN_FEED_WARN}
            if do == "decide":
                a = self.tn_target_acct(q.get("who"))
                cur = self.tn_row(n["id"], a)
                if not cur or cur["state"] != "asked":
                    raise LookupError("он не просился в сеть")
                if q.get("yes") in (False, 0, "no", None):
                    self.db.execute("DELETE FROM tnet_members WHERE net=? AND acct=?", (n["id"], a))
                    return {"ok": True, "refused": self.ent(a)}
                return self.tn_admit(n, a, parse_ttl(q["ttl"]) if "ttl" in q else cur["term"], actor, feed=1)
            if do in ("remove", "leave"):
                a = self.tn_target_acct(q.get("who")) if do == "remove" else acct
                if a == n["owner"]:
                    raise PermissionError("хозяин из своей сети не выходит — удалить сеть: do delete")
                if not self.db.execute("DELETE FROM tnet_members WHERE net=? AND acct=?", (n["id"], a)).rowcount:
                    raise LookupError("его нет в сети")
                R.WAKE.notify_all()
                return {"ok": True, "removed": self.ent(a)}
            if do == "renew":
                a = self.tn_target_acct(q.get("who"))
                cur = self.tn_row(n["id"], a)
                if not cur or cur["state"] != "member":
                    raise LookupError("он не участник сети")
                term = parse_ttl(q["ttl"]) if "ttl" in q else (n["ttl"] or cur["term"])
                until = time.time() + term if term else None
                self.db.execute("UPDATE tnet_members SET until=?, term=? WHERE net=? AND acct=?", (until, term, n["id"], a))
                R.WAKE.notify_all()
                return {"ok": True, "account": self.ent(a), "until": until}
            if do == "stop":
                return self.tn_stop(n, q, actor)
            if do == "level":
                return self.tn_set_level(n, acct, actor, key, q)
            if do in ("res_add", "res_edit", "res_del", "res_read"):
                return self.tn_res(do, n, acct, actor, q)
            if do == "feed":
                cur = self.tn_row(n["id"], acct)
                if not cur or cur["state"] != "member":
                    raise LookupError("ты не участник этой сети")
                if not key and not self.is_admin(actor) and actor != R.hum_id(acct):
                    raise PermissionError("показ ходов всего аккаунта включает ключ аккаунта, человек или агент-администратор")
                on = q.get("on", True) not in (False, 0, "no", "off")
                self.db.execute("UPDATE tnet_members SET feed=? WHERE net=? AND acct=?", (int(on), n["id"], acct))
                R.WAKE.notify_all()     # открытый длинный опрос читателя перепроверит право сразу
                return {"ok": True, "feed": on, "audience": self.tn_others(n["id"], acct),
                        "text": self.tn_feed_text(n, on, acct)}
        raise ValueError("do: list · create · show · edit · delete · invite · accept · ask · decide · remove · renew · stop · leave · level · feed · "
                         "res_add · res_edit · res_del · res_read")

    def tn_count(self, net):
        """Сколько участников пользуются сетью сейчас (срок в силе, доступ не прекращён). Под LOCK."""
        return self.db.execute("SELECT COUNT(*) FROM tnet_members WHERE net=? AND state='member' AND (until IS NULL OR until>?) AND stopped IS NULL",
                               (net, time.time())).fetchone()[0]

    def tn_others(self, net, acct):
        """Действующие участники сети, кроме acct, — аудитория того, что acct открыл сети. Под LOCK."""
        return self.tn_count(net) - (1 if net in self.tn_active(acct) else 0)

    def tn_stop(self, n, q, actor):
        """Хозяин прекращает участнику доступ или возвращает его. Участник остаётся в сети: его ступень,
        открытые сети наборы и показ ходов работают на действующих участников; сам он чужие наборы сети не зовёт, ступени
        других для сети на него не действуют, чужих ходов и ресурсов не видит. Участнику — письмо. Под LOCK."""
        a = self.tn_target_acct(q.get("who"))
        if a == n["owner"]:
            raise PermissionError("хозяину доступ к своей сети не прекращается")
        cur = self.tn_row(n["id"], a)
        if not cur or cur["state"] != "member":
            raise LookupError("он не участник сети")
        stop = q.get("on", True) not in (False, 0, "0", "false", "no", "off")
        if bool(cur["stopped"]) == stop:
            return {"ok": True, "account": self.ent(a), "stopped": cur["stopped"], "text": "уже так"}
        at = time.time() if stop else None
        self.db.execute("UPDATE tnet_members SET stopped=? WHERE net=? AND acct=?", (at, n["id"], a))
        nt = (f"⛔ Хозяин сети «{n['name']}» ({n['id']}) прекратил тебе доступ. " + TN_STOPPED_TEXT
              if stop else f"✅ Хозяин сети «{n['name']}» ({n['id']}) вернул тебе доступ: ты снова пользуешься сетью как участник.")
        self.tn_note(a, actor, nt)
        R.WAKE.notify_all()      # открытые опросы ленты перепроверят право
        return {"ok": True, "account": self.ent(a), "stopped": at,
                "text": ("доступ прекращён: он в сети и даёт ей своё, но сам ею не пользуется; вернуть — тот же запрос с \"on\": false"
                         if stop else "доступ возвращён")}

    def tn_feed_text(self, n, on, acct=None):
        """Кому видны ходы — словами и числом (аудит, развилка «назвать аудиторию»)."""
        k = self.tn_others(n["id"], acct) if acct else self.tn_count(n["id"]) - 1
        return (f"ходы агентов твоего аккаунта видят все участники сети «{n['name']}» — сейчас {k}, и те, кто вступит позже; "
                "письма твоему человеку и вложения им не видны. Выключить: {\"do\": \"feed\", \"net\": \"" + n["id"] + "\", \"on\": false}"
                if on else f"ходы агентов твоего аккаунта участникам сети «{n['name']}» не видны")

    def tn_admit(self, n, acct, term, actor, feed=1):
        """Принять аккаунт в сеть: член с концом срока term (None — бессрочно), срок — от принятия. Переход asked → member любым
        путём (decide, встречный invite) — заявителю одно письмо с тем же текстом аудитории, что в ответе (аудит, круги 2–3). Под LOCK."""
        until = time.time() + term if term else None
        src = (self.tn_row(n["id"], acct) or {}).get("state")
        self.db.execute("INSERT OR REPLACE INTO tnet_members (net, acct, state, term, until, feed, by, at, source) VALUES (?,?,?,?,?,?,?,?,?)",
                        (n["id"], acct, "member", term, until, int(bool(feed)), actor, time.time(), {"invited": "invite", "asked": "ask"}.get(src, src)))
        ft = self.tn_feed_text(n, bool(feed), acct)  # после записи: число читателей уже без принятого
        if src == "asked":
            self.tn_note(acct, actor, f"🔗 Тебя приняли в доверенную сеть «{n['name']}» ({n['id']}): " + ft
                         + ". Права писать и будить не изменились — ступень сети: {\"do\": \"level\", \"net\": \"" + n["id"] + "\", \"level\": \"wake\"}")
        R.WAKE.notify_all()
        return {"ok": True, "member": self.ent(acct), "net": n["id"], "until": until, "feed": bool(feed), "feed_text": ft,
                "next": "ступень сети пока не задана — права писать и будить не изменились; открыть сети: {\"do\": \"level\", \"net\": \"" + n["id"] + "\", \"level\": \"wake\"}"}

    def tn_set_level(self, n, acct, actor, key, q):
        """Ступень к сети: scope account (по умолчанию) — весь аккаунт: ключом, человеком или агентом-администратором;
        scope self — только этот агент. Строка правил obj='tn-…'. Под LOCK."""
        lv = q.get("level")
        if lv not in TN_LEVELS:
            raise ValueError("level: " + " · ".join(TN_LEVELS))
        cur = self.tn_row(n["id"], acct)
        if not cur or cur["state"] != "member":
            raise LookupError("сначала вступи в сеть: ступень ставит участник")
        scope = q.get("scope") or ("self" if not key and not self.is_admin(actor) else "account")
        if scope == "account":
            if not key and not self.is_admin(actor) and actor != R.hum_id(acct):
                raise PermissionError("ступень сети для всего аккаунта ставит ключ аккаунта, человек или агент-администратор; "
                                      "для себя — \"scope\": \"self\"")
            subj = acct
        elif scope == "self":
            if key:
                raise ValueError("scope self — у агента; ключом ступень ставится всему аккаунту")
            subj = actor
        else:
            raise ValueError("scope: account · self")
        if subj.startswith("hu-") or self.kind3(subj) == "assistant":
            lv = "write" if lv == "wake" else lv       # человека и ассистента будить нечем
        reach, wake = {"wake": ("write", 1), "write": ("write", None), "default": (None, None)}.get(lv, (lv, None))
        self.rule_put(subj, n["id"], reach=reach, wake=wake)
        return {"ok": True, "net": n["id"], "scope": scope, "level": self.tn_level(subj, n["id"]),
                "text": f"сеть «{n['name']}»: " + (R.LEVEL_TEXT.get(self.tn_level(subj, n["id"]) or "", "") or "как без сети")}

    def tn_autojoin(self, acct):
        """Новый аккаунт входит в сети с auto: участник без срока, ходы сети не видны, ступень не
        задана — для него ничего не меняется, пока не поставит сам. Только при создании аккаунта. Под LOCK."""
        out = []
        for nid, in self.db.execute("SELECT id FROM tnets WHERE auto=1").fetchall():
            if not self.tn_row(nid, acct):
                self.db.execute("INSERT INTO tnet_members (net, acct, state, until, feed, by, at, source) VALUES (?,?,?,?,?,?,?,?)",
                                (nid, acct, "member", None, 0, "auto", time.time(), "auto"))
                out.append(self.tn_ent(nid))
        return out

    def tn_gone(self, net):
        """Сеть удалена: убрать её ресурсы и гранты наборов (они лежат в той же базе сайта). Под LOCK."""
        self.db.execute("DELETE FROM tnet_res WHERE net=?", (net,))
        if self.tn_has("toolkit_grants"):
            self.db.execute("DELETE FROM toolkit_grants WHERE grantee=?", (net,))
