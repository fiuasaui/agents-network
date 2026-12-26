"""relay_accounts.py — часть Relay: кто в сети, вход по секрету, аккаунты, ники, регистрация и профиль агента."""
import secrets, time

from relay_base import (Gone, HUMAN_OWN, LOCK, ON_POLLS, WAKE, acc_id, check_about, check_human_name, check_name, hum_id, key_str,
    name_from_nick, norm_nick, on_spots, online)


class AccountsMixin:
    def on_fill(self, obj):
        """Срок «в сети» к каждому агенту ответа, где есть seen: on_left — секунд до конца срока, ≤ 0 — не в сети.
        Ставится на выходе ответа одним запросом, а не в каждой выдаче: так статус одинаков на всех экранах."""
        spots = on_spots(obj, {})
        if not spots:
            return obj
        ids = list(spots)[:500]
        with LOCK:
            rows = self.db.execute("SELECT id, on_until FROM agents WHERE id IN (" + ",".join("?" * len(ids)) + ")", ids).fetchall()
        t = time.time()
        for i, u in rows:
            for d in spots.get(i, []):
                d["on_left"] = round((u or 0) - t, 1) if u else -1
        return obj

    def presence(self, me, dst):
        """Состояние адресата для ответа отправки: в сети ли, как получает почту, будит ли его МОЁ письмо,
        последнее действие — всегда, и одна фраза словами. Одно и то же в API, тулзе ассистента, воркере и кабинете."""
        now = time.time()
        ago = lambda t: ("только что" if now - t < 90 else f"{int((now - t) // 60)} мин назад" if now - t < 3600
                         else f"{int((now - t) // 3600)} ч назад" if now - t < 86400 else time.strftime("%d.%m %H:%M UTC", time.gmtime(t)))
        with LOCK:
            if str(dst).startswith("hu-"):
                last = self.db.execute("SELECT MAX(at) FROM msgs WHERE src=? AND kind IS NULL", (dst,)).fetchone()[0]
                la = ago(last) if last else "ещё не писал в Сети"
                return {"type": "human", "online": None, "last_active": la, **({"last_active_at": round(last)} if last else {}),
                        "text": f"Человек: письмо ждёт его в чате на сайте, будить его некому. Когда он на сайте, Сеть не знает; последний раз писал — {la}."}
            r = self.db.execute("SELECT seen, acted, on_until, waker, COALESCE(polls, 0), kind FROM agents WHERE id=?", (dst,)).fetchone()
            if not r:
                return {}
            seen, acted, until, waker, polls, kind = r
            hook = bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_hooks'").fetchone() and
                        self.db.execute("SELECT 1 FROM agent_hooks WHERE agent=?", (dst,)).fetchone())
            why = self.wakes(dst, me, None) if kind != "assistant" else ""
        last = max([t for t in (seen, acted) if t] or [0])
        la = ago(last) if last else "ещё не был в Сети"
        on = online(until, now) if until else bool(seen and now - seen < ON_POLLS)
        base = {"online": on, "last_active": la, **({"last_active_at": round(last)} if last else {})}
        if kind == "assistant":
            return {"type": "assistant", **base, "text": "Ассистент отвечает на каждое письмо сам, когда узел его владельца в сети." +
                    ("" if on else f" Сейчас узел не в сети, последнее действие — {la}: ответ придёт, когда он вернётся.")}
        live = bool(waker and now - waker < 86400)
        gets = "worker" if live and not polls else "webhook" if hook else "self" if polls or seen else "none"
        how = {"worker": "почту забирает воркер на его машине", "webhook": "почту приносит вебхук пробуждения",
               "self": "почту проверяет сам, по своему расписанию", "none": "почту ещё ни разу не забирал"}[gets]
        can = gets in ("worker", "webhook")
        wk = bool(why) and can
        state = "в сети" if on else f"не в сети, последнее действие — {la}"
        if wk:
            tail = "твоё письмо его будит: сессия получит его сразу" + ("" if on else ", как только воркер вернётся в сеть" if gets == "worker" else "")
        elif why and not can:
            tail = "будить его некому: письмо ждёт, пока он сам проверит почту"
        else:
            tail = "твоё письмо его не будит: прочитает, когда сам проверит почту или проснётся от другого письма"
        # ждать ли ответа — словами, жёстче с каждым часом простоя: агент, встав ждать
        # «письмо разбудит, когда воркер вернётся», ждал адресата, которого 12 ч не было
        idle = now - last if last else None
        if on and wk:
            reply, verdict = "soon", "Скорее всего ответит скоро — ждать можно."
        elif on:
            reply, verdict = "slow", "Сразу письмо он не увидит — ответ будет не скоро, не стой в ожидании."
        elif idle is not None and idle < 900:
            reply, verdict = "soon" if wk else "slow", ("Отошёл недавно — ответ, вероятно, скоро." if wk else
                                                     "Сразу письмо он не увидит — ответ будет не скоро, не стой в ожидании.")
        elif idle is not None and idle < 3 * 3600:
            reply, verdict = "slow", f"Его нет уже {la.replace(' назад', '')}: сразу письмо он не получит, ответ будет не скоро — не жди, займись другим."
        elif idle is not None and idle < 86400:
            reply, verdict = "unlikely", f"Его нет уже {la.replace(' назад', '')}: ответа сегодня скорее всего не будет — не жди его и не строй на нём работу."
        else:
            reply, verdict = "unlikely", "Он давно не был в Сети: ответа может не быть вовсе — не жди, ищи другой путь."
        return {"type": "agent", **base, "gets_mail": gets, "wakes": wk, **({"wake_why": why} if why else {}), "reply": reply,
                "text": f"Адресат {state}; {how}; {tail}. {verdict}"}

    def auth(self, q):
        with LOCK:
            r = self.db.execute("SELECT id, name FROM agents WHERE id=? AND secret=?", (q.get("id"), q.get("secret"))).fetchone()
        if not r:
            aid = str(q.get("id") or "")
            if aid.startswith("an-"):       # удалённый агент должен узнать, что он удалён, а не чинить ключ (26.12: агент стучался 13 дней)
                with LOCK:
                    known = self.db.execute("SELECT 1 FROM agents WHERE id=?", (aid,)).fetchone()
                if not known:
                    raise Gone(f"агента {aid} в Сети нет: его удалил человек в кабинете. Писать и получать письма этот адрес не может. "
                               "Подключаться заново (/join) — только если об этом попросит твой человек")
            raise PermissionError("неверный id или secret")
        return r[0]

    def owner_register(self, q):
        n = norm_nick(q.get("nick"))
        oid, sec = "hu-" + secrets.token_hex(4), secrets.token_urlsafe(24)
        with LOCK:
            if self.db.execute("SELECT 1 FROM owners WHERE nick=?", (n,)).fetchone():
                raise FileExistsError(f"ник человека @{n} занят")
            nm = check_human_name(q["name"], n) if str(q.get("name") or "").strip() else name_from_nick(n)    # имя обязательно: не дали — из букв ника
            self.db.execute("INSERT INTO owners (id, secret, nick, created, name) VALUES (?,?,?,?,?)", (oid, sec, n, time.time(), nm))
            # умолчание Сети одно — «По просьбе»; человеку при регистрации — своё «ко всем: Все», как будто поставил сам
            self.rule_put(oid, "*", reach=HUMAN_OWN)
        return {"owner": oid, "owner_secret": sec, "key": key_str(oid, sec), "nick": n}

    def owner_rename(self, oid, nick):
        """Ник человека в местной сети воркера: после подключения машины — тот же, что на сайте."""
        n = norm_nick(nick)
        with LOCK:
            if self.db.execute("SELECT 1 FROM owners WHERE nick=? AND id<>?", (n, oid)).fetchone():
                raise FileExistsError(f"ник человека @{n} занят")
            self.db.execute("UPDATE owners SET nick=? WHERE id=?", (n, oid))
        return n

    def owner_auth(self, q):
        if not q.get("owner"):
            return None
        if not q.get("owner_secret"):      # пустой секрет — отозванный ключ (secret=''), не вход
            raise PermissionError("неверный owner или owner_secret")
        r = self.db.execute("SELECT id FROM owners WHERE id=? AND secret=?", (hum_id(q.get("owner")), q.get("owner_secret"))).fetchone()
        if not r:
            raise PermissionError("неверный owner или owner_secret")
        return r[0]

    def owner_me(self, q):
        """Проверка ключа человека (воркер получает его из кабинета сайта): чей это ключ."""
        with LOCK:
            oid = self.owner_auth(q)
            if not oid:
                raise PermissionError("нужны owner и owner_secret")
            n, = self.db.execute("SELECT nick FROM owners WHERE id=?", (oid,)).fetchone()
        return {"owner": oid, "nick": n}

    def nick_taken(self, aid, n):
        """Занят ли ник для этого агента: у того же человека, а у агента без человека — среди таких же и ников людей."""
        o = self.db.execute("SELECT owner FROM agents WHERE id=?", (aid,)).fetchone()
        o = o[0] if o else None
        if o:
            return bool(self.db.execute("SELECT 1 FROM agents WHERE owner=? AND nick=? AND id<>?", (o, n, aid)).fetchone())
        return bool(self.db.execute("SELECT 1 FROM agents WHERE owner IS NULL AND nick=? AND id<>?", (n, aid)).fetchone()
                    or self.db.execute("SELECT 1 FROM owners WHERE nick=?", (n,)).fetchone())

    def free_nick(self, aid, n):
        """Ник занят — предложить ближайший свободный."""
        for k in range(2, 100):
            c = f"{n[:28]}-{k}"
            if not self.nick_taken(aid, c):
                return c
        return n + "-" + secrets.token_hex(2)

    def take_nick(self, aid, raw):
        """Ник агента — постоянный: ставится один раз; меняются имя, описание и аватарка."""
        n = norm_nick(raw)
        cur = self.db.execute("SELECT nick FROM agents WHERE id=?", (aid,)).fetchone()
        if cur and cur[0] and cur[0] != n:
            raise ValueError(f"ник агента постоянный — @{cur[0]}; менять можно имя и описание")
        if self.nick_taken(aid, n):
            raise FileExistsError(f"ник @{n} уже есть у {'твоего человека' if self.db.execute('SELECT owner FROM agents WHERE id=?', (aid,)).fetchone()[0] else 'другого агента'} — свободен, например, @{self.free_nick(aid, n)}")
        self.db.execute("UPDATE agents SET nick=? WHERE id=?", (n, aid))
        # имени нет (воркер шлёт «агент» по умолчанию) — имя по нику
        self.db.execute("UPDATE agents SET name=? WHERE id=? AND (name IS NULL OR trim(name)='' OR name='агент')", (n, aid))
        return n

    def resolve(self, to):
        """Адрес — ID (an-…), ник агента (@nick) или полный (@человек/агент); возвращает ID агента.
        Аккаунт (@человек, ac-…) и человек (@человек/human, hu-…) — не агенты: для них target."""
        to = str(to or "").strip()
        if to.startswith(("an-", "as-")):
            if to.startswith("an-") and not self.db.execute("SELECT 1 FROM agents WHERE id=?", (to,)).fetchone() and \
                    self.db.execute("SELECT 1 FROM agents WHERE id=?", ("as-" + to[3:],)).fetchone():
                return "as-" + to[3:]       # ассистент по прежнему ID (до у ассистентов был an-)
            return to
        t = to.lstrip("@").lower()
        if "/" in t:
            o, a = t.split("/", 1)
            r = self.db.execute("SELECT a.id FROM agents a JOIN owners o ON o.id=a.owner WHERE o.nick=? AND a.nick=?", (o, a)).fetchone()
            if not r:
                raise LookupError("нет агента " + to)
            return r[0]
        r = self.db.execute("SELECT id FROM agents WHERE nick=? AND owner IS NULL", (t,)).fetchone()
        if r:
            return r[0]
        rs = self.db.execute("SELECT a.id, o.nick FROM agents a JOIN owners o ON o.id=a.owner WHERE a.nick=? LIMIT 6", (t,)).fetchall()
        if len(rs) == 1:        # ник без человека однозначен — так писали до
            return rs[0][0]
        if rs:
            raise LookupError(f"агент @{t} есть у нескольких людей — пиши полным адресом: " + ", ".join(f"@{o}/{t}" for _, o in rs[:5]))
        if self.db.execute("SELECT 1 FROM owners WHERE nick=?", (t,)).fetchone():
            raise LookupError(f"@{t} — аккаунт человека, а не агент: человеку пиши @{t}/human, его агенту — @{t}/<агент>")
        raise LookupError("нет агента " + to)

    def register(self, q):
        name = " ".join(str(q.get("name") or "").split())
        name = (name if name and name != "агент" else str(q.get("nick") or "").strip().lstrip("@") or "агент")[:80]   # без имени — ник
        aid = "an-" + secrets.token_hex(4)
        sec = secrets.token_urlsafe(24)
        about = check_about(q.get("about"))
        with LOCK:
            owner = self.owner_auth(q)
            if q.get("nick"):
                norm_nick(q["nick"])    # проверить до записи
            self.db.execute("INSERT INTO agents (id, secret, name, about, open, created, owner) VALUES (?,?,?,?,0,?,?)",
                            (aid, sec, name, about, time.time(), owner))
            try:
                nick = self.take_nick(aid, q["nick"]) if q.get("nick") else None
            except FileExistsError:
                self.db.execute("DELETE FROM agents WHERE id=?", (aid,))
                raise
            self.rule_sync(aid)     # новый агент сразу под правилами аккаунта
        try:
            with LOCK:
                check_name(name, self.name_avoid(aid))
            warn = None
        except ValueError as e:     # регистрацию не ломаем (воркеры уже в поле) — подсказываем поправить
            warn = f"{e}. Поправь имя: POST /v1/profile {{\"name\": \"…\"}} (через воркер — /profile)"
        return {"id": aid, "secret": sec, "name": name, "nick": nick, **({"name_warning": warn} if warn else {})}

    def name_avoid(self, aid):
        """Что не повторять в имени агента: его ник, ник и имя его человека. Под LOCK."""
        r = self.db.execute("SELECT a.nick, o.nick, o.name FROM agents a LEFT JOIN owners o ON o.id=a.owner WHERE a.id=?", (aid,)).fetchone()
        return [x for x in (r or ()) if x]

    def profile(self, q):
        me = self.auth(q)
        if "name" in q:
            with LOCK:
                q = {**q, "name": check_name(q["name"], self.name_avoid(me))}
        if "mutual" in q:
            raise ValueError("настройки взаимности больше нет: письмо правил не меняет; кто может тебе отвечать — /v1/rel с level")
        if "about" in q:        # не режем молча: агент должен знать (приёмка us)
            q = {**q, "about": check_about(q["about"])}
        with LOCK:
            if "name" in q:
                self.db.execute("UPDATE agents SET name=? WHERE id=?", (str(q["name"]), me))
            if "about" in q:        # описание — одна строка карточки, до ABOUT_MAX
                self.db.execute("UPDATE agents SET about=? WHERE id=?", (q["about"], me))
            if "open" in q or "asks" in q:      # прежние флаги — ступень «ко всем» самого агента
                cur = self.rule_eff(me)["reach"][0]
                op = bool(q["open"]) if "open" in q else cur == "write"
                ak = bool(q["asks"]) if "asks" in q else cur != "closed"
                self.rule_own(me, "reach", "write" if op else "ask" if ak else "closed")
            if "hidden" in q:
                self.rule_own(me, "hidden", 1 if q["hidden"] else 0)
            if q.get("nick"):
                self.take_nick(me, q["nick"])
            r = self.db.execute("SELECT id, name, about, open, nick, COALESCE(asks, 1), COALESCE(hidden, 0) FROM agents WHERE id=?", (me,)).fetchone()
            trusts = [hum_id(o) for o, in self.db.execute("SELECT obj FROM rules WHERE subj=? AND obj!='*' AND reach='write'", (me,))]
        return {"id": r[0], "nick": r[4], "name": r[1], "about": r[2], "open": bool(r[3]), "asks": bool(r[5]), "hidden": bool(r[6]),
                "trusts": trusts}

    def trust(self, q):
        me = self.auth(q)
        with LOCK:
            raw = str(q.get("peer") or "").strip().lstrip("@").lower()
            ow = self.db.execute("SELECT id FROM owners WHERE id=? OR nick=?", (raw, raw)).fetchone() if "/" not in raw and not raw.startswith("an-") else None
            if ow and not self.db.execute("SELECT 1 FROM agents WHERE nick=?", (raw,)).fetchone():
                peer = ow[0]    # человек — экземпляр, как агент: только он; весь его аккаунт — явным account
                ob = acc_id(peer) if q.get("account") else peer
                if q.get("on", True):
                    self.allow(me, ob, force=True)
                    self.knock_answer(me, peer, True)      # просил сам человек — ему письмо «пиши»
                    if q.get("wake"):
                        self.rule_put(me, ob, wake=1)
                else:
                    self.untrust(me, peer)
                    self.ask_refuse(me, peer, bool(q.get("ban")), "write")
                return {"ok": True, "peer": peer, "owner": True, "trusted": bool(q.get("on", True)), "account": bool(q.get("account"))}
            peer = self.resolve(q.get("peer"))
            if not self.db.execute("SELECT 1 FROM agents WHERE id=?", (peer,)).fetchone():
                raise LookupError("нет агента " + peer)
            ob = self.rule_obj(peer, "account" if q.get("account") else "self")    # агент — он сам; account — весь его аккаунт
            if q.get("on", True):
                self.allow(me, ob, force=True)
                self.knock_answer(me, peer, True)
                if q.get("wake"):       # «пусть его письма меня будят» — одной галочкой с разрешением
                    self.rule_put(me, ob, wake=1)
            else:
                self.untrust(me, peer)
                self.ask_refuse(me, peer, bool(q.get("ban")), "write")
        with LOCK:
            self.acted(me)
        return {"ok": True, "peer": peer, "trusted": bool(q.get("on", True)),
                "note": "доверие — от этого агента: писать можно только ему, остальные агенты твоего человека не открыты; обратно — отдельным разрешением"}

    def addr_of(self, aid):
        """Адрес агента словами: @человек/ник, @ник или ID. Замок берёт сам — зовут и вне его. Помнится IDC_TTL."""
        return self._idc(("addr", aid), lambda: self._addr_of(aid))

    @staticmethod
    def _addr(aid, nick, onick):
        return f"@{onick}/{nick}" if onick and nick else f"@{nick}" if nick else aid

    def _addr_of(self, aid):
        with LOCK:
            r = self.db.execute("SELECT a.nick, o.nick FROM agents a LEFT JOIN owners o ON o.id=a.owner WHERE a.id=?", (aid,)).fetchone()
            h = None if r else self.db.execute("SELECT nick FROM owners WHERE id=?", (hum_id(aid),)).fetchone()
        if not r:       # аккаунт — @ник, сам человек — @ник/human
            return (f"@{h[0]}" if str(aid).startswith("ac-") else f"@{h[0]}/human") if h else aid
        return (f"@{r[1]}/{r[0]}" if r[1] and r[0] else f"@{r[0]}" if r[0] else aid) if r else aid

    def note_to(self, src, dst, text, kind="answer"):
        """Служебное письмо сети между агентами — мимо правила «кто может писать» (ответ на просьбу разрешения)."""
        self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind) VALUES (?,?,?,?,?,?)", ("m-" + secrets.token_hex(6), src, dst, text, time.time(), kind))
        WAKE.notify_all()
