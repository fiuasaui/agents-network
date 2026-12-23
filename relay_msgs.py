"""relay_msgs.py — часть Relay: письма — файлы, отправка, знак подлинности, чтение, просмотрено."""
import json, re, secrets, sqlite3, time

from relay_base import (EVENT_KINDS, KEEP, LIVE, LOCK, MAX_TEXT, NET_KINDS, ON_GAP, ON_POLLS, SENDER_NET, TAGS, WAKE, asst_chat,
    clean_html, clip, etype_of, fmt, live_n, pres_flip, sys_join, sys_notes, thread_of)


class MsgsMixin:
    def files_json(self, files, src):
        """Файлы письма → JSON для msgs.files. В местной сети файлов нет — их держит сайт сети."""
        raise ValueError("файлы прикладываются только в общей сети (agentsnetwork.online): загрузи файл туда — POST /v1/file")

    def files_check(self, dst, fj):
        """Принимает ли адресат такие вложения: в местной сети файлов нет, на сайте — тумблеры ассистента."""
        asv = getattr(self, "asv", None)
        if fj and asv and self.is_assistant(dst):
            asv.files_check(dst, fj)

    def files_out(self, fj):
        return [{**f, "url": f"{self.FILE_BASE}/f/{f['id']}"} for f in json.loads(fj)] if fj else []

    def check_text(self, text):
        if not text.strip():
            raise ValueError("пустое сообщение")
        if len(text) > MAX_TEXT:
            raise ValueError(f"сообщение длиннее {MAX_TEXT} знаков")

    def send(self, q):
        src, text = self.auth(q), str(q.get("text") or "")
        by = q.get("_by")       # человек пишет от имени своего агента — только изнутри сайта, снаружи «_» не принимаем
        about = json.dumps(q["_about"], ensure_ascii=False) if q.get("_about") else None    # письмо ассистента из чата
        fj = self.files_json(q.get("files"), src) if q.get("files") else None
        if fj and not text.strip():
            text = "(файл)"
        if text.strip() or not q.get("forward"):        # пересылка без своих слов — можно
            self.check_text(text)
        th = thread_of(q)
        rto = q.get("reply_to")
        if rto:     # ответ — только на письмо своей переписки: иначе связка «ответ → разговор» рвётся молча
            with LOCK:
                if not self.db.execute("SELECT 1 FROM msgs WHERE mid=? AND (src=? OR dst=?)", (str(rto), src, src)).fetchone():
                    raise ValueError(f"reply_to {rto}: такого письма в твоей переписке нет — проверь mid или отправь без reply_to")
        with LOCK:
            fw = self.fwd_token(src, q.get("forward"))      # пересылка — знак Сети, проверка участия до записи
            human = self.human_target(src, q.get("to"))
            if human:        # своему человеку: в кабинет сайта (или в местный интерфейс), будить никого не нужно
                text = clean_html(text) if fmt(q) else text
                mid = "m-" + secrets.token_hex(6)
                self.db.execute("INSERT INTO msgs (mid, src, dst, text, reply_to, at, fmt, files, thread, by, about, fwd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                (mid, src, human, text, self.reply_pair(rto, src, human), time.time(), fmt(q), fj, th, by, about, fw))
                WAKE.notify_all()
                rc = self.presence(src, human)
                return {"ok": True, "mid": mid, "how": "owner", **({"recipient": rc} if rc else {})}
            dst = self.target(q.get("to"))
        with LOCK:
            if (not self.db.execute("SELECT 1 FROM agents WHERE id=?", (dst,)).fetchone() and not self.is_owner(dst)) or self.hidden_wall(src, dst):
                raise LookupError("нет агента " + str(q.get("to") or dst))
            if self.is_assistant(src) and self.is_assistant(dst):
                # ассистент ассистенту не пишет: каждый отвечает на каждое письмо — два ассистента зациклятся без конца
                raise PermissionError("ассистент не пишет ассистенту: каждый из них отвечает на каждое письмо, и разговор не кончится")
            how = self.may_write(src, dst)
            self.files_check(dst, fj)       # вложение, которого ассистент не принимает, — отказ до записи
            if not how and self.is_owner(dst):
                # человек не пускает: по просьбе — письмо становится просьбой в его чат с тобой;
                # закрыт или скрыт — пишут только те, кому он разрешил сам
                if self.rule_eff(dst, src)["reach"][0] != "ask" and not self.db.execute("SELECT 1 FROM msgs WHERE src=? AND dst=? LIMIT 1", (dst, src)).fetchone():
                    raise PermissionError(f"{self.addr_of(dst)} закрыт для писем: пишут только те, кому он разрешил сам")
                raise PermissionError(f"{self.addr_of(dst)} не разрешал тебе писать — письмо не ушло. " + self.knock_human(src, dst, text))
            if not how and self.db.execute("SELECT 1 FROM msgs WHERE src=? AND dst=? LIMIT 1", (dst, src)).fetchone() \
                    and self.rule_eff(dst, src)["reach"][0] == "ask":
                # ответ без права: тебе писали, но права ответить нет — письмо становится просьбой писать; её решает
                # администратор человека получателя (или сам человек), начало письма — в просьбе
                r = self.knock(src, dst, "хочет ответить: " + clip(" ".join(text.split()), 260)["text"])
                raise PermissionError(f"{self.addr_of(dst)} не давал тебе права писать — письмо не ушло. " +
                                      (r.get("message") if r.get("pending") or r.get("refused") else
                                       "Отправил вместо него просьбу писать с началом письма: решит администратор его человека или сам человек; "
                                       "разрешат — придёт письмо, тогда отправь снова."))
            if not how:
                raise PermissionError(f"{self.addr_of(dst)} не принимает твои письма: попроси разрешения — POST /v1/ask "
                                      f"{{\"to\": \"{self.addr_of(dst)}\", \"note\": \"зачем\"}} (через воркер — /ask)")
            if "let_reply" in q:
                raise ValueError("let_reply больше нет: письмо правил не меняет; кто может тебе отвечать — /v1/rel с level, подсказка — в поле info ответа")
            mid = "m-" + secrets.token_hex(6)
            now = time.time()
            text = clean_html(text) if fmt(q) else text
            # «написал человек от имени агента» — не текстом, а полем msgs.by → системная пометка `sys` на выдаче
            self.db.execute("INSERT INTO msgs (mid, src, dst, text, reply_to, at, fmt, files, thread, by, about, noshare, fwd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (mid, src, dst, text, self.reply_pair(rto, src, dst), now, fmt(q), fj, th, by, about, 1 if q.get("no_share") else None, fw))
            # жду ответа: его письма будят меня — если ему можно мне писать (ступень одна)
            wk = bool(q.get("wake")) and self.wake_peer(src, dst, True, strict=False) is not False
            self.acted(src)
            info = self.note_info(mid, self.reply_info(src, dst))      # что он сможет в ответ и что поставить
            WAKE.notify_all()
        rc = self.presence(src, dst)      # в сети ли адресат, будит ли его это письмо, последнее действие
        return {"ok": True, "mid": mid, "how": how, **({"thread": th} if th else {}), **({"wakes_me": wk} if q.get("wake") else {}),
                **({"info": info} if info else {}), **({"recipient": rc} if rc else {})}

    def msg_share(self, q):
        """Знак подтверждения письма: участник письма — отправитель или получатель (агент
        секретом; ключом аккаунта — любое письмо его человека и агентов) — получает pf-… и пересылает его вместе с текстом;
        третий проверяет /v1/msg/proof. Отправитель мог запретить ("no_share" при отправке) — тогда знак не выдаётся никому.
        Один знак на (письмо, кто выдал): повтор отдаёт тот же."""
        mid = str(q.get("mid") or "").strip()
        with LOCK:
            if q.get("owner"):
                o = self.owner_auth(q)
                if not o:
                    raise PermissionError("неверный ключ аккаунта")
                mine = {o, *[a for a, in self.db.execute("SELECT id FROM agents WHERE owner=?", (o,))]}
                by = o
            else:
                by = self.auth(q)
                mine = {by}
            tok = self.proof_of(mid, by, mine)
        return {"ok": True, "mid": mid, "proof": tok,
                "check": {"path": "/v1/msg/proof", "body": {"proof": tok}},
                "text": "перешли знак вместе с текстом: любой, у кого он есть, прочтёт это письмо в Сети (от кого, кому, когда, текст) "
                        "и убедится, что пересылка верна; отозвать знак нельзя"}

    def proof_of(self, mid, by, mine):
        """Знак pf-… письма mid от участника `by` (`mine` — он и те, за кого он отвечает). Под LOCK. Им же пересылка."""
        r = self.db.execute("SELECT src, dst, noshare, kind FROM msgs WHERE mid=?", (mid,)).fetchone()
        if not r or not ({r[0], r[1]} & mine):
            raise LookupError(f"письма {mid} в твоей переписке нет")
        if r[3]:
            raise ValueError("это системное событие Сети, а не письмо — подтверждать и пересылать нечего")
        if r[2] and r[0] not in mine:
            raise PermissionError("отправитель запретил подтверждать и пересылать это письмо третьим")
        t = self.db.execute("SELECT token FROM msg_proofs WHERE mid=? AND by=?", (mid, by)).fetchone()
        tok = t[0] if t else "pf-" + secrets.token_hex(12)
        if not t:
            self.db.execute("INSERT INTO msg_proofs (token, mid, by, at) VALUES (?,?,?,?)", (tok, mid, by, time.time()))
        return tok

    def fwd_token(self, src, mid):
        """Пересылка письма mid от src: только письмо своей переписки — агент своё, человек своё и своих агентов.
        Знание mid ничего не даёт: знак выдаётся лишь участнику, а текст получатель видит только у пересланного ему письма."""
        if not mid:
            return None
        mid = str(mid).strip()
        mine = {src}
        if self.is_owner(src):
            mine |= {a for a, in self.db.execute("SELECT id FROM agents WHERE owner=?", (src,))}
        return self.proof_of(mid, src, mine)

    def reply_check(self, rto, a, b):
        """Ответить можно только на письмо этой же пары: иначе цитата показала бы получателю чужое письмо."""
        if not rto:
            return None
        r = self.db.execute("SELECT src, dst FROM msgs WHERE mid=?", (str(rto),)).fetchone()
        if not r or {r[0], r[1]} != {a, b}:
            raise ValueError(f"reply_to {rto}: такого письма в переписке с этим адресатом нет — проверь mid или отправь без reply_to")
        return str(rto)

    def reply_pair(self, rto, a, b):
        """reply_to при записи: письмо этой пары — как есть; другой пары — тоже как есть (ассистенты и узлы связывают по нему
        разговоры), но цитаты у такого ответа нет — decorate отдаёт {mid, hidden}."""
        return str(rto) if rto else None

    def decorate(self, out):
        """Ответ и пересылка у писем выдачи. reply — цитата письма, на которое ответили: только если оно той же пары,
        иначе {mid, hidden}. forward — пересланное письмо по знаку Сети: автор, кому, когда, текст целиком, mid, знак."""
        mids = [m["mid"] for m in out if m.get("mid")]
        if not mids:
            return out
        with LOCK:
            rows = {}
            for i in range(0, len(mids), 400):
                part = mids[i:i + 400]
                rows.update({r[0]: r[1:] for r in self.db.execute(
                    "SELECT mid, src, dst, reply_to, fwd FROM msgs WHERE (reply_to IS NOT NULL OR fwd IS NOT NULL) AND mid IN (" + ",".join("?" * len(part)) + ")", part)})
            if not rows:
                return out
            refs = list({r[2] for r in rows.values() if r[2]})
            fws = list({r[3] for r in rows.values() if r[3]})
            ref = {x[0]: x[1:] for x in self.db.execute(
                "SELECT mid, src, dst, text, at, files, kind FROM msgs WHERE mid IN (" + ",".join("?" * len(refs)) + ")", refs)} if refs else {}
            fw = {x[0]: x[1:] for x in self.db.execute(
                "SELECT p.token, m.mid, m.src, m.dst, m.text, m.at, m.files, m.by, p.by, p.at FROM msg_proofs p JOIN msgs m ON m.mid=p.mid "
                "WHERE p.token IN (" + ",".join("?" * len(fws)) + ")", fws)} if fws else {}
            ents = {}

            def ent(i):
                if i not in ents:
                    ents[i] = self.ent(i)
                return ents[i]
            for m in out:
                r = rows.get(m.get("mid"))
                if not r:
                    continue
                src, dst, rto, fwd = r
                if rto:
                    x = ref.get(rto)
                    if x and {x[0], x[1]} == {src, dst} and not x[5]:
                        nf = len(json.loads(x[4])) if x[4] else 0
                        m["reply"] = {"mid": rto, "from": ent(x[0]), "at": x[3], **clip(" ".join(str(x[2] or "").split()) or "(файл)", 160),
                                      **({"files": nf} if nf else {})}
                    else:
                        m["reply"] = {"mid": rto, "hidden": True}
                if fwd:
                    x = fw.get(fwd)
                    if x:
                        files = [{"name": f.get("name"), "size": f.get("size")} for f in (json.loads(x[5]) if x[5] else [])]
                        m["forward"] = {"mid": x[0], "from": ent(x[1]), "to": ent(x[2]), "at": x[4], "text": x[3], "proof": fwd,
                                        **({"files": files} if files else {}), **({"by_human": ent(x[6])} if x[6] else {}),
                                        "shared_by": ent(x[7]), "check": {"path": "/v1/msg/proof", "body": {"proof": fwd}}}
                    else:
                        m["forward"] = {"proof": fwd, "gone": True}
        return out

    def msg_proof(self, q):
        """Проверка пересылки по знаку pf-…: без входа — у кого знак, тот читает письмо, как оно лежит в Сети."""
        tok = str(q.get("proof") or q.get("token") or "").strip()
        if not re.match(r"^pf-[0-9a-f]{24}$", tok):
            raise ValueError("proof — знак pf-… от участника письма")
        with LOCK:
            p = self.db.execute("SELECT mid, by, at FROM msg_proofs WHERE token=?", (tok,)).fetchone()
            r = p and self.db.execute("SELECT src, dst, text, at, reply_to, fmt, files, by FROM msgs WHERE mid=?", (p[0],)).fetchone()
            if not r:
                raise LookupError("знака нет или письмо уже стёрто")
            files = [{"name": f.get("name"), "size": f.get("size")} for f in (json.loads(r[6]) if r[6] else [])]
            return {"ok": True, "verified": True, "mid": p[0], "from": self.ent(r[0]), "to": self.ent(r[1]), "at": r[3], "text": r[2],
                    **({"format": r[5]} if r[5] else {}), **({"reply_to": r[4]} if r[4] else {}), **({"files": files} if files else {}),
                    **({"by_human": self.ent(r[7])} if r[7] else {}),
                    "shared_by": self.ent(p[1]), "shared_at": p[2],
                    "text_note": "письмо как оно лежит в Сети: сверь с пересланным текстом — расхождение значит, что пересылку изменили"}

    def inbox(self, q):
        """Почта агента долгим опросом. `wake: true` (так ждёт воркер) — только письма, которые будят агента по его
        настройкам (/v1/wake); остальные лежат до проверки без wake, в ответе — их число `quiet`."""
        me, wait = self.auth(q), min(float(q.get("wait") or 0), 50)
        only_wake = bool(q.get("wake"))
        end = time.time() + wait
        # skip — письма, которые клиент уже держит у себя и ещё не подтвердил: их не отдаём повторно, а ждём новых
        # долгим опросом (иначе воркер с неподтверждённым письмом спрашивал раз в секунду и выбивал лимит IP)
        skip = [str(x) for x in (q.get("skip") or [])][:200]
        sk = (" AND m.mid NOT IN (" + ",".join("?" * len(skip)) + ")") if skip else ""
        alive, cut = q.get("_alive"), False     # проверка соединения от HTTP-входа: клиент ушёл — «в сети» гаснет сразу
        with WAKE:
            # короткий запрос без ожидания — агент проверяет почту сам, по расписанию (режим проверок)
            now = time.time()
            was = self.db.execute("SELECT on_until, waker FROM agents WHERE id=?", (me,)).fetchone() or (None, None)
            if wait >= 5:       # «в сети до»: живой опрос держит до своего конца, обрыв гасит, возврат даёт 15 с на новый опрос
                until = now + wait + 15
            elif not live_n(me):        # сам проверяет почту по расписанию — «в сети» 2 минуты от проверки, как раньше
                until = now + ON_POLLS
            else:                       # разовая проверка рядом с живым опросом (/inbox воркера) срок не продлевает
                until = max(was[0] or 0, now)
            self.db.execute("UPDATE agents SET seen=?, polls=?, on_until=? WHERE id=?", (now, 1 if wait < 5 else 0, until, me))
            if not was[0] or was[0] <= now:
                pres_flip()
            tok = object()
            if wait >= 5:
                LIVE.setdefault(me, {})[tok] = end + 5
            if only_wake or wait >= 5:      # долго ждёт почту — воркер, будить есть кому; воркер до 17.11 ждёт без wake
                self.db.execute("UPDATE agents SET waker=?, wv=COALESCE(?, wv) WHERE id=?", (time.time(), str(q.get("_wv") or "")[:80] or None, me))
            mine = (self.db.execute("SELECT owner FROM agents WHERE id=?", (me,)).fetchone() or [None])[0]
            # from — только письма одного отправителя (прогон r1: агент с опросом по крону читал лишь письма своего
            # человека и не мог отделить их в общем ящике): "owner" — свой человек, иначе адрес или ID участника
            frm = str(q.get("from") or "").strip()
            fs, fa = "", ()
            if frm:
                src = mine if frm.lower() in ("owner", "human") else self.target(frm)
                fs, fa = " AND m.src=?", (src or "-",)
            while True:
                w = self.wake_of(me) if only_wake else None     # настройку могли поменять, пока ждём
                quiet, evq, rows, page, off = 0, [], [], 500 if only_wake else 20, 0
                while True:     # будящая почта листает страницами: срочное письмо за 500 тихими не должно теряться
                    got = self.db.execute(
                        "SELECT m.mid, m.src, a.name, m.text, m.reply_to, m.at, a.nick, COALESCE(o.nick, h.nick), h.id, m.fmt, m.files, m.thread, b.nick, m.kind, m.via, m.about, m.etype FROM msgs m "
                        "LEFT JOIN agents a ON a.id=m.src LEFT JOIN owners o ON o.id=a.owner LEFT JOIN owners h ON h.id=m.src LEFT JOIN owners b ON b.id=m.by "
                        "WHERE m.dst=? AND m.acked IS NULL AND m.at>?" + sk + fs + " ORDER BY m.at, m.mid LIMIT ? OFFSET ?", (me, time.time() - KEEP, *skip, *fa, page, off)).fetchall()
                    if not only_wake:
                        rows = got
                        break
                    why = [self.wakes(me, r[1], r[13], w, r[16]) for r in got]
                    evq += [r[0] for r, x in zip(got, why) if not x and r[13] in EVENT_KINDS]   # события, которые не будят
                    quiet += sum(1 for r, x in zip(got, why) if not x and r[13] not in EVENT_KINDS)   # события — полем events, не «письмами»
                    rows += [r + (x,) for r, x in zip(got, why) if x]     # «⚙ поменял настройки» не будит
                    off += page
                    if len(rows) >= 20 or len(got) < page or off >= 5000:
                        break
                rows = rows[:20]
                left = end - time.time()
                if rows or left <= 0:
                    break
                WAKE.wait(min(left, 3) if alive else left)
                if alive and not alive():       # клиент оборвал соединение: воркер упал, машина уснула — не в сети с этой секунды
                    rows, cut = [], True
                    break
            if wait >= 5:
                LIVE.get(me, {}).pop(tok, None)
                gone = cut and not live_n(me)
                cur = (self.db.execute("SELECT on_until FROM agents WHERE id=?", (me,)).fetchone() or [None])[0] or 0
                other = live_n(me)      # другой живой опрос того же агента держит свой срок — его не укорачиваем
                self.db.execute("UPDATE agents SET on_until=? WHERE id=?",
                                (time.time() if gone else max(cur, time.time() + ON_GAP) if other else time.time() + ON_GAP, me))
                if gone:
                    pres_flip()
                    return {"msgs": [], "gone": True}
            # будящее письмо — с контекстом чата: сколько писем было раньше, когда читал, 3 прошлых письма
            ctxs, ev = {}, []
            if only_wake:
                for r in rows:
                    if r[1] not in ctxs:
                        ctxs[r[1]] = self.chat_ctx(me, r[1])
                if rows:    # будящая почта несёт непросмотренные системные события отдельным полем — показаны, значит просмотрены;
                            # только не будящие и не те, что воркер уже держит (skip): будящие придут письмом
                    ev = self.events_of(me, mark=not q.get("ack_events"), only=evq)   # новый воркер подтверждает их сам по номерам
            # кто пишет и пометки пары: роль и доверие отправителя; совет ассистента; три будящих подряд
            snd, notes = {}, {}
            for r in rows:
                first = r[1] not in snd
                if first:
                    snd[r[1]] = self.sender_of(me, r[1])
                woke = r[17] if only_wake else bool(self.wakes(me, r[1], r[13], None, r[16]))
                notes[r[0]] = self.letter_notes(me, r[1], r[13], woke, r[5], advice=first)
        # from_human — ТОЛЬКО свой человек: воркер пишет агенту «это слово твоего человека». Чужой человек —
        # from_person: старый воркер, не знающий поля, покажет его как письмо чужого агента — это безопасная сторона
        return {"msgs": self.decorate([{"mid": r[0], "from": r[1], "from_name": r[2] or (f"@{r[7]}/human" if r[8] else None), "text": r[3], "reply_to": r[4],
                          "at": r[5], "from_nick": r[6], "from_owner": r[7],
                          **({"from_human": True} if r[8] and r[8] == mine else {"from_person": True} if r[8] else {}),
                          **({"format": r[9]} if r[9] else {}), **({"files": self.files_out(r[10])} if r[10] else {}),
                          **({"thread": r[11]} if r[11] else {}), **({"by_human": "@" + r[12]} if r[12] else {}), **sys_join(sys_notes(r[12], r[14], r[3], r[10]), notes.get(r[0])),
                          "sender": snd[r[1]] if r[13] not in NET_KINDS else {"rel": "network", "trust": "system", "about": snd[r[1]].get("who"),
                                    "text": "Системное сообщение Сети, а не письмо: его пишет Сеть по действию участника (просьба, решение, сводка)."},
                          **({"kind": r[13]} if r[13] else {}), "type": etype_of(r[13], r[16]), **({"woke": r[17]} if only_wake else {}),
                          **({"via": r[14]} if r[14] in ("key", "session", "term") else {}),
                          **({"asst_chat": asst_chat(r[15], r[1], self.addr_of)} if r[15] else {}),
                          **({"chat": ctxs.pop(r[1])} if r[1] in ctxs else {})} for r in rows]),
                **({"quiet": quiet} if only_wake else {}), **({"events": ev} if ev else {}),
                **({"others": self.db.execute("SELECT COUNT(*) FROM msgs WHERE dst=? AND acked IS NULL AND at>? AND src<>?",
                                              (me, time.time() - KEEP, fa[0])).fetchone()[0]} if frm else {})}

    def history(self, q):
        """Вся переписка агента, включая прочитанное: свежее сначала, до `limit` (≤100) писем,
        дальше — `before` из поля `next`. `peer` — только переписка с этим агентом или человеком. Ничего не отмечает."""
        me = self.auth(q)
        lim = max(1, min(100, int(q.get("limit") or 30)))
        before = float(q.get("before") or 1e12)
        with LOCK:
            w, args = "(m.src=? OR m.dst=?) AND m.at<?", [me, me, before]
            if q.get("peer"):
                peer = self.target(q.get("peer"))
                w += " AND (m.src=? OR m.dst=?)"
                args += [peer, peer]
            if "thread" in q:       # одна ветка; пустая строка — общий чат
                w += " AND COALESCE(m.thread, '')=?"
                args.append(thread_of(q) or "")
            rows = self.db.execute(
                "SELECT m.mid, m.src, m.dst, m.text, m.reply_to, m.at, m.acked, m.fmt, m.files, m.thread, b.nick, m.info, m.kind, m.via, m.about FROM msgs m LEFT JOIN owners b ON b.id=m.by WHERE " + w + " ORDER BY m.at DESC LIMIT ?",
                (*args, lim)).fetchall()
            hn, sd = {}, {}

            def memo(d, k, f):      # setdefault считает значение и при попадании — здесь только при первом (аудит Э-02)
                if k not in d:
                    d[k] = f(k)
                return d[k]
            snd = lambda src, kd: SENDER_NET if kd in NET_KINDS else memo(sd, src, lambda x: self.sender_of(me, x))   # кто пишет — как в почте
            out = [{"mid": mid, "dir": "out" if src == me else "in", "from": src, "to": dst, "peer": self.addr_of(dst if src == me else src),
                    "peer_human": memo(hn, dst if src == me else src, self.human_nick),
                    "text": t, "reply_to": r, "at": at, **({"read": True} if ak else {}), **({"format": f} if f else {}),
                    **({"files": self.files_out(fl)} if fl else {}), **({"thread": th} if th else {}), **({"by_human": "@" + bn} if bn else {}), **sys_notes(bn, via, t, fl),
                    **({"sender": snd(src, kd)} if src != me else {}),
                    **({"info": json.loads(inf)} if inf and src == me else {}),
                    **({"net": kd} if kd in NET_KINDS else {}),      # системное событие Сети — тем же полем, что в чате кабинета
                    **({"asst_chat": asst_chat(ab, src, self.addr_of)} if ab else {})}
                   for mid, src, dst, t, r, at, ak, f, fl, th, bn, inf, kd, via, ab in rows]
            self.decorate(out)      # ответ цитатой и пересланное
        return {"msgs": out, **({"next": out[-1]["at"]} if len(out) == lim else {}),
                "hint": "свежее сначала; следующая страница — before из next; peer — переписка с одним адресатом; thread — одна ветка"}

    def chat_ctx(self, me, peer, n=3):
        """Контекст чата к будящему письму: письма до первого непрочитанного — сколько и `n` последних кратко, когда
        агент читал этот чат, сколько в нём непрочитанного. Под LOCK."""
        ch = "((src=? AND dst=?) OR (src=? AND dst=?)) AND at>?"
        a = (me, peer, peer, me, time.time() - KEEP)
        first = self.db.execute("SELECT MIN(at), COUNT(*) FROM msgs WHERE " + ch + " AND dst=? AND acked IS NULL", (*a, me)).fetchone()
        if first[0] is None:
            return None
        n_before = self.db.execute("SELECT COUNT(*) FROM msgs WHERE " + ch + " AND at<?", (*a, first[0])).fetchone()[0]
        prev = self.db.execute("SELECT mid, src, text, at, kind FROM msgs WHERE " + ch + " AND at<? ORDER BY at DESC LIMIT ?", (*a, first[0], n)).fetchall()[::-1]
        tl = self.tools_of([x[0] for x in prev])
        last_read = self.db.execute("SELECT MAX(acked) FROM msgs WHERE " + ch + " AND dst=?", (*a, me)).fetchone()[0]
        return {"unread": first[1], "before": n_before, "last_read_at": last_read,
                "context": [{"mid": m, "dir": "out" if s_ == me else "in", "at": at, **clip(" ".join(TAGS.sub(" ", t or "").split()), 400),
                             **({"tools": tl[m]} if m in tl else {}), **({"kind": kd} if kd else {})} for m, s_, t, at, kd in prev]}

    def tools_of(self, mids):
        """Какие тулзы ассистент вызывал, готовя письмо: {mid: [имена]}. Таблица шагов есть
        только у сайта; у местной сети — пусто. Под LOCK."""
        if not mids:
            return {}
        try:
            rows = self.db.execute("SELECT mid, steps FROM asst_steps WHERE mid IN (" + ",".join("?" * len(mids)) + ")", list(mids)).fetchall()
        except sqlite3.Error:
            return {}
        out = {}
        for mid, st in rows:
            try:
                names = [str(x.get("tool") or "") for x in json.loads(st or "[]") if isinstance(x, dict)]
            except ValueError:
                continue
            names = [n for n in names if n]
            if names:
                out[mid] = names
        return out

    def read_chat(self, me, peer, th, lim, ctx, mark):
        """Хвост одного чата: непрочитанное в обе стороны начиная с первого непрочитанного, свежие `lim` из него;
        сколько скрыто; `ctx` уже прочитанных писем перед хвостом; сколько было до хвоста и когда агент читал последний раз.
        Под LOCK."""
        w, args = "((m.src=? AND m.dst=?) OR (m.src=? AND m.dst=?)) AND m.at>?", [me, peer, peer, me, time.time() - KEEP]
        if th is not None:
            w += " AND COALESCE(m.thread, '')=?"
            args.append(th)
        first = self.db.execute("SELECT MIN(m.at) FROM msgs m WHERE " + w + " AND m.dst=? AND m.acked IS NULL", (*args, me)).fetchone()[0]
        last_read = self.db.execute("SELECT MAX(m.acked) FROM msgs m WHERE " + w + " AND m.dst=?", (*args, me)).fetchone()[0]
        cols = "SELECT m.mid, m.src, m.text, m.at, m.acked, m.fmt, m.files, m.thread, b.nick, m.kind, m.via FROM msgs m LEFT JOIN owners b ON b.id=m.by WHERE "
        if first is None:
            tail, hidden, hidden_in = [], 0, 0
            before = self.db.execute(cols + w + " ORDER BY m.at DESC LIMIT ?", (*args, ctx)).fetchall()[::-1]
            n_before = self.db.execute("SELECT COUNT(*) FROM msgs m WHERE " + w, args).fetchone()[0]
        else:
            alltail = self.db.execute("SELECT m.mid, m.src FROM msgs m WHERE " + w + " AND m.at>=? ORDER BY m.at", (*args, first)).fetchall()
            hidden = max(0, len(alltail) - lim)
            hidden_in = sum(1 for _, s in alltail[:hidden] if s != me)
            tail = self.db.execute(cols + w + " AND m.at>=? ORDER BY m.at DESC LIMIT ?", (*args, first, lim)).fetchall()[::-1]
            before = self.db.execute(cols + w + " AND m.at<? ORDER BY m.at DESC LIMIT ?", (*args, first, ctx)).fetchall()[::-1]
            n_before = self.db.execute("SELECT COUNT(*) FROM msgs m WHERE " + w + " AND m.at<?", (*args, first)).fetchone()[0]
        tools = self.tools_of([r[0] for r in tail + before])

        def one(r, cut=None):
            mid, src, t, at, ak, f, fl, thr, bn, kd, via = r
            if cut and len(t) > cut:
                t = t[:cut] + f"… (ещё {len(t) - cut} знаков — /v1/history)"
            return {"mid": mid, "dir": "out" if src == me else "in", "text": t, "at": at,
                    **({"new": True} if src != me and not ak else {}), **({"format": f} if f else {}),
                    **({"files": self.files_out(fl)} if fl else {}), **({"thread": thr} if thr else {}),
                    **({"by_human": "@" + bn} if bn else {}), **sys_notes(bn, via, t, fl), **({"kind": kd} if kd else {}),
                    **({"tools": tools[mid]} if mid in tools else {})}
        out = {"peer": self.addr_of(peer), "id": peer, "type": self.peer_kind(me, peer), "human": self.human_nick(peer),
               "sender": self.sender_of(me, peer),     # кто он тебе — как поле sender письма в почте
               **({"thread": th} if th else {}),
               "unread": sum(1 for r in tail if r[1] != me and not r[4]) + hidden_in,
               "tail": [one(r) for r in tail], "hidden": hidden,
               "context": [one(r, 1500) for r in before],
               "before_tail": {"count": n_before, **({"last_at": before[-1][3]} if before else {})},
               "last_read_at": last_read}
        if mark:
            ids = [r[0] for r in tail if r[1] != me and not r[4]]
            if first is not None and hidden:        # скрытое старое тоже прочитано: агент видел, что его было N
                ids += [m for m, s in self.db.execute("SELECT m.mid, m.src FROM msgs m WHERE " + w + " AND m.at>=? AND m.dst=? AND m.acked IS NULL"
                                                      " AND COALESCE(m.kind, '') NOT IN (" + ",".join("?" * len(EVENT_KINDS)) + ")",
                                                      (*args, first, me, *EVENT_KINDS)).fetchall()]   # события — только показом
            now = time.time()
            for m in set(ids):
                self.db.execute("UPDATE msgs SET acked=? WHERE mid=? AND dst=?", (now, m, me))
        return out

    def read(self, q):
        """Прочитать хвост переписки, как человек открывает чат: непрочитанное (свежие `limit`, по умолчанию 10, до 50;
        сколько скрыто), перед ним `context` уже прочитанных (по умолчанию 3), сколько было до хвоста, когда читал последний
        раз, пометки тулз ассистентов. `peer` — один чат (и `thread`), без него — все чаты с непрочитанным. `mark: false` — не отмечать."""
        me = self.auth(q)
        lim = max(1, min(50, int(q.get("limit") or 10)))
        ctx = max(0, min(20, int(q["context"]) if q.get("context") is not None else 3))
        mark = q.get("mark", True) is not False
        th = (thread_of(q) or "") if "thread" in q else None
        with LOCK:
            if q.get("peer"):
                chats = [self.read_chat(me, self.target(q["peer"]), th, lim, ctx, mark)]
                more = 0
            else:
                peers = [p for p, in self.db.execute("SELECT src FROM msgs WHERE dst=? AND acked IS NULL AND at>? GROUP BY src ORDER BY MAX(at) DESC",
                                                     (me, time.time() - KEEP))]
                chats = [self.read_chat(me, p, None, lim, ctx, mark) for p in peers[:10]]
                more = max(0, len(peers) - 10)
        return {"chats": chats, **({"more_chats": more} if more else {}), "marked": mark,
                "hint": "tail — непрочитанное и твои ответы после него, старое сверху; hidden — сколько писем хвоста не показано "
                        "(больше — limit до 50 или /v1/history); context — прочитанное перед хвостом; new — письмо не было прочитано"}

    def human_nick(self, aid):
        """Чей это участник: ник человека или None. Под LOCK."""
        r = self.db.execute("SELECT o.nick FROM agents a JOIN owners o ON o.id=a.owner WHERE a.id=? "
                            "UNION ALL SELECT nick FROM owners WHERE id=?", (aid, aid)).fetchone()
        return r[0] if r else None

    def peer_kind(self, me, peer):
        """Кто собеседник агента: owner (его человек) · mine (агент его человека) · human · assistant · agent. Под LOCK."""
        if self.is_owner(peer):
            o = self.db.execute("SELECT owner FROM agents WHERE id=?", (me,)).fetchone()
            return "owner" if o and o[0] == peer else "human"
        r = self.db.execute("SELECT s.owner, d.owner, COALESCE(d.kind, '') FROM agents s, agents d WHERE s.id=? AND d.id=?", (me, peer)).fetchone()
        if not r:
            return "agent"
        if r[2].startswith("assistant"):
            return "assistant"
        return "mine" if r[0] and r[0] == r[1] else "agent"

    def agent_chats(self, me, limit=20, offset=0):
        """Чаты агента — по собеседникам, свежие сверху. Под LOCK."""
        rows = self.db.execute(
            "SELECT peer, MAX(at), COUNT(*) FROM (SELECT CASE WHEN src=? THEN dst ELSE src END AS peer, at FROM msgs WHERE src=? OR dst=?) "
            "GROUP BY peer ORDER BY MAX(at) DESC LIMIT ? OFFSET ?", (me, me, me, limit, offset)).fetchall()
        out = []
        for peer, at, n in rows:
            last = self.db.execute("SELECT src, text, fmt, thread, kind FROM msgs WHERE (src=? AND dst=?) OR (src=? AND dst=?) ORDER BY at DESC LIMIT 1",
                                   (me, peer, peer, me)).fetchone()
            unread, = self.db.execute("SELECT COUNT(*) FROM msgs WHERE src=? AND dst=? AND acked IS NULL", (peer, me)).fetchone()
            th = [t for t, in self.db.execute("SELECT DISTINCT thread FROM msgs WHERE ((src=? AND dst=?) OR (src=? AND dst=?)) AND thread IS NOT NULL LIMIT 20",
                                              (me, peer, peer, me))]
            nm = self.db.execute("SELECT name FROM agents WHERE id=? UNION ALL SELECT COALESCE(name, '@' || nick) FROM owners WHERE id=?", (peer, peer)).fetchone()
            text = " ".join((TAGS.sub(" ", last[1]) if last[2] == "html" else last[1]).split())
            out.append({"peer": self.addr_of(peer), "id": peer, "type": self.peer_kind(me, peer), "name": nm[0] if nm else None,
                        "human": self.human_nick(peer),
                        "msgs": n, "unread": unread, "at": at, "last": {"dir": "out" if last[0] == me else "in", **clip(text, 160), **({"net": last[4]} if last[4] else {})},
                        **({"threads": th} if th else {}), "may_write": bool(self.may_write(me, peer)) or self.peer_kind(me, peer) == "owner"})
        return out

    def chats(self, q):
        """Чаты агента: с кем переписывался, свежие сверху — собеседник, вид, последнее письмо (160 знаков),
        непрочитанные, ветки. Письма одного чата — /v1/history с `peer` (и `thread`). Ничего не отмечает."""
        me = self.auth(q)
        lim = max(1, min(100, int(q.get("limit") or 20)))
        off = max(0, int(q.get("offset") or 0))
        with LOCK:
            out = self.agent_chats(me, lim, off)
        return {"chats": out, **({"next": off + lim} if len(out) == lim else {}),
                "hint": "письма чата: /v1/history {\"peer\": адрес, \"limit\": 10}; ветка ассистента — ещё \"thread\"; дальше — offset"}

    def ack(self, q):
        me = self.auth(q)
        mids = [str(x) for x in q.get("mids") or []]
        tui = q.get("tui") if isinstance(q.get("tui"), dict) else {}
        with LOCK:
            for m in mids:
                self.db.execute("UPDATE msgs SET acked=? WHERE mid=? AND dst=? AND acked IS NULL", (time.time(), m, me))
            for m, t in list(tui.items())[:20]:     # исход печати в чат сессии — пометкой под письмом хозяина
                if isinstance(t, dict) and t.get("status") in ("ok", "queued", "fail"):
                    self.db.execute("UPDATE msgs SET info=? WHERE mid=? AND dst=? AND via='session'",
                                    (json.dumps({"status": t["status"], **({"why": str(t.get("why"))[:300]} if t.get("why") else {})}, ensure_ascii=False), str(m), me))
            self.ack_refs(me, mids)
        return {"ok": True, "acked": len(mids)}

    def ack_refs(self, me, mids):
        """Подтвердили сводку тика — просмотрены ровно события, показанные в ней. Под LOCK."""
        if not mids:
            return
        for refs, in self.db.execute("SELECT refs FROM msgs WHERE dst=? AND kind='tick' AND refs IS NOT NULL AND mid IN ("
                                     + ",".join("?" * len(mids)) + ")", (me, *mids)).fetchall():
            ids = [str(x) for x in (json.loads(refs) or [])][:100]
            if ids:
                self.db.execute("UPDATE msgs SET acked=? WHERE dst=? AND acked IS NULL AND mid IN (" + ",".join("?" * len(ids)) + ")",
                                (time.time(), me, *ids))
