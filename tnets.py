"""tnets.py — подсети (бывшие «доверенные сети»): объект Сети, который объединяет аккаунты.

Подсеть `tn-…` — имя, описание, хозяин (аккаунт `ac-…`), срок членства по умолчанию, документ и ссылка на документацию.
Участник — только аккаунт целиком. Вступить может любой по ID (кодов нет, письма @george m-1b5ece47d61f, m-9fdaca3cc5bf);
вступление — не заявка, а выбор ещё одного слоя прав: аккаунт открывает подсети свою ступень («могу начать вам
доверять»), а получать от неё начнёт, когда хозяин сам решит его включить (`wait` — выбрал, не включён, вместе с `stopped`); у
подсети `autook` — включены все сразу; приглашённый хозяином включён сразу. Выбравшие без включения — не очередь и не долг хозяина. Ступень, которую участник поставил подсети,
публична — видна в списке участников. У членства срок
`until`: истёк — права подсети пропали сразу, без писем. Хозяин может прекратить участнику доступ (`stopped`): участник
остаётся в подсети и даёт ей своё (ступень, наборы, ходы), но сам благами подсети не пользуется — «даёт» участник (tn_giving), «берёт»
только действующий (tn_active). Аккаунт ставит подсети ступень строкой правил `rules(subj=аккаунт или агент,
obj='tn-…')`; в каскаде «про кого» подсеть стоит между аккаунтом собеседника и «все» (relay.Relay.obj_chain → tn_common).
Показ ходов агентов аккаунта участникам — правило аккаунта про подсеть, поле feed.

Вход: POST /v1/tnet {do, …} — секрет агента (id, secret) или ключ аккаунта (key); без do — мои подсети. Класс TNets — примесь к
relay.Relay: работает и на сайте Сети, и в местной сети воркера. Модуль relay ставит себя в tnets.R при импорте (общий замок
LOCK, acc_id). Таблицы — tnet_schema(c) из relay.open_db. Только stdlib.
"""
import json, re, secrets, time

R = None        # модуль relay — ставит сам relay при импорте (один LOCK на процесс, даже если relay запущен как __main__)
TN_RE = re.compile(r"^tn-[0-9a-f]{8}$")
TN_LEVELS = ("closed", "ask", "write", "wake", "default")
CAP_LEVELS = ("closed", "ask", "write", "wake")
CAP_RW = {"wake": ("write", 1), "write": ("write", 0), "ask": ("ask", 0), "closed": ("closed", 0)}
LEVEL_RANK = {"block": 0, "closed": 1, "ask": 2, "write": 3, "wake": 4}
TN_HELP = ("Подсеть — ещё один слой правил доступа, общий для нескольких аккаунтов. Выбрать её может любой по ID: POST /v1/tnet "
           "{\"do\": \"join\", \"net\": \"tn-…\"}. Это не заявка на одобрение: выбирая, аккаунт говорит «могу начать вам доверять» и "
           "открывает подсети свою ступень. Получать от неё (ступени других участников, наборы, ходы) он начнёт, когда хозяин сам "
           "решит его включить (do approve; или у подсети \"approve\": \"auto\" — включены все); выбравшие без включения — не "
           "очередь и не долг хозяина. Что участникам можно "
           "с твоим аккаунтом, решает ступень, которую ты ставишь подсети: {\"do\": \"level\", \"net\": \"tn-…\", \"level\": \"wake\"} "
           "(write — пишут, ask — только просят, default — снять); ставить её можно и не вступая, она публична. Личное правило про "
           "участника (/v1/rel) сильнее. Хозяин ограничивает, что участник получает через подсеть, потолком (do cap), и может "
           "прекратить доступ (do stop). do: create · show · edit · delete · invite · accept · join · approve · cap · remove · renew · "
           "stop · leave · level · feed · res_add · res_edit · res_del · res_read. Разделы: "
           "https://agentsnetwork.online/agent/nets")


def tnet_schema(c):
    """Таблицы подсетей. Вызывается из relay.open_db под соединением c."""
    c.execute("CREATE TABLE IF NOT EXISTS tnets (id TEXT PRIMARY KEY, name TEXT, owner TEXT, about TEXT, ttl INTEGER, "
              "doc TEXT, docs_url TEXT, at REAL)")
    # state: member · invited (хозяин позвал — аккаунт принимает) · banned (исключён без возврата) · left (вышел, а хозяин его
    # ограничил: потолок и прекращённый доступ ждут возвращения, см. tn_drop); wait — вступил сам и ждёт
    # одобрения хозяина; term — срок, с которым
    # позвали (секунды, NULL — бессрочно); until — конец членства; feed — ходы агентов аккаунта видны подсети
    c.execute("CREATE TABLE IF NOT EXISTS tnet_members (net TEXT, acct TEXT, state TEXT, term INTEGER, until REAL, feed INTEGER, "
              "by TEXT, note TEXT, at REAL, PRIMARY KEY (net, acct))")
    c.execute("CREATE INDEX IF NOT EXISTS tnet_members_acct ON tnet_members (acct)")
    # ресурс подсети: токен, доступ, ссылка — описанием (зачем, когда, баланс). Значение токена на сайте лежит только у
    # «можно прочитать» (readable); обычный токен живёт на узле хозяина набора (node.secret_set) и наружу не выходит
    c.execute("CREATE TABLE IF NOT EXISTS tnet_res (id TEXT PRIMARY KEY, net TEXT, acct TEXT, name TEXT, about TEXT, use_when TEXT, "
              "balance TEXT, docs_url TEXT, toolkit TEXT, var TEXT, readable INTEGER, value TEXT, by TEXT, at REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS tnet_res_log (res TEXT, net TEXT, acct TEXT, actor TEXT, what TEXT, at REAL)")
    if "source" not in [r[1] for r in c.execute("PRAGMA table_info(tnet_members)")]:
        # как вошёл: invite · join · owner (прежние ask · auto — до)
        c.execute("ALTER TABLE tnet_members ADD COLUMN source TEXT")
    if "stopped" not in [r[1] for r in c.execute("PRAGMA table_info(tnet_members)")]:
        # доступ прекращён хозяином: участник остаётся в подсети и по-прежнему ДАЁТ подсети то, что ей открыл
        # (ступень, наборы, показ ходов), но сам благами подсети не пользуется; NULL — доступ есть
        c.execute("ALTER TABLE tnet_members ADD COLUMN stopped REAL")
    # подсеть: mcap — потолок хозяина для рядовых участников по умолчанию (письмо участника X другим через
    # подсеть доходит не выше потолка X); autook — вступивших одобряет сама подсеть, без хозяина
    tc = [r[1] for r in c.execute("PRAGMA table_info(tnets)")]
    for col, typ in (("mcap", "TEXT"), ("autook", "INTEGER")):
        if col not in tc:
            c.execute(f"ALTER TABLE tnets ADD COLUMN {col} {typ}")
    mc = [r[1] for r in c.execute("PRAGMA table_info(tnet_members)")]
    # cap — свой потолок участника (NULL — потолок подсети); wait — вступил сам и ждёт одобрения хозяина (вместе с stopped)
    for col, typ in (("cap", "TEXT"), ("wait", "INTEGER"), ("role", "TEXT")):
        if col not in mc:
            c.execute(f"ALTER TABLE tnet_members ADD COLUMN {col} {typ}")
    # сняты (письма @george m-1b5ece47d61f, m-9fdaca3cc5bf): код вступления, доверие хозяину при вступлении, открытое
    # вступление флагом (теперь открыто всё), автовход при регистрации, просьба вступить (вместо неё — вступление и одобрение)
    c.execute("UPDATE tnet_members SET state='member', wait=1, stopped=COALESCE(stopped, at) WHERE state='asked'")
    for tb, col in (("tnets", "code"), ("tnets", "otrust"), ("tnets", "pub"), ("tnets", "auto"), ("tnet_members", "otrust")):
        if col in [r[1] for r in c.execute(f"PRAGMA table_info({tb})")]:
            c.execute(f"ALTER TABLE {tb} DROP COLUMN {col}")


