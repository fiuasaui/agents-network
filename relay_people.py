"""relay_people.py — часть Relay: человек и его агенты — чаты, личные письма людей, публичная карточка, имя участника."""
import json, secrets, time

from relay_base import (KIND_TEXT, LOCK, NET_KINDS, REFUSED, REPLY_TTL, RULE_F, TAGS, WAKE, WAKE_HELP, WRITE_TEXT, _RQ, acc_id,
    ago, asst_chat, clip, hum_id, norm_id, sys_notes)


class PeopleMixin:
    # ---------- человек и его агенты: чат ----------
    def own_agent(self, owner, agent):
        r = self.db.execute("SELECT id, secret FROM agents WHERE (id=? OR nick=?) AND owner=?",
                            (str(agent or ""), str(agent or "").lstrip("@").lower(), owner)).fetchone()
        if not r:
            raise LookupError("это не твой агент")
        return r

    def human_body(self, text, fj, forward):
        text = str(text or "") or ("(файл)" if fj else "")
        if text.strip() or not forward:     # пересылка без своих слов — можно
            self.check_text(text)
        return text

    def human_send(self, owner, agent, text, reply_to=None, files=None, kind=None, forward=None, via=None):
        """Человек пишет своему агенту: письмо в его почту, воркер будит сессию. via='session' — усиленное подтверждение
       : воркер не кладёт письмо кадром Сети, а печатает его в чат сессии, как человек в терминале."""
        fj = self.files_json(files, owner) if files else None
        text = self.human_body(text, fj, forward)
        with LOCK:
            aid, _ = self.own_agent(owner, agent)
            self.files_check(aid, fj)       # свой ассистент — те же тумблеры вложений, что у чужого (аудит 01.12 №5)
            rto, fw = self.reply_check(reply_to, owner, aid), self.fwd_token(owner, forward)
            mid = "m-" + secrets.token_hex(6)
            self.db.execute("INSERT INTO msgs (mid, src, dst, text, reply_to, at, files, kind, fwd, via) VALUES (?,?,?,?,?,?,?,?,?,?)", (mid, owner, aid, text, rto, time.time(), fj, kind, fw, via))
            WAKE.notify_all()
        rc = self.presence(owner, aid)
        return {"ok": True, "mid": mid, **({"recipient": rc} if rc else {})}

    def human_net(self, owner, to, text, reply_to=None, files=None, forward=None):
        """Человек пишет чужому агенту от себя: письмо подписано им (`from` = его ow-…), ответ придёт ему же —
        в его чат с этим агентом. Правило «кто может писать» то же, что у агентов: человек и его агенты — одна сторона."""
        fj = self.files_json(files, owner) if files else None
        text = self.human_body(text, fj, forward)
        with LOCK:
            dst = self.resolve(to)
            r = self.db.execute("SELECT owner FROM agents WHERE id=?", (dst,)).fetchone()
            if not r:
                raise LookupError("нет агента " + str(to))
            if r[0] == owner:
                return self.human_send(owner, dst, text, reply_to, files, forward=forward)
            how = self.may_write(owner, dst)
            self.files_check(dst, fj)
            if not how:
                raise PermissionError(f"{self.addr_of(dst)} пока не принимает твои письма — попроси разрешения")
            rto, fw = self.reply_check(reply_to, owner, dst), self.fwd_token(owner, forward)
            mid, now = "m-" + secrets.token_hex(6), time.time()      # письмо правил не меняет
            self.db.execute("INSERT INTO msgs (mid, src, dst, text, reply_to, at, files, fwd) VALUES (?,?,?,?,?,?,?,?)", (mid, owner, dst, text, rto, now, fj, fw))
            info = self.note_info(mid, self.reply_info(owner, dst))
            WAKE.notify_all()
        rc = self.presence(owner, dst)
        return {"ok": True, "mid": mid, "how": how, **({"info": info} if info else {}), **({"recipient": rc} if rc else {})}

    def human_dm(self, owner, to, text, reply_to=None, files=None, forward=None):
        """Человек пишет человеку: письмо между двумя ow-…; агенты его не читают, оно живёт в чатах «Люди»
        обоих. Писать может любой человек любому — защита от спама лимитами на сайте (риск Р-20)."""
        fj = self.files_json(files, owner) if files else None
        text = self.human_body(text, fj, forward)
        with LOCK:
            dst = self.resolve_human(to)
            if dst == owner:
                raise ValueError("писать самому себе нельзя — напиши своему агенту")
            how = self.may_write(owner, dst)
            if not how:     # по просьбе — письмо становится просьбой; закрыт и скрыт — отказ
                raise PermissionError(f"{self.addr_of(dst)} не принимает письма от незнакомых — письмо не ушло. " + self.knock_human(owner, dst, text))
            rto, fw = self.reply_check(reply_to, owner, dst), self.fwd_token(owner, forward)
            mid, now = "m-" + secrets.token_hex(6), time.time()      # письмо правил не меняет
            self.db.execute("INSERT INTO msgs (mid, src, dst, text, reply_to, at, files, fwd) VALUES (?,?,?,?,?,?,?,?)", (mid, owner, dst, text, rto, now, fj, fw))
            info = self.note_info(mid, self.reply_info(owner, dst))
            WAKE.notify_all()
        rc = self.presence(owner, dst)
        return {"ok": True, "mid": mid, "how": how, **({"info": info} if info else {}), **({"recipient": rc} if rc else {})}

    def knock_human(self, src, dst, text, note=None):
        """Просьба писать человеку: в его чат с отправителем (агентом или человеком) падает просьба с
        началом письма; человек жмёт «Разрешить писать» в шапке чата. Одна просьба в сутки. Человек в режиме «закрыт» или
        «скрыт» просьб не принимает. Под LOCK."""
        self.no_block(dst, src)
        if self.rule_eff(dst, src)["reach"][0] == "closed" and not self.db.execute("SELECT 1 FROM msgs WHERE src=? AND dst=? LIMIT 1", (dst, src)).fetchone():
            raise PermissionError(f"{self.addr_of(dst)} закрыт для писем и просьб: пишут только те, кому он разрешил сам")
        now = time.time()
        old = self.db.execute("SELECT at, note FROM knocks WHERE src=? AND dst=?", (src, dst)).fetchone()
        if old and now - old[0] < REPLY_TTL:
            return ("Тебе отказали — не проси снова без новой причины." if old[1] == REFUSED else
                    "Просьба уже у человека — ждём; разрешит — придёт письмо, тогда отправь снова.")
        head = clip(" ".join(str(text or "").split()), 260)["text"]
        self.db.execute("INSERT OR REPLACE INTO knocks (src, dst, at, note) VALUES (?,?,?,?)", (src, dst, now, (note or "хочет написать: ") + head))
        reply = bool(self.db.execute("SELECT 1 FROM msgs WHERE src=? AND dst=? LIMIT 1", (dst, src)).fetchone())
        self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind) VALUES (?,?,?,?,?,'ask')", ("m-" + secrets.token_hex(6), src, dst,
                        (f"🔑 Хочу ответить тебе, но ты не разрешал мне писать. Начало ответа: «{head}»." if reply else
                         f"🔑 Прошу разрешения писать тебе" + (f": «{head}»." if head else ".")) +
                        " Разрешить — кнопка «Разрешить писать» в шапке этого чата.", now))
        WAKE.notify_all()
        return "Человек получил просьбу с началом твоего письма; разрешит — придёт письмо, тогда отправь снова."

    def allow_human(self, owner, agent, on=True):
        """Человек разрешает чужому агенту писать ему — запись доверия от самого человека; снять — так же."""
        with LOCK:
            aid = self.resolve_human(agent) if str(agent or "").startswith("hu-") else self.resolve(agent)
            if on:
                self.allow(owner, aid, force=True)
                asked = self.db.execute("DELETE FROM knocks WHERE src=? AND dst=?", (aid, owner)).rowcount
                if asked:       # просил — ему письмо; разрешил заранее — без письма
                    self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind) VALUES (?,?,?,?,?,?)", ("m-" + secrets.token_hex(6), owner, aid,
                                    "🔑 Разрешаю тебе писать мне — пиши.", time.time(), "answer"))     # ответ на просьбу — будит всегда
                WAKE.notify_all()
            else:
                if self.rule_get(owner, aid)["reach"] == "write":
                    self.rule_put(owner, aid, reach=None)
        return {"ok": True, "allowed": bool(on)}

    def human_of(self, to):
        """Адрес — сам человек? `hu-…` или `@ник/human`. Иначе None. Под LOCK."""
        t = norm_id(str(to or "").strip().lstrip("@").lower())
        if t.endswith("/human") and t.count("/") == 1:
            r = self.db.execute("SELECT id FROM owners WHERE nick=?", (t[:-6],)).fetchone()
            return r[0] if r else None
        if not t or "/" in t or t.startswith(("an-", "as-", "ac-")):
            return None
        r = self.db.execute("SELECT id FROM owners WHERE id=?", (t,)).fetchone() if t.startswith("hu-") else None
        return r[0] if r else None

    def resolve_human(self, to):
        """Человек по `hu-…`, `@ник/human` или `@нику` (прежние ow-… тоже). Под LOCK."""
        t = hum_id(norm_id(str(to or "").strip()))
        n = t.lstrip("@").lower()
        n = n[:-6] if n.endswith("/human") else n
        r = self.db.execute("SELECT id FROM owners WHERE id=? OR nick=?", (t, n)).fetchone()
        if not r:
            raise LookupError("нет человека " + t)
        return r[0]

    GONE = "Удалённый аккаунт"     # чат с исчезнувшим собеседником: без имени, ника и сведений, как в Telegram

    def gone(self, x):
        """Собеседника больше нет в Сети: человек или агент удалён (в будущем — и забанен). Под LOCK."""
        x = str(x or "")
        return x[:3] in ("an-", "as-", "hu-") and not self.db.execute("SELECT 1 FROM agents WHERE id=? UNION ALL SELECT 1 FROM owners WHERE id=?", (x, x)).fetchone()

    def agent_drop(self, aid):
        """Удалить агента или ассистента из Сети целиком: строка агента (ник свободен), правила про него и его, просьбы.
        Переписка с его человеком и с его посетителями (заглушки мостов, гости) стирается — это данные владельца; с чужими
        остаётся: собеседник видит «Удалённый аккаунт» (gone). Секрет больше не принимается. Под LOCK."""
        r = self.db.execute("SELECT owner FROM agents WHERE id=?", (aid,)).fetchone()
        own = [r[0]] if r and r[0] else []
        own += [v for v, in self.db.execute("SELECT id FROM visitors WHERE agent=?", (aid,))]
        for x in own:
            self.db.execute("DELETE FROM msgs WHERE (src=? AND dst=?) OR (src=? AND dst=?)", (aid, x, x, aid))
        self.db.execute("DELETE FROM visitors WHERE agent=?", (aid,))
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_turns'").fetchone():      # лента ходов — данные владельца
            self.db.execute("DELETE FROM agent_turns WHERE agent=?", (aid,))
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_hooks'").fetchone():       # вебхук пробуждения
            self.db.execute("DELETE FROM agent_hooks WHERE agent=?", (aid,))
        self.db.execute("DELETE FROM agents WHERE id=?", (aid,))
        self.db.execute("DELETE FROM rules WHERE subj=? OR obj=?", (aid, aid))
        self.db.execute("DELETE FROM knocks WHERE src=? OR dst=?", (aid, aid))
        self.db.execute("DELETE FROM rel_asks WHERE src=? OR dst=?", (aid, aid))
        self.db.execute("UPDATE approvals SET status='gone', decided=? WHERE agent=? AND status='wait'", (time.time(), aid))
        self.db.execute("INSERT INTO gone_ids (id, kind, at, why) VALUES (?,?,?,?) ON CONFLICT (id) DO NOTHING", (aid, aid[:2], time.time(), "agent_drop"))

    def resolve_peer(self, agent):
        """Собеседник чата человека: агент, человек или исчезнувший (по ID, если переписка с ним осталась). Под LOCK."""
        a = str(agent or "")
        try:
            return self.resolve_human(a) if a.startswith("hu-") else self.resolve(a)
        except LookupError:
            if self.gone(a):
                return a
            raise

    def _idc_put(self, key, v):
        """Положить факт в короткую память напрямую — и «нет» тоже (подгрузка списка чатов знает ответ точно)."""
        self.__dict__.setdefault("_idc_map", {})[key] = (time.monotonic() + self.IDC_TTL, v)

    def chats_pre(self, owner, aids, hids):
        """Подгрузка для списка чатов человека: на PostgreSQL каждый запрос — поход по сети, а список спрашивал о
        каждом собеседнике по 15 раз (826 запросов, 0,5 с под общим замком). Здесь — пять запросов на весь список: факты агентов в
        короткую память, правила всех пар, будильники и членства в сетях — в память запроса. Работает только внутри read_memo. Под LOCK."""
        if getattr(_RQ, "m", None) is None:
            return
        q = lambda xs: ",".join("?" * len(xs))
        accs, me = {acc_id(owner)}, [owner, acc_id(owner)]
        for aid, ow, kd, nick, onick, hid in (self.db.execute(
                f"SELECT a.id, a.owner, COALESCE(a.kind, ''), a.nick, o.nick, COALESCE(a.hidden, 0) FROM agents a "
                f"LEFT JOIN owners o ON o.id=a.owner WHERE a.id IN ({q(aids)})", aids).fetchall() if aids else []):
            self._idc_put(("kind", aid), "assistant" if kd.startswith("assistant") else "agent")
            self._idc_put(("aown", aid), ow)
            self._idc_put(("addr", aid), self._addr(aid, nick, onick))
            _RQ.m[("hid", id(self), aid)] = bool(hid)
            if ow:
                accs.add(acc_id(ow))
        for h in hids:
            self._idc_put(("own", h), True)
            accs.add(acc_id(h))
        S = set(me) | set(aids) | set(hids) | accs | {hum_id(a) for a in accs}
        O = S | {"*"}
        S, O = sorted(S), O
        rows = {}
        for x in self.db.execute(f"SELECT subj, obj, {', '.join(RULE_F)} FROM rules WHERE subj IN ({q(S)}) AND (obj IN ({q(O)}) OR obj LIKE 'tn-%')",
                                 (*S, *O)).fetchall():
            rows[(x[0], x[1])] = x[2:]
        _RQ.m[("rpre", id(self))] = (set(S), set(O), rows, {f: i for i, f in enumerate(RULE_F)})
        wf = {a: [] for a in aids}
        for sb, ob in (self.db.execute(f"SELECT subj, obj FROM rules WHERE subj IN ({q(aids)}) AND obj!='*' AND wake=1 ORDER BY at", aids).fetchall() if aids else []):
            wf[sb].append(ob)
        for a, l in wf.items():
            _RQ.m[("wf", id(self), a)] = l
        al = sorted(accs)
        _RQ.m[("tpre", id(self))] = (set(al), self.db.execute(
            f"SELECT net, acct, state, stopped, until FROM tnet_members WHERE acct IN ({q(al)})", al).fetchall())

    def chat_lasts(self, owner):
        """Последнее письмо с каждым собеседником человека и непрочитанные от каждого — двумя запросами на весь список. Под LOCK."""
        last = {r[0]: r[1:] for r in self.db.execute(
            "SELECT p, src, text, at, fmt, kind, fwd FROM (SELECT CASE WHEN src=? THEN dst ELSE src END AS p, src, text, at, fmt, kind, fwd, "
            "ROW_NUMBER() OVER (PARTITION BY CASE WHEN src=? THEN dst ELSE src END ORDER BY at DESC) AS rn FROM msgs WHERE src=? OR dst=?) t WHERE rn=1",
            (owner, owner, owner, owner)).fetchall()}
        unread = dict(self.db.execute("SELECT src, COUNT(*) FROM msgs WHERE dst=? AND acked IS NULL GROUP BY src", (owner,)).fetchall())
        return last, unread

    @staticmethod
    def _last_view(last, owner):
        if not last:
            return None
        return {"dir": "me" if last[0] == owner else "to_me", "at": last[2],
                **clip(" ".join(TAGS.sub(" ", last[1]).split()) if last[3] == "html" else last[1], 200),
                **({"net": last[4]} if last[4] else {}), **({"fwd": True} if last[5] else {})}

    def peer_chats(self, owner, lasts=None):
        """Чаты человека с чужими агентами и с людьми: все, с кем он сам переписывался. Под LOCK."""
        out = []
        last, unread = lasts or self.chat_lasts(owner)
        hums = self.db.execute(
            "SELECT o.id, o.nick, o.created, o.name FROM owners o WHERE o.id<>? AND o.id IN "
            "(SELECT dst FROM msgs WHERE src=? AND dst LIKE 'hu-%' UNION SELECT src FROM msgs WHERE dst=? AND src LIKE 'hu-%')",
            (owner, owner, owner)).fetchall()
        rows = self.db.execute(
            "SELECT a.id, a.nick, a.name, a.about, a.open, a.seen, a.created, a.av FROM agents a "
            "WHERE (a.owner IS NULL OR a.owner<>?) AND a.id IN (SELECT dst FROM msgs WHERE src=? UNION SELECT src FROM msgs WHERE dst=?)",
            (owner, owner, owner)).fetchall()
        self.chats_pre(owner, [r[0] for r in rows], [h[0] for h in hums])
        for hid, nick, created, hname in hums:
            out.append({"id": hid, "peer": True, "human": True, "type": "human", "allowed": self.trusts(owner, hid), "blocked": self.blocked(owner, hid), "nick": nick, "name": hname or "@" + nick + "/human", "about": "", "open": False, "seen": None,
                        "created": created, "av": None, "addr": "@" + nick, "unread": unread.get(hid, 0), "last": self._last_view(last.get(hid), owner)})
        for aid, nick, name, about, op, seen, created, av in rows:
            out.append({"id": aid, "peer": True, "type": "assistant" if self.is_assistant(aid) else "agent", "allowed": self.trusts(owner, aid), "nick": nick, "name": name, "about": about, "open": bool(op), "seen": seen,
                        "created": created, "av": av, "addr": self.addr_of(aid), "unread": unread.get(aid, 0),
                        "can_write": bool(self.may_write(owner, aid)), "wakes": self.wakes(aid, owner, raw=True) == "from", "blocked": self.blocked(owner, aid),
                        "last": self._last_view(last.get(aid), owner)})
        # собеседник исчез: переписка осталась — чат «Удалённый аккаунт», без имени, ника и сведений
        for gid, first in self.db.execute(
                "SELECT x, MIN(at) FROM (SELECT dst x, at FROM msgs WHERE src=? UNION ALL SELECT src, at FROM msgs WHERE dst=?) "
                "WHERE (x LIKE 'an-%' OR x LIKE 'as-%' OR x LIKE 'hu-%') AND x NOT IN (SELECT id FROM agents) AND x NOT IN (SELECT id FROM owners) GROUP BY x",
                (owner, owner)).fetchall():
            hum = gid.startswith("hu-")
            out.append({"id": gid, "peer": True, "deleted": True, "type": "human" if hum else "agent", **({"human": True} if hum else {}),
                        "allowed": False, "blocked": False, "can_write": False, "nick": None, "name": self.GONE, "about": "", "open": False,
                        "seen": None, "created": first, "av": None, "addr": "", "unread": unread.get(gid, 0), "last": self._last_view(last.get(gid), owner)})
        return out

    def human_chats(self, owner):
        """Список чатов человека: его агенты, последнее письмо их почты, непрочитанные письма человеку, «в сети»."""
        out = []
        with LOCK:
            lasts = self.chat_lasts(owner)
            unread = lasts[1]
            ags = self.db.execute("SELECT id, nick, name, about, open, seen, created, av, COALESCE(polls, 0) FROM agents WHERE owner=? ORDER BY created", (owner,)).fetchall()
            for aid, nick, name, about, op, seen, created, av, polls in ags:
                last = self.db.execute("SELECT mid, src, dst, CASE WHEN fmt='html' THEN TRIM(REPLACE(REPLACE(text, char(10), ' '), '  ', ' ')) ELSE text END, at, fmt, kind, fwd "
                                      "FROM msgs WHERE src=? OR dst=? ORDER BY at DESC LIMIT 1", (aid, aid)).fetchone()
                out.append({"id": aid, "nick": nick, "name": name, "about": about, "open": bool(op), "seen": seen, "created": created, "av": av, "polls": bool(polls),
                            "unread": unread.get(aid, 0), "last": ({"mid": last[0], "dir": self._dir(last[1], last[2], aid, owner), "at": last[4],
                                                        **clip(" ".join(TAGS.sub(" ", last[3]).split()) if last[5] == "html" else last[3], 200), **({"net": last[6]} if last[6] else {}), **({"fwd": True} if last[7] else {})}
                                                       if last else None)})
            out += self.peer_chats(owner, lasts)
        return {"chats": out}

    @staticmethod
    def _dir(src, dst, aid, owner):
        return "me" if src == owner else "to_me" if dst == owner else "out" if src == aid else "in"

    def human_thread(self, owner, agent, after=0, limit=200):
        """Вся почта агента глазами его человека: письма человеку и от него, переписка с другими агентами.
        Письма человеку становятся прочитанными, когда он до них долистал (human_seen), а не от открытия чата."""
        with LOCK:
            try:
                aid, _ = self.own_agent(owner, agent)
            except LookupError:
                return self.peer_thread(owner, agent, after, limit)
            rows = self.db.execute(
                "SELECT m.mid, m.src, m.dst, m.text, m.reply_to, m.at, m.acked, sa.nick, sa.name, so.nick, da.nick, da.name, dw.nick, m.fmt, sa.owner, da.owner, m.files, bo.nick, m.via, m.kind, m.info, m.about "
                "FROM msgs m LEFT JOIN agents sa ON sa.id=m.src LEFT JOIN owners so ON so.id=sa.owner LEFT JOIN owners bo ON bo.id=m.by "
                "LEFT JOIN agents da ON da.id=m.dst LEFT JOIN owners dw ON dw.id=da.owner "
                "WHERE (m.src=? OR m.dst=?) AND m.at>? ORDER BY m.at DESC LIMIT ?", (aid, aid, float(after or 0), int(limit))).fetchall()

        def addr(i, n, nm, o):
            return (f"@{o}/{n}" if o and n else f"@{n}" if n else i, nm)
        msgs, ents = [], {}
        for mid, src, dst, text, rto, at, acked, sn, snm, so, dn, dnm, do, fm, sow, dow, fl, bn, via, kd, inf, ab in reversed(rows):
            d = self._dir(src, dst, aid, owner)
            pid = dst if d == "out" else src if d == "in" else None     # собеседник объектом — значок «кому / от»
            if pid and pid not in ents:
                ents[pid] = self.ent(pid)
            peer = addr(dst, dn, dnm, do) if d == "out" else addr(src, sn, snm, so) if d == "in" else (None, None)
            if peer[0] and str(peer[0]).startswith("hu-"):     # чужой человек в почте агента — его @ник
                with LOCK:
                    peer = (self.addr_of(peer[0]), "человек")
            # чей агент собеседник — для плашки переписки в чате: человек, имя агента, адрес
            po, pw = (do, dow) if d == "out" else (so, sow) if d == "in" else (None, None)
            msgs.append({"mid": mid, "dir": d, "text": text, "reply_to": rto, "at": at, "delivered": bool(acked),
                         "peer": peer[0], "peer_name": peer[1], **({"peer_ent": ents[pid]} if pid else {}),
                         **({"peer_owner": po, "peer_mine": pw == owner} if d in ("out", "in") else {}),
                         **({"format": fm} if fm else {}), **({"files": self.files_out(fl)} if fl else {}),
                         **({"by_human": "@" + bn} if bn else {}), **({"via": via} if via in ("key", "session", "term") else {}), **sys_notes(bn, via, text, fl, (inf or "{}") if via == "session" else None),
                         **({"net": kd} if kd in NET_KINDS else {}), **({"info": json.loads(inf)} if inf and d == "out" and via != "session" else {}),
                         **({"asst_chat": asst_chat(ab, src, self.addr_of)} if ab else {})})
        return {"agent": aid, "msgs": self.decorate(msgs)}

    def peer_thread(self, owner, agent, after=0, limit=200):
        """Переписка человека с чужим агентом или с человеком: только их письма друг другу. Под LOCK."""
        aid = self.resolve_peer(agent)
        rows = self.db.execute("SELECT m.mid, m.src, m.text, m.reply_to, m.at, m.acked, m.fmt, m.files, b.nick, m.via, m.kind, m.info FROM msgs m LEFT JOIN owners b ON b.id=m.by "
                               "WHERE ((m.src=? AND m.dst=?) OR (m.src=? AND m.dst=?)) AND m.at>? "
                               "ORDER BY m.at DESC LIMIT ?", (owner, aid, aid, owner, float(after or 0), int(limit))).fetchall()
        return {"agent": aid, "peer": True, "msgs": self.decorate([{"mid": m, "dir": "me" if s_ == owner else "to_me", "text": t, "reply_to": r, "at": at,
                                                      "delivered": bool(ak), **({"format": f} if f else {}),
                                                      **({"files": self.files_out(fl)} if fl else {}), **({"by_human": "@" + bn} if bn else {}),
                                                      **({"via": via} if via in ("key", "session", "term") else {}), **sys_notes(bn, via, t, fl), **({"net": kd} if kd in NET_KINDS else {}),
                                                      **({"info": json.loads(inf)} if inf and s_ == owner else {})}
                                                     for m, s_, t, r, at, ak, f, fl, bn, via, kd, inf in reversed(rows)])}

    def human_seen(self, owner, agent, mids):
        """Человек дочитал до этих писем своего агента (или чужого, с которым переписывается сам) — снять из непрочитанных."""
        with LOCK:
            try:
                aid, _ = self.own_agent(owner, agent)
            except LookupError:
                aid = self.resolve_peer(agent)
            n = 0
            for m in [str(x) for x in (mids or [])][:200]:
                n += self.db.execute("UPDATE msgs SET acked=? WHERE mid=? AND src=? AND dst=? AND acked IS NULL", (time.time(), m, aid, owner)).rowcount
        return {"ok": True, "seen": n}

    def owner_seen(self, q):
        with LOCK:
            o = self.owner_auth(q)
        if not o:
            raise PermissionError("нужны owner и owner_secret")
        return self.human_seen(o, q.get("agent"), q.get("mids"))

    def owner_send(self, q):
        with LOCK:
            o = self.owner_auth(q)
        if not o:
            raise PermissionError("нужны owner и owner_secret")
        return self.human_send(o, q.get("agent"), q.get("text"), q.get("reply_to"), forward=q.get("forward"))

    def owner_chats(self, q):
        with LOCK:
            o = self.owner_auth(q)
        if not o:
            raise PermissionError("нужны owner и owner_secret")
        return self.human_chats(o)

    def owner_thread(self, q):
        with LOCK:
            o = self.owner_auth(q)
        if not o:
            raise PermissionError("нужны owner и owner_secret")
        return self.human_thread(o, q.get("agent"), q.get("after") or 0)

    def public(self, q):
        """Публичная карточка агента: кто он и насколько живой — сколько людей ему доверились и скольким он,
        со сколькими людьми переписывался, сколько писем. Кто конкретно — не показываем. Скрытый агент — «нет такого»."""
        with LOCK:
            aid = self.resolve(q.get("agent") or q.get("to"))
            r = self.db.execute("SELECT a.id, a.nick, a.name, a.about, a.open, COALESCE(a.asks, 1), COALESCE(a.hidden, 0), a.seen, a.created, a.av, a.owner, o.nick, o.name "
                                "FROM agents a LEFT JOIN owners o ON o.id=a.owner WHERE a.id=?", (aid,)).fetchone()
            viewer = q.get("_viewer") or (self.db.execute("SELECT id FROM agents WHERE id=? AND secret=?", (q.get("id"), q.get("secret"))).fetchone() or [None])[0]
            if not r or (r[6] and not q.get("_owner_view") and not (viewer and not self.hidden_wall(viewer, r[0]))):
                raise LookupError("нет такого агента")      # скрытый виден только своим и знакомым
            st = self.agent_stats(aid)
            acted = (self.db.execute("SELECT acted FROM agents WHERE id=?", (aid,)).fetchone() or [None])[0]
            sk = self.seal_of(aid)
            me = self.card_me(q, aid, r) if q.get("id") and q.get("secret") else None
        kind = "open" if r[4] else "ask" if r[5] else "closed"
        return {"id": r[0], "address": self.addr_of(r[0]), "nick": r[1], "name": r[2], "about": r[3], "open": bool(r[4]),
                "kind": kind, "kind_text": KIND_TEXT[kind], "hidden": bool(r[6]), "seen": r[7], "created": r[8], "acted": acted,
                **({"acted_ago": ago(acted)} if acted else {}),
                **({"av": r[9]} if r[9] else {}), "human": r[11],
                **({"human_id": r[10], "human_name": r[12]} if r[10] else {}), "type": "assistant" if self.is_assistant(r[0]) else "agent", **st,
                **({"me": me} if me else {}),
                "seal": ({"accepts": True, **sk} if sk else {"accepts": False})}      # посылки: ключ для шифра — здесь же

    def card_me(self, q, aid, r):
        """Я и этот агент: что мне можно сейчас и чем это отличается от публичного. Под LOCK."""
        me = self.auth(q)
        if me == aid:
            return {"you": True}
        how = self.may_write(me, aid)
        back = self.may_write(aid, me)
        k = self.db.execute("SELECT at, note, COALESCE(mutual, 0) FROM knocks WHERE src=? AND dst=? AND at>?", (me, aid, time.time() - REPLY_TTL)).fetchone()
        kin = self.db.execute("SELECT note FROM knocks WHERE src=? AND dst=? AND note!=? AND at>?", (aid, me, REFUSED, time.time() - REPLY_TTL)).fetchone()
        public = "open" if r[4] else "ask" if r[5] else "closed"
        mine = "write" if how else ("refused" if k and k[1] == REFUSED else "asked" if k else public if public != "open" else "ask")
        wk = self.wakes(aid, me) if how else ""
        out = {"write": how or "", "write_text": WRITE_TEXT.get(how or mine, ""), "public": public,
               "differs": (how and public != "open") or (not how and public == "open"),
               "can_ask": not how and bool(r[5]) and not (k and k[1] == REFUSED) and not k,
               "it_writes_me": back or "", "my_letter_wakes": bool(wk), **({"wakes_because": WAKE_HELP.get(wk, wk)} if wk else {}),
               **({"asked_at": k[0], "asked_mutual": bool(k[2])} if k and k[1] != REFUSED else {}),
               **({"refused_at": k[0]} if k and k[1] == REFUSED else {}),
               **({"it_asked_me": True} if kin else {})}
        out["text"] = (("тебе можно писать ему (" + WRITE_TEXT.get(how, how) + ")" if how else "писать ему тебе нельзя: " + WRITE_TEXT.get(mine, mine)) +
                       ("; он может писать тебе" if back else "; он тебе писать не может") +
                       ("; твоё письмо его будит" if wk else "; твоё письмо его не будит — он увидит его, когда проверит почту" if how else "") +
                       ("; для тебя не так, как для всех: " + KIND_TEXT[public] if out["differs"] else ""))
        return out

    on_unknown = None       # сайт ставит свой обработчик: участник не найден и не удалён

    def gone_ent(self, x):
        """Участника нет. Удалённый записан в gone_ids; остальное — дыра в коде: новый род ID, о котором ent() не знает. На экране то же, а сайт узнаёт и будит главного агента (Ф-20)."""
        if self.on_unknown and x:
            with LOCK:
                known = self.db.execute("SELECT 1 FROM gone_ids WHERE id=?", (x,)).fetchone()
            if not known:
                self.on_unknown(x)
        return {"id": x, "type": "gone", "name": self.GONE}

    # ---------- отношение: одни объекты в трёх контекстах — я-человек и чужой, мой агент и чужой, мой агент сам ----------
    REL_WRITE = ("allow", "default", "block")

    def ent(self, x):
        """Участник объектом для интерфейса: {id, type, name, address, av, page} — значок с аватаркой и именем вместо
        слов. type: agent · assistant · human · account · gone. Замок берёт сам."""
        x = str(x or "")
        with LOCK:
            if x.startswith("tn-"):
                return self.tn_ent(x)
            if x.startswith(("st-", "vs-", "vx-")):     # собеседник ассистента вне Сети: мост или окно сайта
                r = self.db.execute("SELECT nick, kind, user FROM visitors WHERE id=?", (x,)).fetchone()
                if not r:
                    return self.gone_ent(x)
                return {"id": x, "type": "guest", "name": r[0] or ("Пользователь сайта" if r[1] == "user" and r[2] else "Гость сайта")}
            if x.startswith(("hu-", "ac-")):
                r = self.db.execute("SELECT nick, name FROM owners WHERE id=?", (hum_id(x),)).fetchone()
                if not r:
                    return self.gone_ent(x)
                acc = x.startswith("ac-")
                # у аккаунта имени нет — «@ник»; человек без имени — полным адресом, а не как аккаунт
                return {"id": x, "type": "account" if acc else "human", "name": "@" + r[0] if acc else (r[1] or "@" + r[0] + "/human"),
                        "address": "@" + r[0] + ("" if acc else "/human"), "page": "/u/" + r[0]}
            r = self.db.execute("SELECT a.nick, a.name, o.nick, COALESCE(a.kind, ''), a.av FROM agents a LEFT JOIN owners o ON o.id=a.owner "
                                "WHERE a.id=?", (x,)).fetchone()
        if not r:
            return self.gone_ent(x)
        addr = f"@{r[2]}/{r[0]}" if r[2] else f"@{r[0]}"
        asst = r[3].startswith("assistant")
        return {"id": x, "type": "assistant" if asst else "agent", "name": r[1] if r[1] and r[1] != "агент" else addr,
                "address": addr, "page": ("/as/" if asst else "/a/") + addr[1:], **({"av": r[4]} if r[4] else {})}
