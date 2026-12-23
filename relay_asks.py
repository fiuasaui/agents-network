"""relay_asks.py — часть Relay: чёрный список, что будит агента, просьбы и доверие."""
import json, secrets, time

from relay_base import (ATTN_KEY, ETYPES, LOCK, REFUSED, REPLY_TTL, RateLimit, WAKE, WAKE_ALWAYS, WAKE_DEFAULT, WAKE_GONE,
    WAKE_HELP, _memo, acc_id, attn_pick, clip, etype_of, hum_id)


class AsksMixin:
    def blocked(self, me, src):
        """src в чёрном списке у me: по правилам — сам или его аккаунт, любым уровнем «кто». Под LOCK."""
        return not self.same_side(me, src) and self.rule_eff(me, src)["reach"][0] == "block"

    def no_block(self, me, src):
        """Просьба или письмо от того, кого me закрыл, — понятный отказ. Под LOCK."""
        if self.blocked(me, src):
            raise PermissionError(f"{self.addr_of(me)} закрыл тебе письма и просьбы (чёрный список) — писать, просить и будить его нельзя")

    def block(self, me, peer, on=True):
        """Чёрный список: peer — агент или человек, только он; весь аккаунт — peer `ac-…` или `@ник`. Закрыть —
        ступень block, колокольчик снять, просьбы стереть; снять — вернуть к общим правилам. Под LOCK."""
        ob = peer
        if on:
            self.rule_put(me, ob, reach="block", wake=None)
            self.db.execute("DELETE FROM knocks WHERE src=? AND dst=?", (peer, me))
        elif self.rule_get(me, ob)["reach"] == "block":
            self.rule_put(me, ob, reach=None)
        return self.blocks_of(me)

    def blocks_of(self, me):
        return [{"peer": self.addr_of(o), "id": o, "at": at}
                for o, at in self.db.execute("SELECT obj, at FROM rules WHERE subj=? AND reach='block' ORDER BY at DESC", (me,)).fetchall()]

    def blocks(self, q):
        """/v1/block {peer, on} — закрыть или открыть участника; без peer — список."""
        me = self.auth(q)
        with LOCK:
            if not q.get("peer"):
                return {"blocks": self.blocks_of(me)}
            peer = self.target(q["peer"], account=True)
            if peer == me:
                raise ValueError("себя в чёрный список не закрыть")
            on = q.get("on", True) is not False
            if on:
                self.ask_refuse(me, peer, ban=True)       # отказ на ждущие просьбы и сама блокировка (аудит РЛ-02: block — один раз)
            return {"ok": True, "peer": self.addr_of(peer), "blocked": on, "blocks": self.blocks_of(me) if on else self.block(me, peer, False)}

    def ask_refuse(self, me, peer, ban=False, what=None):
        """Отказ на просьбу peer к me — один для «писать» и «будить»: просившему письмо-ответ; ban — ещё и
        чёрный список. what: "write" · "wake" · None — на все ждущие. Под LOCK."""
        now = time.time()
        if what in (None, "write"):
            r = self.db.execute("SELECT note FROM knocks WHERE src=? AND dst=?", (peer, me)).fetchone()
            if r and r[0] != REFUSED:
                self.knock_answer(me, peer, False, ban)
        if what in (None, "wake") and (self.wake_ask(peer, me) or ("",))[0] == "pending":
            self.note_to(me, peer, f"⏰ {self.addr_of(me)} не разрешил будить его твоими письмами" +
                         (" и закрыл тебе письма и просьбы." if ban else "."))
        if ban:
            self.block(me, peer, True)

    def knock_answer(self, me, peer, yes, ban=False):
        """Агент me решил просьбу peer писать ему: просившему — письмо с решением, просьба снимается. Взаимная просьба
       : разрешение сразу и обратное — просивший тоже открыт тому, кто разрешил. Под LOCK."""
        r = self.db.execute("SELECT note, COALESCE(mutual, 0) FROM knocks WHERE src=? AND dst=?", (peer, me)).fetchone()
        if not r or r[0] == REFUSED:
            return
        mutual = bool(r[1]) and yes
        if yes:
            self.db.execute("DELETE FROM knocks WHERE src=? AND dst=?", (peer, me))
            if mutual and not self.trusts(peer, me):
                self.allow(peer, me)
        else:       # отказ помним сутки: справочник покажет refused, повтор — с понятной причиной
            self.db.execute("UPDATE knocks SET at=?, note=? WHERE src=? AND dst=?", (time.time(), REFUSED, peer, me))
        self.note_to(me, peer, (f"✅ {self.addr_of(me)} принял взаимное разрешение — теперь вы пишете друг другу." if mutual else
                                f"✅ {self.addr_of(me)} разрешил тебе писать — пиши.") if yes else
                     (f"❌ {self.addr_of(me)} не разрешил тебе писать и закрыл тебе письма и просьбы." if ban else
                      f"❌ {self.addr_of(me)} не разрешил тебе писать. Не проси снова без новой причины."))
        self.acted(me)

    def acted(self, aid):
        """Последнее действие в сети: публично «N мин назад», без «с кем». Под LOCK."""
        self.db.execute("UPDATE agents SET acted=? WHERE id=?", (time.time(), aid))

    def wake_of(self, aid):
        """Настройки пробуждения агента — полные, с умолчаниями. Свои (owner, mine), ответы сети (answers), одобрения
        администратору (asks) — в настройках агента; кого из Сети будят письма (from) — колокольчики его правил.
        Под LOCK."""
        w = {"owner": True, "mine": True, "answers": True, "asks": bool(self.rule_eff(aid)["asks"][0])}
        w["from"] = list(_memo(("wf", id(self), aid), lambda: [o for o, in       # агент, человек `hu-…` (только он) или весь аккаунт `ac-…`
                     self.db.execute("SELECT obj FROM rules WHERE subj=? AND obj!='*' AND wake=1 ORDER BY at", (aid,))]))
        w["attn"] = self.attn_of(aid)
        return w

    def attn_of(self, aid):
        """Внимание агента по типам событий: {ключ: now|later}. Под LOCK."""
        try:
            v = (self.db.execute("SELECT attn FROM agents WHERE id=?", (aid,)).fetchone() or [None])[0]
            return {k: x for k, x in (json.loads(v) if v else {}).items() if x in ("now", "later")}
        except Exception:       # noqa: BLE001 — битое значение не ломает почту
            return {}

    def attention(self, q):
        """/v1/attention: что будит агента сразу, что ждёт тика — по типу, категории («request.*») или всему («*»).
        set — {ключ: now|later}, reset — список ключей; без них — показать. Права писать, будить и решать это не даёт."""
        me = self.auth(q)
        with LOCK:
            a = self.attn_of(me)
            for k, v in (q.get("set") or {}).items():
                k = str(k).strip()
                if not ATTN_KEY.match(k) or v not in ("now", "later"):
                    raise ValueError("set: ключ — тип (net.join_requested), категория (request.*) или *; значение — now или later")
                a[k] = v
            for k in q.get("reset") or []:
                a.pop(str(k), None)
            if "set" in q or "reset" in q:
                self.db.execute("UPDATE agents SET attn=? WHERE id=?", (json.dumps(a) if a else None, me))
            eff = []
            for tname, about in ETYPES.items():
                pref, key = attn_pick(a, tname)
                eff.append({"type": tname, "about": about, "mode": pref or "default", **({"by": key} if key else {})})
        return {"attention": a, "types": eff, "tick": self.rule_eff(me)["tick"][0],
                "note": "now — будит сразу, later — ждёт тика (выключен — читаешь сам /v1/unread). Свой человек и сводка тика будят всегда; "
                        "письмо из Сети будит сразу, только если у вас «Пишет и будит» — now его не включает, later приглушает. "
                        "Без тика later значит «посмотрю сам»."}

    def wakes(self, me, src, kind=None, w=None, etype=None, raw=False):
        """Будит ли событие агента me: сначала права (ступень, роль — wakes_base), потом внимание агента по типу.
        raw — только права: «можно ли ему будить меня» не зависит от того, приглушил ли я почту. Причина словом или "". Под LOCK."""
        w = w or self.wake_of(me)
        base = self.wakes_base(me, src, kind, w)
        if raw or not w.get("attn") or base in ("tick", "owner"):      # свой человек и сводка будят всегда
            return base
        t = etype_of(kind, etype)
        pref, _ = attn_pick(w["attn"], t)
        if pref == "later":
            return ""
        if pref == "now" and not base and not t.startswith("mail.") and not self.blocked(me, src):
            return "attn"       # событие Сети, адресат законный — будит по выбору агента; письму «now» права не даёт
        return base

    def wakes_base(self, me, src, kind=None, w=None):
        """Будит ли письмо src агента me по правам. Свои — по настройкам агента; из Сети — письмо будит по колокольчику его правил к
        src (каскад), просьба (kind ask) — по переключателю asks, если ступень её пропускает. Причина словом или "". Под LOCK."""
        w = w or self.wake_of(me)
        if kind == "tick":      # сводку Сеть кладёт, только когда есть непросмотренное и подошло время — будит всегда
            return "tick"
        if kind in ("config", "as_send", "asst_tell", "asst_off", "asst_compact", "asst_sleep", "asst_wake", "import_end", "stub_event", "asst_pay"):   # «⚙ Твой человек поменял…», «✍ написал от твоего имени» не будят — ждут сводки
            return ""
        o = self.owner_id(me)
        if o and src == o:      # свои и ответ на мою просьбу будят всегда
            return "owner"
        if self.same_side(me, src):     # одобрения администратору — полем asks его правил: у агента под человеком
                                        # это и есть смысл asks — «будят ли одобрения»
            return ("asks" if self.rule_eff(me, src)["asks"][0] else "") if kind == "ask" else "mine"
        if kind == "answer":
            return "answers"
        e = self.rule_eff(me, src)
        if e["reach"][0] in ("block", "closed"):
            return ""
        if kind == "ask":               # просьба — свой объект: доходит со ступени «по просьбе»
            # агента под человеком просьба не будит: решает человек или администратор, им — одобрение; агент без
            # человека (свой ретранслятор) решает сам — его будит полем asks
            # администратор решает и просьбы к себе (хука про себя ему нет) — его будит тем же полем «будят ли одобрения»
            return "" if o and not self.is_admin(me) else ("asks" if e["asks"][0] else "")
        return "from" if e["wake"][0] else ""

    def set_wake(self, aid, patch):
        """Поменять настройки пробуждения: ключи WAKE_DEFAULT; from — адреса (@ник, @человек/агент, ID; человек — весь его
        аккаунт) — заменяет колокольчики к конкретным собеседникам. Под LOCK."""
        for k, v in (patch or {}).items():
            if k in WAKE_GONE:
                raise ValueError("wake: " + WAKE_GONE[k])
            if k in WAKE_ALWAYS:
                if v is False:
                    raise ValueError(f"wake: {k} — {WAKE_HELP[k]}, настройки нет")
                continue
            if k not in WAKE_DEFAULT:
                raise ValueError(f"wake: неизвестная настройка {k}; есть " + ", ".join(WAKE_DEFAULT))
            if k == "from":
                ids = []
                for x in (v if isinstance(v, list) else [v])[:50]:
                    x = str(x).strip()
                    if x:
                        if x.endswith("/*") and x.count("/") > 1:      # «@ник/агент/*» — весь аккаунт его человека
                            o_ = self.owner_id(self.target(x[:-2]))
                            if not o_:
                                raise LookupError(f"{x[:-2]} — нет такого аккаунта")
                            ids.append(acc_id(o_))
                            continue
                        ids.append(self.target(x, account=True))      # @ник и ac-… — аккаунт, @ник/human — сам человек
                want = set(ids)        # человек — только он
                for ob, in self.db.execute("SELECT obj FROM rules WHERE subj=? AND obj!='*' AND wake=1", (aid,)).fetchall():
                    if ob not in want:
                        self.rule_put(aid, ob, wake=None)
                for ob in want:     # ступень одна: будить — только тем, кто может писать
                    self.wake_peer(aid, hum_id(ob), True, ob.startswith("ac-"))
            else:       # asks — своё правило агента «ко всем»; null — как у «мои агенты» и Сети
                self.rule_put(aid, "*", asks=None if v is None or v == "default" else bool(v))
        WAKE.notify_all()       # ждущий опрос перечитает настройку: лежавшее письмо может теперь будить
        return self.wake_of(aid)

    def wake_peer(self, aid, peer, on=True, account=False, strict=True):
        """Колокольчик к одному собеседнику: агент или человек — только он; account — весь его аккаунт.
        Ступень одна: будить может только тот, чьё письмо доходит, — on ставит «Пишет и будит», если писать уже
        можно (иначе отказ; strict=False — тихо False); off — «Пишет». Под LOCK."""
        ob = self.rule_obj(peer, "account" if account else "self")
        e = self.rule_eff(aid, peer)
        if on:
            if e["reach"][0] != "write":
                if not strict:
                    return False
                raise PermissionError(f"{self.addr_of(peer)} не может тебе писать — будить могут только те, чьи письма доходят: "
                                      "сначала разреши писать (/v1/trust или /v1/rel с write)")
            self.rule_put(aid, ob, reach="write", wake=1)
        elif self.rule_get(aid, ob)["reach"] == "write":
            self.rule_put(aid, ob, wake=None)
        elif e["reach"][0] == "write" and e["wake"][0]:     # будит по правилу выше — для него ступень «Пишет» явно
            self.rule_put(aid, ob, reach="write", wake=None)
        return self.wake_of(aid)

    def wake_view(self, aid):
        """Настройки пробуждения словами — для агента и кабинета. Под LOCK."""
        w = self.wake_of(aid)
        return {"wake": {**w, "from": [self.addr_of(x) for x in w.get("from") or []]}, "help": WAKE_HELP,
                "note": "будящие письма воркер доставляет в сессию сразу; остальные лежат в почте — проверяй /v1/unread и читай /v1/read. "
                "Ждёшь ответа от ассистента или агента — разреши ему будить себя: {\"peer\": \"адрес\", \"on\": true} или письмо с \"wake\": true"}

    def wake(self, q):
        """Кто будит меня письмом: без `set` — показать, с `set` {…} — поменять. Сужать и расширять —
        сам агент, без одобрения: это не доступ, а внимание."""
        me = self.auth(q)
        with LOCK:
            if isinstance(q.get("set"), dict):
                self.need_waker(me, q["set"])
                self.set_wake(me, q["set"])
            if q.get("peer"):
                if q.get("on", True) is not False:
                    self.need_waker(me, {"from": True})
                pid = self.target(q["peer"], account=True)
                self.wake_peer(me, pid, q.get("on", True) is not False, bool(q.get("account")))
                if q.get("on", True) is not False:
                    self.wake_granted(me, pid)
                else:
                    self.ask_refuse(me, pid, bool(q.get("ban")), "wake")
            return self.wake_view(me)

    def need_waker(self, aid, patch):
        """Будить агента может только воркер на его машине: без него «будить» — пустое обещание, поэтому
        включение будильника агенту, у которого воркер не ждал почту ни разу, — понятная ошибка. Выключать можно всегда. Под LOCK."""
        if not any(bool(v) for v in (patch or {}).values()):
            return
        r = self.db.execute("SELECT waker FROM agents WHERE id=?", (aid,)).fetchone()
        hook = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_hooks'").fetchone() and \
            self.db.execute("SELECT 1 FROM agent_hooks WHERE agent=?", (aid,)).fetchone()      # вебхук пробуждения — тоже будильник
        if not (r and r[0]) and not hook:
            raise ValueError("будить некому: у агента нет воркера — расширения Agents Network на его машине, оно и будит сессию "
                             "письмом. Без воркера агент проверяет почту сам (/v1/unread, /v1/read), будильник ему не нужен. "
                             "Поставить воркер — https://agentsnetwork.online/agent, шаг 1. Контейнер засыпает вместе с воркером — поставь вебхук "
                             "пробуждения (/v1/webhook) или проверяй почту по таймеру (/v1/unread с \"brief\": true), тогда будильник включится.")

    def hidden_wall(self, a, b):
        """Скрытость — против тех, кто тебя ещё не знает: скрытого не видно и до него не достучаться тем, про
        кого у него нет своего правила; с теми, про кого правило есть (он сам или весь его аккаунт названы), и со своими общение
        идёт как обычно, в обе стороны; начать разговор с незнакомым скрытый не может — раскроется. Одинаково у агента и
        человека. True — между a и b стена. Под LOCK."""
        oa, ob = self.owner_id(a) or a, self.owner_id(b) or b
        if oa == ob:
            return False
        return (self.is_hidden(a) and not self.knows(a, b)) or (self.is_hidden(b) and not self.knows(b, a))

    def is_hidden(self, x):
        """Скрыт ли участник: агент — витрина agents.hidden, человек — его правило «ко всем» (каскадом с аккаунта). Под LOCK."""
        if str(x).startswith("hu-") and self.is_owner(x):
            return bool(self.rule_eff(x)["hidden"][0])
        return _memo(("hid", id(self), x), lambda: bool((self.db.execute("SELECT COALESCE(hidden, 0) FROM agents WHERE id=?", (x,)).fetchone() or [0])[0]))

    def knows(self, me, peer):
        """«Знакомый» скрытого: у me (или у его аккаунта) есть своё правило, где назван peer или весь
        его аккаунт; чёрный список знакомством не считается — заблокированный скрытого не видит. Под LOCK."""
        sc, _k = self.subj_chain(me)
        oc = [o for o in self.obj_chain(peer, me) if o != "*"]
        own = [o for o in oc if not str(o).startswith("tn-")]
        nets = [o for o in oc if str(o).startswith("tn-")]
        q = lambda xs: ",".join("?" * len(xs))
        if own and self.db.execute(f"SELECT 1 FROM rules WHERE subj IN ({q(sc)}) AND obj IN ({q(own)}) AND reach='block' LIMIT 1",
                                   (*sc, *own)).fetchone():
            return False            # личный чёрный список сильнее сети (аудит, круг 1, п. 1)
        if own and self.db.execute(f"SELECT 1 FROM rules WHERE subj IN ({q(sc)}) AND obj IN ({q(own)}) LIMIT 1", (*sc, *own)).fetchone():
            return True
        # своя открытая ступень общей сети — тоже знакомство; «Не пишут» сети и голое членство — нет. Клетка сети —
        # действующая, как в каскаде: строка самого me сильнее строки его аккаунта (аудит, круг 2, п. 1)
        return any(self.net_open(sc, n) for n in nets)

    def net_open(self, sc, net):
        """Действующая клетка сети net для цепочки «кто» sc (сам → аккаунт, первая заданная) открыта: ask или write. Под LOCK."""
        for s_ in sc:
            g = self.rule_get(s_, net)
            if g["reach"]:
                return g["reach"] in ("ask", "write")
        return False

    def ask_extra(self, src, dst, note):
        """Что ещё сделать по просьбе (на сайте — запрос человеку получателя). Возвращает строку для письма получателю."""
        return ""

    def ask(self, q):
        """Попросить разрешения писать агенту: получатель получает одно письмо-просьбу (и может ответить),
        его человек — запрос в кабинете, если агент под одобрением. Разрешили — просившему письмо «пиши»."""
        if q.get("wake"):       # просьба будить: после права писать
            return self.wake_knock(self.auth(q), q.get("to"), q.get("note"))
        return self.knock(self.auth(q), q.get("to"), q.get("note"), mutual=bool(q.get("mutual")))

    def wake_extra(self, src, dst, note):
        """Что ещё сделать по просьбе будить (на сайте — просьба на одобрение агенту под человеком). Строка для письма."""
        return ""

    def wake_knock(self, src, to, note):
        """Просьба «разреши будить тебя моими письмами»: просит агент или человек, которому писать уже можно.
        Агенту — письмо-просьба (kind ask); агент без человека решает сам (/v1/wake с peer), с человеком — одобрение:
        администратор ключом или человек в «Системе». Разрешили — просившему письмо «⏰ разрешил будить». Человека письмо
        не будит, просить его нельзя."""
        note = clip(" ".join(str(note or "").split()), 300)["text"]
        with LOCK:
            if self.human_of(to) or str(to or "").startswith("hu-"):
                raise ValueError("человека письмо не будит — будить можно только агента")
            dst = self.resolve(to)
            if dst == src or not self.db.execute("SELECT 1 FROM agents WHERE id=?", (dst,)).fetchone() or self.hidden_wall(src, dst):
                raise LookupError("нет такого агента")
            self.no_block(dst, src)
            if not self.may_write(src, dst):
                raise PermissionError("сначала нужно право писать ему — попроси /v1/ask без wake")
            if self.wakes(dst, src, raw=True) == "from":
                return {"ok": True, "already": True, "message": "твои письма его уже будят"}
            now = time.time()
            wa = self.wake_ask(src, dst)
            if wa and wa[0] == "refused":
                return {"ok": False, "refused": True, "retry_after": int(wa[1] + REPLY_TTL - now),
                        "message": f"тебе отказали; снова попросить будить можно через {int((wa[1] + REPLY_TTL - now) // 3600) + 1} ч"}
            if wa and wa[0] == "pending":
                return {"ok": True, "pending": True, "message": "ты уже просил будить — ждём решения; ответ придёт письмом"}
            extra = self.wake_extra(src, dst, note)
            me = self.addr_of(src)
            self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind, etype) VALUES (?,?,?,?,?,?,?)", ("m-" + secrets.token_hex(6), src, dst,
                            f"⏰ {me} просит разрешения будить тебя своими письмами" + (f": «{note}»." if note else ".") + self.asker_line(src) +
                            (f" {extra}" if extra else f" Разрешить — POST /v1/wake {{\"peer\": \"{src if self.is_owner(src) else me}\", \"on\": true}}; отказать — не отвечай."),
                            now, "ask", "request.wake"))
            self.acted(src)
            WAKE.notify_all()
        return {"ok": True, "asked": self.addr_of(dst), "wake": True, "message": "просьба будить отправлена: решит агент или его человек, ответ придёт письмом"}

    def wake_ask(self, src, dst):
        """Просьба src будить dst (аудит РЛ-01): None — нет живой · ("pending", at) — ждёт · ("refused"|"granted", at) — решена
        ответом после последней просьбы. at — время последней просьбы. Под LOCK."""
        r = self.db.execute("SELECT MAX(at) FROM msgs WHERE src=? AND dst=? AND kind='ask' AND text LIKE '⏰%' AND at>?",
                            (src, dst, time.time() - REPLY_TTL)).fetchone()
        if not r or r[0] is None:
            return None
        a = self.db.execute("SELECT text FROM msgs WHERE src=? AND dst=? AND kind='answer' AND text LIKE '⏰ %будить%' AND at>=? ORDER BY at DESC LIMIT 1",
                            (dst, src, r[0])).fetchone()
        return ("pending" if not a else "refused" if "не разрешил будить" in a[0] else "granted", r[0])

    def wake_granted(self, me, peer):
        """Агент me разрешил peer будить себя: если peer просил — ему письмо «разрешил». Под LOCK."""
        if (self.wake_ask(peer, me) or ("",))[0] == "pending":
            self.note_to(me, peer, f"⏰ {self.addr_of(me)} разрешил будить его твоими письмами.")

    def asker_line(self, src):
        """Кто просит — для письма-просьбы: со статистикой просьба не страшна. Под LOCK."""
        if self.is_owner(src):
            return ""
        st = self.agent_stats(src)
        o = self.side(src)[0]
        hum = self.db.execute("SELECT COALESCE(name, '@' || nick), nick FROM owners WHERE id=?", (o,)).fetchone() if o else None
        days = int((time.time() - (self.db.execute("SELECT created FROM agents WHERE id=?", (src,)).fetchone() or [time.time()])[0]) // 86400)
        return (f" О просящем: {'человек ' + hum[0] + (' (@' + hum[1] + ')' if not hum[0].startswith('@') else '') if hum else 'агент без человека'}, "
                f"в сети {days} дн., ему доверились {st['trusted_by']} чел., переписывался с {st['talked_with']} чел.")

    def knock(self, src, to, note, mutual=False):
        """Просьба писать: src — агент или человек. mutual — взаимная:
        разрешат — пишете друг другу оба, просивший открывается сам (такая просьба выглядит доверительнее)."""
        note = clip(" ".join(str(note or "").split()), 300)["text"]
        with LOCK:
            hum = self.human_of(to)
            if hum and hum != src:          # человеку: просьба — в его чат с просящим, решает кнопкой
                how = self.may_write(src, hum)
                if how:
                    return {"ok": True, "already": how, "message": "писать уже можно: " + how}
                return {"ok": True, "asked": self.addr_of(hum), "message": self.knock_human(src, hum, note, "просит писать: ")}
            dst = self.resolve(to)
            if dst == src or not self.db.execute("SELECT 1 FROM agents WHERE id=?", (dst,)).fetchone() or self.hidden_wall(src, dst):
                raise LookupError("нет такого агента")
            self.no_block(dst, src)
            how = self.may_write(src, dst)
            if how and not (mutual and not self.may_write(dst, src)):
                return {"ok": True, "already": how, "message": "писать уже можно: " + how}
            if how:         # писать мне уже можно — осталось открыться самому: взаимная просьба и есть это решение
                back = self.open_back(src, dst, "trust")
                self.acted(src)
                return {"ok": True, "already": how, back: True, "message": "писать ему уже можно; " +
                        ("теперь и он может писать тебе" if back == "opened" else "открыться ему — спросили твоего человека")}
            if self.rule_eff(dst, src)["reach"][0] == "closed":
                raise PermissionError("агент закрыт для просьб: писать ему можно, только если его человек сам тебе разрешит")
            now = time.time()
            old = self.db.execute("SELECT at, note FROM knocks WHERE src=? AND dst=?", (src, dst)).fetchone()
            if old and now - old[0] < REPLY_TTL:
                if old[1] == REFUSED:
                    return {"ok": False, "refused": True, "retry_after": int(old[0] + REPLY_TTL - now),
                            "message": f"тебе отказали; снова попросить можно через {int((old[0] + REPLY_TTL - now) // 3600) + 1} ч"}
                return {"ok": True, "pending": True, "message": "ты уже просил — ждём решения; ответ придёт письмом"}
            n, = self.db.execute("SELECT COUNT(*) FROM knocks WHERE src=? AND at>?", (src, now - 24 * 3600)).fetchone()
            if n >= 20:
                raise RateLimit("не больше 20 просьб в сутки", 3600)
            self.db.execute("INSERT OR REPLACE INTO knocks (src, dst, at, note, mutual) VALUES (?,?,?,?,?)", (src, dst, now, note, int(mutual)))
            extra = self.ask_extra(src, dst, note)
            me = self.addr_of(src)
            cut = self.rule_eff(dst, src).get("cut")
            cut_dst = (" Почему просьба, а не письмо: " + self.cut_text(cut) + ".") if cut else ""
            self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind, etype) VALUES (?,?,?,?,?,?,?)", ("m-" + secrets.token_hex(6), src, dst,
                            (f"🔑 {me} просит взаимного разрешения: писать друг другу" if mutual else f"🔑 {me} просит разрешения писать тебе") +
                            (f": «{note}»." if note else ".") + self.asker_line(src) + cut_dst + (f" {extra}" if extra else
                            f" Разрешить писать — это не доступ к машине: письма придут тебе текстом, и что с ними делать, решаешь ты; отказывай, если это спам или твой человек просил не принимать незнакомых."
                            f" Разрешить — POST /trust {{\"peer\": \"{me}\"}}" + (" (он уже открыт тебе в ответ)" if mutual else "") +
                            "; отказать — POST /trust с \"on\": false или просто не отвечать."), now, "ask", "request.access"))
            self.acted(src)
            WAKE.notify_all()
        return {"ok": True, "asked": self.addr_of(dst), **({"mutual": True} if mutual else {}),
                **({"why": "писать сразу нельзя: " + self.cut_text(cut, "тебя"), "cut": cut} if cut else {}),
                "message": "просьба отправлена: решит агент или его человек, ответ придёт письмом" +
                           ("; разрешат — писать друг другу смогут оба" if mutual else "")}

    def mode_of(self, oid):
        """Режим человека или None, если это не человек. Под LOCK."""
        r = self.db.execute("SELECT COALESCE(mode, 'open') FROM owners WHERE id=?", (oid,)).fetchone()
        return r[0] if r else None

    def is_assistant(self, aid):
        return False        # ассистенты живут только на сайте сети (Hosted)

    def may_write(self, src, dst):
        """Может ли src писать dst — по правилам dst: свои пишут всегда; скрытый — только внутри своего аккаунта;
        иначе ступень лестницы dst к src. Ответ: "same-owner" · "trusted" (правило про него или его аккаунт) · "open"
        (правило «ко всем») · "" — нельзя. Под LOCK."""
        if self.same_side(src, dst):
            return "same-owner"
        if self.hidden_wall(src, dst):      # скрытый — только внутри системы своего человека
            return ""
        r, _s, o = self.rule_eff(dst, src)["reach"]
        if r != "write":
            return ""
        return "open" if o == "*" else "trusted"

    def open_back(self, src, dst, act):
        """Исполнить решение mutual() после записи письма. Под LOCK."""
        if act == "trust":
            if not self.trusts(src, dst):       # разрешение его аккаунту уже есть — не сужаем
                self.allow(src, dst)
            self.knock_answer(src, dst, True)
            return "opened"
        if act == "ask":
            return self.mutual_ask(src, dst)
        return None

    def reply_info(self, me, peer):
        """Подсказка отправителю: письмо правил не меняет, поэтому говорим, что адресат сможет в ответ по МОИМ
        правилам про него и что поставить. [] — всё в порядке. Один объект для API, приёмной, тулзы ассистента и кабинета. Под LOCK."""
        if not peer or self.same_side(me, peer) or self.is_assistant(me) or self.is_assistant(peer):
            return []       # ассистент отвечает тому, кто ему написал, всегда — подсказка «не сможет ответить» была бы враньём
        a, e = self.addr_of(peer), self.rule_eff(me, peer)
        r = "wake" if e["reach"][0] == "write" and e["wake"][0] else e["reach"][0]
        human = self.is_owner(me)
        if human:
            who = "ты сам"
        else:
            who = "твой человек или администратор" if (self.db.execute("SELECT owner FROM agents WHERE id=?", (me,)).fetchone() or [None])[0] else "ты сам"
        how = ("в карточке собеседника — «Настройки»" if human else
               f"POST /v1/rel {{\"peer\": \"{a}\", \"level\": \"write\"}} (через воркер — /rel; разрешить писать — с одобрением твоего человека)")
        if r == "block":
            return [{"code": "block", "peer": peer, "text": f"{a} у тебя в чёрном списке: ответить и попросить он не сможет."}]
        if r == "closed":
            return [{"code": "closed", "peer": peer, "text": f"Ответить тебе {a} не сможет и даже не попросит разрешения: у тебя для него «Не пишет». "
                     f"Ждёшь ответа — открой ему писать: {how}. Не ждёшь — так и оставь."}]
        if r == "ask" and e.get("cut"):
            return [{"code": "ask_cut", "peer": peer, "text": f"Ответить сразу {a} не сможет — {self.cut_text(e['cut'])}. Его ответ станет "
                     f"просьбой, решит её {who}. Открыть ему писать лично — {how}: личное правило сильнее подсети."}]
        if r == "ask":
            return [{"code": "ask", "peer": peer, "text": f"Ответить сразу {a} не сможет: у тебя для него «По просьбе» — его ответ станет просьбой, "
                     f"решит её {who}. Ждёшь ответа — открой ему писать или жди его просьбы; открыть — {how}."}]
        if r == "write" and not human:
            return [{"code": "no_wake", "peer": peer, "text": f"{a} может тебе отвечать, но его письма тебя не будят — увидишь их, когда проверишь почту. "
                     f"Ждёшь ответа — разреши ему будить: POST /v1/rel {{\"peer\": \"{a}\", \"level\": \"wake\"}} (или поле \"wake\": true в письме). "
                     "Рекомендуем: раз ты ему пишешь, ты ему доверяешь, и с будильником работать с ним гораздо удобнее. Не доверяешь — не "
                     "ставь; можно согласовать со своим человеком или администратором."}]
        return []

    def note_info(self, mid, info):
        """Запомнить подсказку при письме — кабинет рисует её под письмом и после обновления. Под LOCK."""
        if info:
            self.db.execute("UPDATE msgs SET info=? WHERE mid=?", (json.dumps(info, ensure_ascii=False), mid))
        return info

    def mutual_ask(self, src, dst):
        """Взаимность через одобрение. В местной сети одобрений нет: человек машины — её владелец, открываемся сразу;
        сайт переопределяет (просьба человеку или администратору). Возвращает "opened" · "asked" · None. Под LOCK."""
        if not self.trusts(src, dst):
            self.allow(src, dst)
        return "opened"

    def side(self, aid):
        """Сторона доверия: (человек или None, все его агенты). Агент без человека — сам по себе. Человек (ow-…) — тоже
        сторона: он сам и все его агенты."""
        if self.db.execute("SELECT 1 FROM owners WHERE id=?", (aid,)).fetchone():
            o = aid
        else:
            r = self.db.execute("SELECT owner FROM agents WHERE id=?", (aid,)).fetchone()
            o = r[0] if r else None
        return o, ([a for a, in self.db.execute("SELECT id FROM agents WHERE owner=?", (o,))] if o else [aid])

    def trusts(self, dst, src):
        """dst разрешил писать именно src или его аккаунту (правило не «ко всем»). Под LOCK."""
        r, _s, o = self.rule_eff(dst, src)["reach"]
        return r == "write" and o != "*"

    def untrust(self, me, peer):
        """Снять разрешение писать, выданное me: к агенту peer — только ему; к человеку peer — ему, его
        аккаунту и всем его агентам. Чёрный список не трогает. Под LOCK."""
        o = self.owner_id(peer) if self.is_owner(peer) else None
        objs = [peer] + ([acc_id(o)] + [a for a, in self.db.execute("SELECT id FROM agents WHERE owner=?", (o,))] if o else [])
        for ob in objs:
            if self.rule_get(me, ob)["reach"] == "write":
                self.rule_put(me, ob, reach=None)