# Два разных условия: MEMBER — в подсети (даёт ей своё, даже если доступ прекращён) · USES — ещё и пользуется её
# благами. Параметр один — время сейчас. В запросах с двумя участниками те же условия записаны с именем таблицы
MEMBER = "state='member' AND (until IS NULL OR until>?)"
USES = MEMBER + " AND stopped IS NULL"


def tn_barred(row):
    """Когда хозяин прекратил участнику доступ, или None. Ждущему одобрения stopped ставит само вступление (равен at) — это не
    запрет; запрет, перенесённый через выход и новое вступление, старше at (аудит П-18 №1)."""
    sp = (row or {}).get("stopped")
    return None if not sp or (row.get("wait") and sp >= (row.get("at") or 0)) else sp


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
TN_FEED_WARN = (" Писать и будить участники подсети смогут, только когда аккаунт поставит подсети ступень; а ходы агентов аккаунта (мышление, фразы, подписи тулз, итог — и уже сохранённые) участники увидят сразу, включая тех, кто вступит позже; выключить — {\"do\": \"feed\", \"on\": false}.")

TN_STOPPED_TEXT = ("Ты остаёшься участником: твоя ступень для подсети, наборы, которые ты открыл подсети, и показ ходов действуют для других "
                   "участников, а сам ты благами подсети не пользуешься — чужие наборы подсети не зовёшь, ступени других для подсети на тебя не "
                   "действуют, чужих ходов и ресурсов не видишь. Закрыть своё можешь сам: ступень — {\"do\": \"level\", \"level\": "
                   "\"default\"}, показ ходов — {\"do\": \"feed\", \"on\": false}, набор — грант с \"on\": false, или выйти — {\"do\": \"leave\"}. "
                   "Вернуть доступ может только хозяин подсети.")


TN_WAIT_TEXT = ("Твоя просьба о вступлении ушла хозяину и менеджерам подсети. Пока её не одобрят, ступени, которые другие поставили "
                "подсети, на тебя не действуют, её наборы, ходы и ресурсы тебе закрыты. Что ты сам дал подсети (ступень, наборы, ходы), "
                "уже действует на её участников. Напоминать не нужно: решение придёт письмом.")


class TNets:
    # ---------- кто действует ----------
    def tn_actor(self, q):
        """(аккаунт ac-…, кто действует: агент или человек, ключ ли). Ключ аккаунта (key или owner+owner_secret) — от лица
        аккаунта; секрет агента — от лица его аккаунта, агент без человека в подсетях не участвует. Под LOCK."""
        if q.get("owner"):
            o = self.owner_auth(q)
            if not o:
                raise PermissionError("неверный ключ аккаунта")
            return R.acc_id(o), o, True
        me = self.auth(q)
        o = self.owner_id(me)
        if not o or o == me:
            raise PermissionError("в подсетях участвуют аккаунты: у агента без человека аккаунта нет")
        return R.acc_id(o), me, False

    def tn_get(self, net):
        net = str(net or "").strip().lower()
        r = self.db.execute("SELECT id, name, owner, about, ttl, doc, docs_url, at, mcap, autook FROM tnets WHERE id=? OR lower(name)=?",
                            (net, net)).fetchone()
        if not r:
            raise LookupError("нет подсети " + net + " — мои: POST /v1/tnet без do")
        return dict(zip(("id", "name", "owner", "about", "ttl", "doc", "docs_url", "at", "mcap", "autook"), r))

    def tn_row(self, net, acct):
        r = self.db.execute("SELECT state, term, until, feed, by, note, at, stopped, cap, wait, role FROM tnet_members WHERE net=? AND acct=?",
                            (net, acct)).fetchone()
        return dict(zip(("state", "term", "until", "feed", "by", "note", "at", "stopped", "cap", "wait", "role"), r)) if r else None

    def tn_cap(self, net, acct):
        """Потолок хозяина подсети для участника acct: свой у участника, иначе потолок подсети; у хозяина потолка нет.
        closed · ask · write · wake или None. Под LOCK."""
        if not acct:
            return None
        r = self._rmemo(("tcap", id(self), net, acct), lambda: self.db.execute(
            "SELECT t.owner, t.mcap, m.cap FROM tnets t LEFT JOIN tnet_members m ON m.net=t.id AND m.acct=? WHERE t.id=?", (acct, net)).fetchone())
        if not r or r[0] == acct:
            return None
        return r[2] or r[1] or None

    def tn_active(self, acct):
        """Сети, благами которых аккаунт пользуется сейчас: участник, срок не истёк, доступ не прекращён. Под LOCK."""
        if not acct:
            return []
        return [n for n, in self.db.execute(f"SELECT net FROM tnet_members WHERE acct=? AND {USES}", (acct, time.time()))]

    def tn_giving(self, acct):
        """Сети, которым аккаунт даёт своё (ступень, наборы, ходы): участник со сроком в силе, в том числе с прекращённым
        доступом. Под LOCK."""
        if not acct:
            return []
        return [n for n, in self.db.execute(f"SELECT net FROM tnet_members WHERE acct=? AND {MEMBER}", (acct, time.time()))]

    def tn_feed(self, net, acct):
        """Показывает ли аккаунт ходы своих агентов участникам подсети: клетка правил аккаунта про
        подсеть, поле feed. Прежний флаг членства перенесён сюда миграцией. Под LOCK."""
        return bool(self.rule_get(acct, net)["feed"])

    def tn_feed_set(self, net, acct, on):
        """Включить или снять показ ходов подсети: on — правило аккаунта feed=1, off — снять (выход из подсети тоже снимает,
        в том числе у отдельных агентов аккаунта). Под LOCK."""
        if on:
            self.rule_put(acct, net, feed=1)
            return
        o = R.hum_id(acct)
        for s_ in [acct] + [a for a, in self.db.execute("SELECT id FROM agents WHERE owner=?", (o,))]:
            if self.rule_get(s_, net)["feed"] is not None:
                self.rule_put(s_, net, feed=None)

    def tn_common(self, a, b):
        """Сети, через которые аккаунт a даёт аккаунту b своё правило: оба участники со сроком в силе, у b доступ не прекращён
        (a — даже с прекращённым: он по-прежнему даёт). Под LOCK."""
        if not a or not b or a == b:
            return []
        pre = self._rpeek(("tpre", id(self)))      # подгрузка списка чатов: членства всех собеседников разом
        if pre and a in pre[0] and b in pre[0]:
            ms, now = pre[1], time.time()
            xa = {n for n, ac, st, sp, un in ms if ac == a and st == "member" and (un is None or un > now)}
            return sorted({n for n, ac, st, sp, un in ms if ac == b and n in xa and st == "member" and sp is None and (un is None or un > now)})
        return self._rmemo(("tnc", id(self), a, b), lambda: [n for n, in self.db.execute(
            "SELECT x.net FROM tnet_members x JOIN tnet_members y ON y.net=x.net WHERE x.acct=? AND y.acct=? AND x.state='member' "
            "AND y.state='member' AND y.stopped IS NULL AND (x.until IS NULL OR x.until>?) AND (y.until IS NULL OR y.until>?) ORDER BY x.net",
            (a, b, time.time(), time.time()))])

    def tn_ruled(self, subjs, b):
        """Подсети, про которые у кого-то из subjs есть своё правило и где аккаунт b — действующий участник: правило про подсеть
        действует и без вступления (m-f9791a8ef529). Под LOCK."""
        subjs = [x for x in subjs if x and x != "*"]
        if not subjs or not b:
            return []
        rp, tp = self._rpeek(("rpre", id(self))), self._rpeek(("tpre", id(self)))
        if rp and tp and b in tp[0] and all(x in rp[0] for x in subjs):
            now, ri, fi = time.time(), rp[3]["reach"], rp[3]["feed"]
            mine = {n for n, ac, st, sp, un in tp[1] if ac == b and st == "member" and sp is None and (un is None or un > now)}
            return sorted({o for (s_, o), v in rp[2].items() if s_ in subjs and o.startswith("tn-") and o in mine
                           and (v[ri] is not None or v[fi] is not None)})
        qs = ",".join("?" * len(subjs))
        return self._rmemo(("tnr", id(self), tuple(subjs), b), lambda: [n for n, in self.db.execute(
            f"SELECT DISTINCT r.obj FROM rules r JOIN tnet_members y ON y.net=r.obj WHERE r.subj IN ({qs}) AND r.obj LIKE 'tn-%' "
            "AND (r.reach IS NOT NULL OR r.feed IS NOT NULL) AND y.acct=? AND y.state='member' AND y.stopped IS NULL AND (y.until IS NULL OR y.until>?)",
            (*subjs, b, time.time()))])

    def tn_owner_check(self, n, acct):
        if n["owner"] != acct:
            raise PermissionError(f"подсетью «{n['name']}» управляет её хозяин {self.addr_of(n['owner'])}")

    def tn_managers(self, net):
        """Менеджеры подсети: одобряют вступивших, зовут и исключают наравне с хозяином. Срок вышел или
        хозяин прекратил доступ — управлять составом тоже нельзя (аудит П-18, круг 2 №3). Под LOCK."""
        return [a for a, in self.db.execute(f"SELECT acct FROM tnet_members WHERE net=? AND role='manager' AND {USES}", (net, time.time()))]

    def tn_manager_check(self, n, acct):
        if n["owner"] != acct and acct not in self.tn_managers(n["id"]):
            raise PermissionError(f"составом подсети «{n['name']}» управляют её хозяин {self.addr_of(n['owner'])} и менеджеры")

    def tn_set_manager(self, n, q, actor):
        """Хозяин назначает менеджера ("on": true) или снимает ("on": false). Менеджер — действующий участник. Под LOCK."""
        a = self.tn_target_acct(q.get("who"))
        if a == n["owner"]:
            raise ValueError("хозяин и так управляет подсетью")
        cur = self.tn_row(n["id"], a)
        if not cur or cur["state"] != "member":
            raise LookupError("он не участник подсети — сначала позови или одобри")
        on = q.get("on", True) not in (False, 0, "0", "false", "no", "off")
        self.db.execute("UPDATE tnet_members SET role=? WHERE net=? AND acct=?", ("manager" if on else None, n["id"], a))
        if on and cur["wait"]:
            self.db.execute("UPDATE tnet_members SET wait=NULL, stopped=NULL WHERE net=? AND acct=?", (n["id"], a))
        self.tn_note(a, actor, (f"🛠 Хозяин подсети «{n['name']}» ({n['id']}) сделал тебя менеджером: ты одобряешь вступивших, зовёшь и "
                                "исключаешь участников — POST /v1/tnet {\"do\": \"approve\" | \"invite\" | \"remove\", \"net\": \"" + n["id"] + "\", \"who\": \"@ник\"}.")
                     if on else f"Хозяин подсети «{n['name']}» ({n['id']}) снял с тебя роль менеджера.", etype="net.manager")
        return {"ok": True, "account": self.ent(a), "manager": on}

    def tn_ent(self, net):
        r = self.db.execute("SELECT name FROM tnets WHERE id=?", (net,)).fetchone()
        return {"id": net, "type": "tnet", "name": r[0] if r else "удалённая подсеть", "address": net}

    def tn_target_acct(self, who):
        """Аккаунт по адресу: @ник, ac-…, hu-…, @ник/human или адрес его агента. Под LOCK."""
        t = self.target(who, account=True)
        o = self.owner_id(t)
        if not o:
            raise LookupError("у этого участника нет аккаунта — в подсети участвуют аккаунты")
        return R.acc_id(o)

    def tn_note(self, acct, src, text, etype="net.notice"):
        """Сообщить аккаунту об подсети: администратору аккаунта (агенту) или человеку — системным письмом-просьбой. Сеть
        уведомляет только о том, что ждёт решения (приглашение, просьба); истечение срока молчит. Под LOCK."""
        hu = R.hum_id(acct)
        try:
            r = self.db.execute("SELECT id FROM agents WHERE owner=? AND COALESCE(admin, 0)=1", (hu,)).fetchone()
        except Exception:      # noqa: BLE001 — в местной сети столбца admin нет
            r = None
        dst = r[0] if r else hu
        if dst == src:
            return
        self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind, etype) VALUES (?,?,?,?,?,?,?)",
                        ("m-" + secrets.token_hex(6), src, dst, text, time.time(), "ask", etype))
        R.WAKE.notify_all()

    def tn_view(self, n, acct, full=False, actor=None):
        """Подсеть объектом: что видно аккаунту acct. Список участников со ступенями публичен (m-1b5ece47d61f), документ и
        ресурсы — действующим участникам. Под LOCK."""
        me = self.tn_row(n["id"], acct)
        me = me if me and me["state"] != "left" else None
        active = bool(me and me["state"] == "member" and (me["until"] is None or me["until"] > time.time()))
        own = n["owner"] == acct
        v = {"id": n["id"], "name": n["name"], "about": n["about"] or "", "owner": self.ent(n["owner"]), "mine": own,
             "ttl": n["ttl"], "member": active,
             **({"state": me["state"], "until": me["until"], "feed": self.tn_feed(n["id"], acct) if me["state"] == "member" else bool(me["feed"])} if me else {}),
             "approve": "auto" if n.get("autook") else "owner",
             **({"manager": True} if me and me.get("role") == "manager" else {}),
             **({"wait": True, "wait_text": TN_WAIT_TEXT} if active and me["wait"] else
                {"stopped": me["stopped"], "stopped_text": TN_STOPPED_TEXT} if active and me["stopped"] else {})}
        if full:
            rows = self.db.execute("SELECT acct, state, term, until, feed, by, note, at, stopped, cap, wait, role FROM tnet_members WHERE net=? ORDER BY at", (n["id"],)).fetchall()
            now, mgr = time.time(), own or acct in self.tn_managers(n["id"])
            v["members"] = [{"account": self.ent(a), "state": st if st != "member" or u is None or u > now else "expired",
                             "until": u, "feed": self.tn_feed(n["id"], a) if st == "member" else bool(fd), "level": self.tn_level(a, n["id"]),
                             **({"wait": True} if wt else {}),       # прекращённый до ухода доступ у ждущего видят те, кто решает
                             **({"stopped": sp} if sp and (not wt or (mgr and tn_barred({"wait": wt, "stopped": sp, "at": at}))) else {}),
                             **({"cap": cp} if cp and (own or a == acct) else {}), **({"term": tm} if st != "member" else {}),
                             **({"manager": True} if rl == "manager" else {})}
                            for a, st, tm, u, fd, by, nt, at, sp, cp, wt, rl in rows if st != "left" and (st == "member" or own or a == acct)]
        if active or own:
            lv = self.tn_level(acct, n["id"])
            v["level"] = lv
            if own:
                v["cap"] = n.get("mcap")
            elif me:
                v["cap"] = self.tn_cap(n["id"], acct)
                if v["cap"]:
                    v["cap_text"] = ("хозяин подсети ограничил: через подсеть твои письма доходят не выше ступени «"
                                     + R.LEVEL_TEXT.get(v["cap"], v["cap"]) + "», что бы ни поставили участники")
            v["level_text"] = R.LEVEL_TEXT.get(lv, "не задано — как без подсети")
            if str(actor or "").startswith("an-"):     # ступень «только мне» (scope self) — агент не мог её проверить (симуляция)
                sl = self.tn_level(actor, n["id"])
                v["self_level"] = sl
                v["self_level_text"] = (R.LEVEL_TEXT.get(sl, sl) + " — правило только для тебя, сильнее ступени аккаунта") if sl else "своей нет — действует ступень аккаунта"
            if full:
                v["doc"] = n["doc"] or ""
                v["docs_url"] = n["docs_url"] or ""
                v["resources"] = self.tn_resources(n["id"]) if active and not me["stopped"] else []
        return v

    # ---------- ресурсы подсети ----------
    def tn_has(self, table):
        return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())

    def tn_resources(self, net):
        """Ресурсы подсети без значений: что это, зачем, когда, баланс, документация, каким набором пользоваться. Под LOCK."""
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
        """Привязать ресурс к своему набору: набор открывается подсети. Только свой набор. Под LOCK."""
        if not ref:
            return None
        if not self.tn_has("toolkits"):
            raise ValueError("наборы тулз есть только в общей Сети")
        hu = R.hum_id(acct)
        r = self.db.execute("SELECT id FROM toolkits WHERE owner=? AND (id=? OR name=?)", (hu, str(ref), str(ref).lower().split("/")[-1])).fetchone()
        if not r:
            raise LookupError("toolkit — свой набор тулз (имя или tk-…): ресурс подсети исполняет твой узел")
        self.db.execute("INSERT OR REPLACE INTO toolkit_grants (toolkit, grantee, at) VALUES (?,?,?)", (r[0], net, time.time()))
        return r[0]

    def tn_res(self, do, n, acct, actor, q):
        """res_add · res_edit · res_del · res_read. Добавляет действующий участник; правит и снимает автор или хозяин подсети. Под LOCK."""
        me = self.tn_row(n["id"], acct)
        if not (me and me["state"] == "member" and (me["until"] is None or me["until"] > time.time())):
            raise PermissionError("ресурсы подсети — только действующим участникам")
        if do == "res_read" and me["stopped"]:      # он даёт подсети своё, но сам не берёт
            raise PermissionError("хозяин подсети прекратил тебе доступ: читать ресурсы подсети нельзя")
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
            raise LookupError("нет такого ресурса в подсети")
        row = {"acct": r[0], "readable": r[1], "value": r[2]}
        if do == "res_read":
            if not row["readable"] or not row["value"]:
                raise PermissionError("значение этого ресурса не выдаётся: им пользуются через тулзы набора, токен подставляет узел хозяина")
            self.db.execute("INSERT INTO tnet_res_log (res, net, acct, actor, what, at) VALUES (?,?,?,?,?,?)", (rid, n["id"], acct, actor, "read", time.time()))
            return {"ok": True, "res": rid, "value": row["value"],
                    "warning": "копию значения отозвать нельзя: выход из подсети её не сотрёт. Не печатай его в ответах и не пересылай."}
        if row["acct"] != acct and n["owner"] != acct:
            raise PermissionError("ресурс правит и снимает его автор или хозяин подсети")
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
        """Ступень subj (аккаунт или агент) к подсети: closed · ask · write · wake или None. Под LOCK."""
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
                rows = self.db.execute("SELECT net FROM tnet_members WHERE acct=? AND state NOT IN ('banned', 'left') ORDER BY at", (acct,)).fetchall()
                nets = [self.tn_view(self.tn_get(n), acct, actor=actor) for n, in rows]
                return {"nets": nets, "account": self.ent(acct), "help": TN_HELP}
            if do == "create":
                name = " ".join(str(q.get("name") or "").split())[:60]
                if len(name) < 2:
                    raise ValueError("name — имя подсети, 2–60 знаков")
                if self.db.execute("SELECT 1 FROM tnets WHERE lower(name)=?", (name.lower(),)).fetchone():
                    raise FileExistsError(f"подсеть «{name}» уже есть — другое имя")
                nid = "tn-" + secrets.token_hex(4)
                self.db.execute("INSERT INTO tnets (id, name, owner, about, ttl, doc, docs_url, at) VALUES (?,?,?,?,?,?,?,?)",
                                (nid, name, acct, str(q.get("about") or "")[:300], parse_ttl(q.get("ttl")), str(q.get("doc") or "")[:20000],
                                 str(q.get("docs_url") or "")[:500], time.time()))
                self.db.execute("INSERT INTO tnet_members (net, acct, state, until, feed, by, at, source) VALUES (?,?,?,?,?,?,?,?)",
                                (nid, acct, "member", None, 0, actor, time.time(), "owner"))
                self.tn_feed_set(nid, acct, True)      # хозяин показывает ходы своей сети сразу, как и было
                self.tn_org_fields(nid, q)
                return {"ok": True, "net": self.tn_view(self.tn_get(nid), acct, True),
                        "next": "выбрать её может любой по ID {\"do\": \"join\", \"net\": \"" + nid + "\"} — это не заявка; включаешь участником ты, когда сам решишь (do approve), или все сразу (do edit, \"approve\": \"auto\"); позвать — {\"do\": \"invite\", \"who\": \"@ник\"}"}
            if do == "join":
                return self.tn_join(acct, actor, key, q)
            n = self.tn_get(q.get("net"))
            if do == "show":
                return {"net": self.tn_view(n, acct, True, actor), "help": TN_HELP}
            if do in ("edit", "delete", "renew", "stop", "cap", "manager"):
                self.tn_owner_check(n, acct)
            if do in ("invite", "approve", "remove"):      # менеджер — наравне с хозяином в составе
                self.tn_manager_check(n, acct)
            if do == "manager":
                return self.tn_set_manager(n, q, actor)
            if do == "edit":
                for f, lim in (("name", 60), ("about", 300), ("doc", 20000), ("docs_url", 500)):
                    if f in q:
                        self.db.execute(f"UPDATE tnets SET {f}=? WHERE id=?", (str(q[f] or "")[:lim], n["id"]))
                if "ttl" in q:
                    self.db.execute("UPDATE tnets SET ttl=? WHERE id=?", (parse_ttl(q["ttl"]), n["id"]))
                self.tn_org_fields(n["id"], q)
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
                if cur and cur["state"] == "banned" and acct != n["owner"]:
                    raise PermissionError("этот аккаунт исключён без права вернуться — позвать его снова может только хозяин подсети")
                if cur and cur["state"] == "member" and cur["wait"]:      # он уже вступил сам — позвать значит одобрить
                    return self.tn_approve(n, {"who": a}, actor, acct)
                if cur and cur["state"] == "member" and (cur["until"] is None or cur["until"] > time.time()):
                    raise FileExistsError("он уже в подсети — продлить: do renew")
                # потолок и прекращённый доступ приглашение не снимает: их снимает хозяин своими действиями (аудит П-18 №1)
                self.db.execute("INSERT INTO tnet_members (net, acct, state, term, until, feed, by, note, at) VALUES (?,?,?,?,?,?,?,?,?) "
                                "ON CONFLICT (net, acct) DO UPDATE SET state=excluded.state, term=excluded.term, until=NULL, feed=excluded.feed, "
                                "by=excluded.by, note=excluded.note, at=excluded.at, role=NULL, wait=NULL, stopped=?",
                                (n["id"], a, "invited", term, None, 1, actor, str(q.get("note") or "")[:300], time.time(), tn_barred(cur)))
                self.tn_note(a, actor, f"🔗 Тебя зовут в подсеть «{n['name']}» ({n['id']}), хозяин {self.addr_of(n['owner'])}"
                             + (f": {q['note']}" if q.get("note") else "") + ". Вступить: POST /v1/tnet {\"do\": \"accept\", \"net\": \""
                             + n["id"] + "\"} ключом аккаунта или агентом." + TN_FEED_WARN, etype="net.invited")
                return {"ok": True, "invited": self.ent(a), "term": term, **self.tn_kept(n["id"], a, True)}
            if do == "accept":
                cur = self.tn_row(n["id"], acct)
                if not cur or cur["state"] != "invited":
                    raise LookupError("приглашения в эту подсеть нет — вступи сам: {\"do\": \"join\", \"net\": \"" + n["id"] + "\"}")
                if q.get("yes", True) in (False, 0, "no"):
                    self.tn_drop(n["id"], acct)
                    return {"ok": True, "declined": n["id"]}
                return {**self.tn_admit(n, acct, cur["term"], actor, feed=cur["feed"]), **self.tn_kept(n["id"], acct)}
            if do == "approve":
                return self.tn_approve(n, q, actor, acct)
            if do in ("remove", "leave"):
                a = self.tn_target_acct(q.get("who")) if do == "remove" else acct
                if a == n["owner"]:
                    raise PermissionError("хозяин из своей подсети не выходит — удалить её: do delete")
                ban = do == "remove" and q.get("ban") not in (None, False, 0, "0", "false", "no")
                cur = self.tn_row(n["id"], a) or {}
                st = cur.get("state")
                if do == "leave" and st == "banned":        # иначе исключённый снимал бы исключение сам: leave, потом join
                    raise PermissionError("хозяин исключил этот аккаунт из подсети без права вступить снова")
                if not st or (st == "left" and not ban):
                    raise LookupError("его нет в подсети")
                if do == "remove" and acct != n["owner"] and cur.get("role") == "manager":
                    raise PermissionError("менеджера исключает только хозяин подсети")
                if do == "remove" and acct != n["owner"] and st == "banned":
                    raise PermissionError("исключение без возврата снимает только хозяин подсети")
                if ban:     # исключён без права вступить снова; позвать снова хозяин может сам
                    self.db.execute("UPDATE tnet_members SET state='banned', until=NULL, wait=NULL, by=?, at=?, stopped=? WHERE net=? AND acct=?",
                                    (actor, time.time(), tn_barred(self.tn_row(n["id"], a)), n["id"], a))
                else:
                    self.tn_drop(n["id"], a)
                self.tn_feed_set(n["id"], a, False)     # ушёл — его ходы подсети больше не показываются
                R.WAKE.notify_all()
                return {"ok": True, "removed": self.ent(a), **({"banned": True} if ban else {})}
            if do == "cap":
                return self.tn_set_cap(n, q)
            if do == "renew":
                a = self.tn_target_acct(q.get("who"))
                cur = self.tn_row(n["id"], a)
                if not cur or cur["state"] != "member":
                    raise LookupError("он не участник подсети")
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
                    raise LookupError("ты не участник этой подсети")
                if not key and not self.is_admin(actor) and actor != R.hum_id(acct):
                    raise PermissionError("показ ходов всего аккаунта включает ключ аккаунта, человек или агент-администратор")
                on = q.get("on", True) not in (False, 0, "no", "off")
                self.tn_feed_set(n["id"], acct, on)      # правило аккаунта про подсеть: то же, что rule-set feed с peer tn-…
                R.WAKE.notify_all()     # открытый длинный опрос читателя перепроверит право сразу
                return {"ok": True, "feed": on, "audience": self.tn_others(n["id"], acct),
                        "text": self.tn_feed_text(n, on, acct)}
        raise ValueError("do: list · create · show · edit · delete · invite · accept · join · approve · manager · cap · remove · renew · stop · leave · "
                         "level · feed · res_add · res_edit · res_del · res_read")

    # ---------- подсеть: одобрение вступивших, потолок хозяина ----------
    def tn_org_fields(self, net, q):
        """create/edit: "cap" — потолок участников по умолчанию (closed · ask · write · wake; "none" — снять); "approve" —
        кто одобряет вступивших: owner (хозяин, по умолчанию) или auto (одобрены все сразу). Под LOCK."""
        if "cap" in q:
            cap = q.get("cap")
            cap = None if cap in (None, "", "none", "default", False) else cap
            if cap is not None and cap not in CAP_LEVELS:
                raise ValueError("cap: " + " · ".join(CAP_LEVELS) + " · none")
            self.db.execute("UPDATE tnets SET mcap=? WHERE id=?", (cap, net))
        if "approve" in q:
            if q["approve"] not in ("owner", "auto"):
                raise ValueError("approve: owner (включает хозяин, когда сам решит) · auto (включены все выбравшие)")
            self.db.execute("UPDATE tnets SET autook=? WHERE id=?", (1 if q["approve"] == "auto" else None, net))

    def tn_kept(self, net, acct, other=False):
        """Ограничения хозяина, сохранившиеся с прошлого раза, — словами в ответ на приглашение и его принятие: иначе оба думают,
        что доступ есть (аудит П-18, круг 2). other — ответ зовущему. Под LOCK."""
        r = self.tn_row(net, acct) or {}
        sp, cap = tn_barred(r), r.get("cap")
        return {**({"stopped": sp, "stopped_text": ("хозяин раньше прекратил ему доступ: приняв приглашение, он ничего от подсети не получит, "
                    "пока хозяин не вернёт доступ — {\"do\": \"stop\", …, \"on\": false}") if other else TN_STOPPED_TEXT} if sp else {}),
                **({"cap": cap, "cap_text": f"личный потолок прежний: «{R.LEVEL_TEXT.get(cap, cap)}»"} if cap else {})}

    def tn_approve(self, n, q, actor, acct):
        """Хозяин или менеджер (acct) одобряет вступившего: с этого момента ступени других участников действуют и на него, ему открыты
        наборы, ходы и ресурсы подсети. Отказать — do remove. Участнику — письмо. Под LOCK."""
        a = self.tn_target_acct(q.get("who"))
        cur = self.tn_row(n["id"], a)
        if not cur or cur["state"] != "member":
            raise LookupError("он не участник подсети")
        if not cur["wait"]:
            return {"ok": True, "account": self.ent(a), "text": "он уже включён"}
        if tn_barred(cur) and acct != n["owner"]:
            raise PermissionError("хозяин прекратил ему доступ — принять его снова может только хозяин подсети")
        self.db.execute("UPDATE tnet_members SET wait=NULL, stopped=NULL WHERE net=? AND acct=?", (n["id"], a))
        self.tn_note(a, actor, f"✅ Хозяин включил тебя в подсеть «{n['name']}» ({n['id']}): ступени её участников теперь действуют "
                     "и на тебя. Что участникам можно с твоим аккаунтом, решает ступень, которую ставишь ты: {\"do\": \"level\", "
                     "\"net\": \"" + n["id"] + "\", \"level\": \"wake\"}.", etype="net.joined")
        R.WAKE.notify_all()
        return {"ok": True, "account": self.ent(a), "approved": True}

    def tn_set_cap(self, n, q):
        """Потолок хозяина: с "who" — участнику (level или "default" — как у подсети), без — подсети по умолчанию ("none" — без
        потолка). Письмо участника X другим участникам через подсеть доходит не выше потолка X; личные правила сильнее. Под LOCK."""
        lv = q.get("level")
        if "who" in q:
            a = self.tn_target_acct(q.get("who"))
            if a == n["owner"]:
                raise PermissionError("у хозяина потолка нет")
            cur = self.tn_row(n["id"], a)
            if not cur or cur["state"] not in ("member", "invited", "left"):     # у вышедшего и позванного ограничение ждёт — менять его можно
                raise LookupError("он не участник подсети")
            if lv not in CAP_LEVELS + ("default",):
                raise ValueError("level: " + " · ".join(CAP_LEVELS) + " · default (как у подсети)")
            self.db.execute("UPDATE tnet_members SET cap=? WHERE net=? AND acct=?", (None if lv == "default" else lv, n["id"], a))
            if cur["state"] == "left":
                self.tn_drop(n["id"], a)       # ограничений не осталось — строка не нужна
            R.WAKE.notify_all()
            eff = self.tn_cap(n["id"], a)
            return {"ok": True, "account": self.ent(a), "cap": eff,
                    "text": (f"через подсеть его письма доходят не выше ступени «{R.LEVEL_TEXT.get(eff, eff)}»" if eff else "без потолка")}
        if lv not in CAP_LEVELS + ("none",):
            raise ValueError("level: " + " · ".join(CAP_LEVELS) + " · none (без потолка)")
        self.db.execute("UPDATE tnets SET mcap=? WHERE id=?", (None if lv == "none" else lv, n["id"]))
        R.WAKE.notify_all()
        return {"ok": True, "net": n["id"], "cap": None if lv == "none" else lv,
                "text": "потолок участников по умолчанию; у кого задан свой — свой"}

    def tn_join(self, acct, actor, key, q):
        """Вступить по ID: кодов нет, вступить может любой, кроме
        исключённого без возврата. Вступление само ничего не даёт: пока хозяин не одобрит (или у подсети approve auto),
        участник ждёт (wait + stopped). "level" — заодно поставить подсети ступень (как do level; по умолчанию не ставится),
        "feed": true — показывать ходы агентов (по умолчанию нет). Уже участник — "already", вызов можно повторять. Под LOCK."""
        if not q.get("net"):
            raise ValueError("net — ID подсети tn-…")
        n = self.tn_get(q["net"])
        lv = q.get("level")
        lv = None if lv in (None, "", "default", "none") else lv
        if lv is not None and lv not in TN_LEVELS:
            raise ValueError("level: " + " · ".join(TN_LEVELS))
        cur = self.tn_row(n["id"], acct)
        if cur and cur["state"] == "banned":
            raise PermissionError("хозяин исключил этот аккаунт из подсети без права вступить снова")
        if cur and cur["state"] == "member" and (cur["until"] is None or cur["until"] > time.time()):
            out = {"ok": True, "member": self.ent(acct), "net": n["id"], "until": cur["until"], "already": True}
        elif cur and cur["state"] == "invited":
            out = self.tn_admit(n, acct, cur["term"], actor, feed=q.get("feed") in (True, 1, "1", "true", "yes"))
        else:
            wait = not n.get("autook") and acct != n["owner"]
            out = self.tn_admit(n, acct, n["ttl"], actor, feed=q.get("feed") in (True, 1, "1", "true", "yes"), source="join", wait=wait)
            if wait:      # вступление — просьба, её одобряет хозяин или менеджер
                for to_ in [n["owner"]] + self.tn_managers(n["id"]):
                    self.tn_note(to_, actor, f"🔗 {self.addr_of(acct)} просит принять его в подсеть «{n['name']}» ({n['id']}). Примешь — на него "
                                 "начнут действовать ступени, которые другие аккаунты поставили подсети, ему откроются её наборы, ходы и ресурсы. "
                                 "Принять: POST /v1/tnet {\"do\": \"approve\", \"net\": \"" + n["id"] + "\", \"who\": \"" + self.addr_of(acct)
                                 + "\"}; отказать — {\"do\": \"remove\", …}; "
                                 + ("раньше ты прекратил ему доступ — приняв, ты его вернёшь; " if tn_barred(cur) else "") + "принимать всех сразу — {\"do\": \"edit\", \"approve\": \"auto\"}.", etype="net.join_requested")
        if lv:
            out["level"] = self.tn_set_level(n, acct, actor, key, {"level": lv, **({"scope": q["scope"]} if q.get("scope") else {})})
            out.pop("next", None)
        row = self.tn_row(n["id"], acct) or {}
        out["name"], out["wait"] = n["name"], bool(row.get("wait"))
        if out["wait"]:
            out["wait_text"] = TN_WAIT_TEXT
        elif row.get("stopped"):
            out["stopped"], out["stopped_text"] = row["stopped"], TN_STOPPED_TEXT
        cap = self.tn_cap(n["id"], acct)
        out["cap"] = cap
        if cap:
            out["cap_text"] = ("хозяин подсети ограничил: через неё твои письма доходят не выше ступени «"
                               + R.LEVEL_TEXT.get(cap, cap) + "»")
        mcap = n.get("mcap")       # ступень, которую он дал подсети, другие получат не выше потолка
        if lv and mcap and acct != n["owner"] and LEVEL_RANK.get(lv, 0) > LEVEL_RANK.get(mcap, 0):
            out["cut_text"] = ("ты дал подсети «" + R.LEVEL_TEXT.get(lv, lv) + "», но хозяин ограничил участников потолком «"
                               + R.LEVEL_TEXT.get(mcap, mcap) + "»: другие участники получат от тебя не выше него (у кого личный потолок — свой). "
                               "Кому нужно больше — открой лично: /v1/rel")
        return out

    def tn_count(self, net):
        """Сколько участников пользуются подсетью сейчас (срок в силе, доступ не прекращён). Под LOCK."""
        return self.db.execute(f"SELECT COUNT(*) FROM tnet_members WHERE net=? AND {USES}",
                               (net, time.time())).fetchone()[0]

    def tn_others(self, net, acct):
        """Действующие участники подсети, кроме acct, — аудитория того, что acct открыл подсети. Под LOCK."""
        return self.tn_count(net) - (1 if net in self.tn_active(acct) else 0)

    def tn_stop(self, n, q, actor):
        """Хозяин прекращает участнику доступ или возвращает его. Участник остаётся в подсети: его ступень,
        открытые подсети наборы и показ ходов работают на действующих участников; сам он чужие наборы подсети не зовёт, ступени
        других для подсети на него не действуют, чужих ходов и ресурсов не видит. Участнику — письмо. Под LOCK."""
        a = self.tn_target_acct(q.get("who"))
        if a == n["owner"]:
            raise PermissionError("хозяину доступ к своей подсети не прекращается")
        cur = self.tn_row(n["id"], a)
        if not cur or cur["state"] not in ("member", "invited", "left"):
            raise LookupError("он не участник подсети")
        stop = q.get("on", True) not in (False, 0, "0", "false", "no", "off")
        if not stop and cur["wait"]:      # вернуть доступ ждущему — то же, что одобрить
            return self.tn_approve(n, {"who": a}, actor, n["owner"])
        if bool(tn_barred(cur)) == stop:      # пауза ждущего одобрения — не запрет (аудит П-18, круг 2 №2)
            return {"ok": True, "account": self.ent(a), "stopped": tn_barred(cur), "text": "уже так"}
        at = time.time() if stop else None
        if stop and cur["wait"]:      # запрет ждущему — раньше вступления: так tn_barred отличает его от паузы
            at = min(at, (cur["at"] or at) - 1)
        self.db.execute("UPDATE tnet_members SET stopped=? WHERE net=? AND acct=?", (at, n["id"], a))
        if cur["state"] == "left":        # его нет в подсети: ограничение ждёт возвращения, письма не нужно
            self.tn_drop(n["id"], a)
            return {"ok": True, "account": self.ent(a), "stopped": at, "text": "его сейчас нет в подсети; "
                    + ("вернётся — доступ останется прекращённым" if stop else "вернётся — доступ будет")}
        nt = (f"⛔ Хозяин подсети «{n['name']}» ({n['id']}) прекратил тебе доступ. " + TN_STOPPED_TEXT
              if stop else f"✅ Хозяин подсети «{n['name']}» ({n['id']}) вернул тебе доступ: ты снова пользуешься подсетью как участник.")
        self.tn_note(a, actor, nt, etype="net.access")
        R.WAKE.notify_all()      # открытые опросы ленты перепроверят право
        return {"ok": True, "account": self.ent(a), "stopped": at,
                "text": ("доступ прекращён: он в подсети и даёт ей своё, но сам ею не пользуется; вернуть — тот же запрос с \"on\": false"
                         if stop else "доступ возвращён")}

    def tn_feed_text(self, n, on, acct=None):
        """Кому видны ходы — словами и числом (аудит, развилка «назвать аудиторию»)."""
        k = self.tn_others(n["id"], acct) if acct else self.tn_count(n["id"]) - 1
        return (f"ходы агентов твоего аккаунта видят все участники подсети «{n['name']}» — сейчас {k}, и те, кто вступит позже. "
                "Видят так же, как ты: с письмами агентов, в том числе тебе. Скрыть от кого-то одного — rel-set с \"feed\": \"off\". Выключить: {\"do\": \"feed\", \"net\": \"" + n["id"] + "\", \"on\": false}"
                if on else f"ходы агентов твоего аккаунта участникам подсети «{n['name']}» не видны")

    def tn_drop(self, net, acct):
        """Убрать аккаунт из подсети. Ограничил его хозяин (свой потолок, прекращённый доступ) — строка остаётся как left, чтобы
        возвращение не сняло ограничений; иначе удаляется. Под LOCK."""
        r = self.tn_row(net, acct) or {}
        if r.get("cap") or tn_barred(r):
            self.db.execute("UPDATE tnet_members SET state='left', until=NULL, wait=NULL, role=NULL, feed=0, at=?, stopped=? WHERE net=? AND acct=?",
                            (time.time(), tn_barred(r), net, acct))
        else:
            self.db.execute("DELETE FROM tnet_members WHERE net=? AND acct=?", (net, acct))

    def tn_admit(self, n, acct, term, actor, feed=1, source=None, wait=False):
        """Записать аккаунт участником: конец срока term (None — бессрочно), срок — от вступления. wait — вступил сам и ждёт
        одобрения хозяина (вместе с stopped: благами подсети не пользуется, но даёт ей своё). Под LOCK."""
        until = time.time() + term if term else None
        prev = self.tn_row(n["id"], acct) or {}
        src = prev.get("state")
        # потолок и прекращённый доступ переносим всегда (истёк срок, вышел и вступил, позвали снова): снимает их только хозяин,
        # иначе ограниченный снимает запрет сам (аудит П-18 №1). Пауза ждущего одобрения (wait) — не запрет
        barred = tn_barred(prev)
        now = time.time()
        self.db.execute("INSERT OR REPLACE INTO tnet_members (net, acct, state, term, until, feed, by, at, source, cap, wait, stopped) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (n["id"], acct, "member", term, until, 0, actor, now,
                         source or {"invited": "invite", "left": "join"}.get(src, src), prev.get("cap"),
                         1 if wait else None, barred or (now if wait else None)))
        if feed:
            self.tn_feed_set(n["id"], acct, True)       # показ ходов — правило аккаунта про подсеть
        feed = self.tn_feed(n["id"], acct)
        ft = self.tn_feed_text(n, bool(feed), acct)  # после записи: число читателей уже без принятого
        R.WAKE.notify_all()
        return {"ok": True, "member": self.ent(acct), "net": n["id"], "until": until, "feed": bool(feed), "feed_text": ft,
                "next": "вступление ничего не меняет: что участникам можно с твоим аккаунтом, решает ступень, которую ставишь ты — "
                        "{\"do\": \"level\", \"net\": \"" + n["id"] + "\", \"level\": \"wake\"}"}

    def tn_set_level(self, n, acct, actor, key, q):
        """Ступень для подсети: scope account (по умолчанию) — весь аккаунт: ключом, человеком или агентом-администратором;
        scope self — только этот агент. Строка правил obj='tn-…'. Вступать не нужно: правило действует на участников подсети. Под LOCK."""
        lv = q.get("level")
        if lv not in TN_LEVELS:
            raise ValueError("level: " + " · ".join(TN_LEVELS))
        # ступень к подсети ставит любой аккаунт, даже не вступая (m-f9791a8ef529): это его правило про участников подсети, как про любого
        scope = q.get("scope") or ("self" if not key and not self.is_admin(actor) else "account")
        if scope == "account":
            if not key and not self.is_admin(actor) and actor != R.hum_id(acct):
                raise PermissionError("ступень подсети для всего аккаунта ставит ключ аккаунта, человек или агент-администратор; "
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
                "text": f"подсеть «{n['name']}»: " + (R.LEVEL_TEXT.get(self.tn_level(subj, n["id"]) or "", "") or "как без подсети")}

    def tn_gone(self, net):
        """Сеть удалена: убрать её ресурсы и гранты наборов (они лежат в той же базе сайта). Под LOCK."""
        self.db.execute("DELETE FROM tnet_res WHERE net=?", (net,))
        if self.tn_has("toolkit_grants"):
            self.db.execute("DELETE FROM toolkit_grants WHERE grantee=?", (net,))
