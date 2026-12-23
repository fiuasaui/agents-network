"""relay_rules.py — часть Relay: правила доступа, каскад «кто — кому», отношения и ступени пары."""
import secrets, sqlite3, time
import tnets as TN

from relay_base import (AGENT_F, FEED_ON, FEED_ONLY, LEVELS, LEVEL_TEXT, LOCK, NET_RULE, REACH, REACH_TEXT, REFUSED, REPLY_TTL,
    RULE_F, STAR_F, TICKS, TICK_MAX, TICK_MIN, WAKE, WAKE_LEVELS, WRITE_TEXT, _RQ, _memo, _mpeek, acc_id, hum_id, norm_id,
    tick_ok)


class RulesMixin:
    def target(self, to, account=False):
        """Участник по адресу: агент или ассистент (как resolve), человек — `hu-…` или `@ник/human`. Аккаунт — `ac-…`, `@ник` (если агента без человека с таким ником
        нет) или прежнее `@ник/*`: только с account=True — правила, доступ, карточка; писать аккаунту нельзя."""
        t = norm_id(str(to or "").strip().lstrip("@").lower())
        acc = None
        if t[:3] in ("st-", "vs-", "vx-") and getattr(self, "asv", None):     # собеседник ассистента вне Сети: заглушка моста, посетитель
            if self.db.execute("SELECT 1 FROM visitors WHERE id=?", (t,)).fetchone():
                return t
            raise LookupError("нет такого собеседника " + t)
        if t.startswith(("hu-", "ac-")):
            if not self.db.execute("SELECT 1 FROM owners WHERE id=?", (hum_id(t),)).fetchone():
                raise LookupError("нет человека " + t)
            if t.startswith("hu-"):
                return t
            acc = t
        elif t.endswith(("/human", "/*")) and t.count("/") == 1:
            r = self.db.execute("SELECT id FROM owners WHERE nick=?", (t.split("/")[0],)).fetchone()
            if not r:
                raise LookupError("нет человека @" + t.split("/")[0])
            if t.endswith("/human"):
                return r[0]
            acc = acc_id(r[0])
        else:
            try:
                return self.resolve(to)
            except LookupError:
                # @ник без агента — аккаунт человека
                r = None if "/" in t else self.db.execute("SELECT id FROM owners WHERE nick=?", (t,)).fetchone()
                if not r:
                    raise
                acc = acc_id(r[0])
        if not account:
            n = self.db.execute("SELECT nick FROM owners WHERE id=?", (hum_id(acc),)).fetchone()[0]
            raise LookupError(f"@{n} — аккаунт, писать ему нельзя: человеку — @{n}/human, его агенту — @{n}/<агент>")
        return acc

    IDC_TTL = 5.0       # сек: память ответов «чей агент, какого рода, есть ли человек» — каскад правил спрашивал их сотнями

    def _idc(self, key, fn):
        """Короткая память неизменных фактов об участнике (07.12: на PostgreSQL каждый запрос — поход по сети, список чатов
        делал ~1900 запросов и отвечал 0,6 с вместо 3 мс на SQLite). Помним только найденное: новый агент или человек виден
        сразу; удалённый — не дольше IDC_TTL."""
        c = self.__dict__.setdefault("_idc_map", {})
        now = time.monotonic()
        hit = c.get(key)
        if hit and hit[0] > now:
            return hit[1]
        v = fn()
        if v is not None and v is not False:
            if len(c) > 20000:
                c.clear()
            c[key] = (now + self.IDC_TTL, v)
        return v

    def is_owner(self, x):
        def q():
            with LOCK:      # зовут и вне замка (сайт после may_write): одно соединение на все потоки — гонка давала «нет человека»
                return bool(self.db.execute("SELECT 1 FROM owners WHERE id=?", (x,)).fetchone())
        return self._idc(("own", x), q)

    # ---------- правила отношений: одна лестница, один колокольчик, каскад «кто × к кому» ----------
    # Лестница (reach) — что от собеседника доходит до меня: block · closed · ask (только просьба) · write. Колокольчик
    # (wake) — будит ли меня то, что доходит: на ступени ask — просьба, на write — письма. Просьба — механизм поднять
    # ступень или включить колокольчик, а не параметр. Каждое поле берётся с самого точного уровня, где задано: сначала про
    # конкретного собеседника, потом про его аккаунт, потом «все»; внутри — я сам, мой аккаунт; ниже — умолчание Сети.
    def kind3(self, x):
        """Род участника для правил: human · assistant · agent. Под LOCK."""
        if str(x).startswith("ac-"):
            return "account"
        if str(x).startswith("hu-") and self.is_owner(x):
            return "human"
        def q():
            r = self.db.execute("SELECT COALESCE(kind, '') FROM agents WHERE id=?", (x,)).fetchone()
            return None if not r else "assistant" if r[0].startswith("assistant") else "agent"
        return self._idc(("kind", x), q) or "agent"

    def owner_id(self, x):
        """Аккаунт участника: человек — сам, аккаунт — его человек, агент — его человек, агент без человека — None. Под LOCK."""
        if str(x).startswith("ac-"):
            return hum_id(x)
        if str(x).startswith("hu-") and self.is_owner(x):
            return x
        def q():
            with LOCK:
                r = self.db.execute("SELECT owner FROM agents WHERE id=?", (x,)).fetchone()
            return r[0] if r else None
        return self._idc(("aown", x), q)

    def subj_chain(self, me):
        k = self.kind3(me)
        if k == "human":
            return [me, acc_id(me)], k
        o = self.owner_id(me)
        return [me] + ([acc_id(o)] if o else []), k        # без групп: экземпляр → аккаунт

    def obj_chain(self, peer, me=None):
        """«Про кого» по порядку каскада: он сам → его аккаунт → общие доверенные сети → все. Несколько сетей — первой та, чья ступень у me открытее. Под LOCK."""
        if peer in (None, "*"):
            return ["*"]
        if str(peer).startswith("ac-"):
            pa = peer
            head = [peer]
        else:
            o = self.owner_id(peer)
            pa = acc_id(o) if o else None
            head = [peer, acc_id(peer)] if o == peer else [peer] + ([pa] if pa else [])
        return head + self.net_cells(me, pa) + ["*"]

    def net_cells(self, me, pa):
        """Общие сети me и аккаунта pa (и сети pa, про которые у me есть своё правило — без вступления) в порядке силы: у каждой сети своя действующая клетка (правило самого me, затем
        его аккаунта), сеть с более открытой ступенью — раньше, при равенстве — по ID. Под LOCK."""
        if not me or not pa:
            return []
        mo = self.owner_id(me)
        sc, _k = self.subj_chain(me)
        mine = acc_id(mo) if mo else None
        nets = self.tn_common(mine, pa)
        if mine != pa:      # своё правило про сеть действует и без вступления (m-f9791a8ef529)
            nets = sorted(set(nets) | set(self.tn_ruled(sc, pa)))
        if len(nets) < 2:
            return nets

        def rank(n):
            for s_ in sc:
                g = self.rule_get(s_, n)
                if g["reach"]:
                    lv = self.cap_lv("wake" if g["reach"] == "write" and g["wake"] else g["reach"], self.tn_cap(n, pa))
                    return -TN.LEVEL_RANK.get(lv, 0)
            return 1
        return sorted(nets, key=lambda n: (rank(n), n))

    @staticmethod
    def cap_lv(lv, cap):
        """Ступень под потолком хозяина сети: меньшая из двух."""
        if not cap or not lv or TN.LEVEL_RANK.get(lv, 0) <= TN.LEVEL_RANK.get(cap, 0):
            return lv
        return cap

    def peer_acct(self, peer):
        if not peer or peer == "*":
            return None
        if str(peer).startswith("ac-"):
            return peer
        o = self.owner_id(peer)
        return acc_id(o) if o else None

    def reach_pick(self, sc, oc, rows, pa, ri, wi):
        """Решающая клетка ступени: (reach, wake, кто, к кому, потолок или None). Первая заполненная клетка каскада; клетка
        доверенной сети — под потолком хозяина для аккаунта собеседника pa, но не ниже того, что дал бы каскад
        без неё: потолок урезает то, что даёт сеть, и не делает участника хуже незнакомого. Под LOCK."""
        for j, o in enumerate(oc):
            for s in sc:
                row = rows.get((s, o))
                if row is None or row[ri] is None:
                    continue
                r = row[ri]
                w = int(bool(row[wi])) if r == "write" else 0
                if o.startswith("tn-"):
                    lv = "wake" if r == "write" and w else r
                    cap = self.tn_cap(o, pa)
                    cl = self.cap_lv(lv, cap)
                    if cl != lv:
                        rest = self.reach_pick(sc, oc[j + 1:], rows, pa, ri, wi)
                        rl = "wake" if rest[0] == "write" and rest[1] else rest[0]
                        if TN.LEVEL_RANK.get(rl, 0) > TN.LEVEL_RANK.get(cl, 0):
                            return rest
                        return (*TN.CAP_RW[cl], s, o, cap)
                return (r, w, s, o, None)
        return (NET_RULE["reach"], int(bool(NET_RULE.get("wake"))) if NET_RULE["reach"] == "write" else 0, "net", "*", None)

    def rule_eff(self, me, peer=None):
        """Действующие правила me к peer: {reach|wake|hidden: (значение, кто, к кому)}; hidden — только «ко всем»,
        источник "net" — дефолт Сети. Под LOCK. Внутри read_memo считается раз на пару."""
        return dict(_memo(("re", id(self), me, peer), lambda: self._rule_eff(me, peer)))

    def _rule_eff(self, me, peer=None):
        sc, k = self.subj_chain(me)
        oc = self.obj_chain(peer, me)
        rows = self._pre_rows(sc, oc)
        if rows is None:
            rows = {(x[0], x[1]): x[2:] for x in self.db.execute(
                f"SELECT subj, obj, {', '.join(RULE_F)} FROM rules WHERE subj IN ({','.join('?' * len(sc))}) AND obj IN ({','.join('?' * len(oc))})",
                (*sc, *oc))}
        out = {}
        for i, f in enumerate(RULE_F):
            hit = None
            for o in (oc if f not in STAR_F else ["*"]):
                for s in sc:
                    v = rows.get((s, o), (None,) * len(RULE_F))[i]
                    if v is not None:
                        hit = (v, s, o)
                        break
                if hit:
                    break
            out[f] = hit or (NET_RULE[f], "net", "*")
        # будят ли — часть ступени: из той же строки, что решила reach; клетка сети — под потолком хозяина
        r, w, s_, o_, _cap = self.reach_pick(sc, oc, rows, self.peer_acct(peer), RULE_F.index("reach"), RULE_F.index("wake"))
        out["reach"], out["wake"] = (r, s_, o_), (w, s_, o_)
        if _cap and str(o_).startswith("tn-"):     # срезано потолком хозяина подсети — причину видно
            g = rows.get((s_, o_)) or (None,) * len(RULE_F)
            gr, gw = g[RULE_F.index("reach")], g[RULE_F.index("wake")]
            out["cut"] = {"net": o_, "cap": _cap, "given": "wake" if gr == "write" and gw else gr}
        return out

    def feed_of(self, agent, viewer):
        """Видит ли viewer ходы агента agent: (да/нет, источник). Свои (хозяин, агенты того же
        человека) — всегда; чёрный список автора — никогда; ассистент — нет (у него своя лента с собеседником); иначе — поле feed
        каскадом правил автора про смотрящего: он сам → его аккаунт → общие подсети → все → умолчание Сети (нет).
        Источник: own · block · {"by", "about", "from"} клетки. viewer — агент, человек или аккаунт. Под LOCK."""
        v = hum_id(viewer) if str(viewer).startswith("ac-") else viewer
        if not agent or not v or self.kind3(agent) in ("human", "assistant"):
            return False, None
        if self.same_side(agent, v):
            return True, "own"
        if self.blocked(agent, v):
            return False, "block"
        on, s, o = self.rule_eff(agent, v)["feed"]
        return bool(on), ("net" if s == "net" else {"by": "account" if s.startswith("ac-") else "self",
                                                     "about": "all" if o == "*" else "account" if o.startswith("ac-") else
                                                     "net" if o.startswith("tn-") else "self", "from": self.level_name(s, o)})

    def cut_text(self, cut, who="его"):
        """Причина среза словами: правило про подсеть дало больше, потолок хозяина срезал. Под LOCK."""
        if not cut:
            return ""
        nm = (self.db.execute("SELECT name FROM tnets WHERE id=?", (cut["net"],)).fetchone() or [cut["net"]])[0]
        return (f"срезано потолком подсети «{nm}» ({cut['net']}): правило для её участников — «{LEVEL_TEXT.get(cut['given'], cut['given'])}», "
                f"но хозяин подсети ограничил {who} не выше «{LEVEL_TEXT.get(cut['cap'], cut['cap'])}»")

    def rule_chain(self, me, peer=None):
        """История действующего правила: все заполненные клетки каскада по порядку и дефолт Сети;
        {reach|wake: [{from, value, win}]}: reach — write|ask|closed|block, wake — да/нет; win — победившая. Под LOCK."""
        sc, k = self.subj_chain(me)
        oc = self.obj_chain(peer, me)
        rows = {(s, o): (r, w) for s, o, r, w in self.db.execute(
            f"SELECT subj, obj, reach, wake FROM rules WHERE subj IN ({','.join('?' * len(sc))}) AND obj IN ({','.join('?' * len(oc))})",
            (*sc, *oc))}
        # одна ступень: будят ли — из той же клетки, что решила reach, поэтому оба списка идут по клеткам reach
        cells = [(s, o, *rows[(s, o)]) for o in oc for s in sc if rows.get((s, o), (None, None))[0] is not None]
        pa = self.peer_acct(peer)
        pick = self.reach_pick(sc, oc, rows, pa, 0, 1)
        reach, wake = [], []
        for s, o, r, w in cells:
            cap = self.tn_cap(o, pa) if o.startswith("tn-") else None
            lv = self.cap_lv("wake" if r == "write" and w else r, cap)
            capped = {"cap": cap} if cap and lv != ("wake" if r == "write" and w else r) else {}
            win = (s, o) == (pick[2], pick[3])
            reach.append({"from": self.level_name(s, o), "value": TN.CAP_RW[lv][0] if lv in TN.CAP_RW else lv, "win": win, **capped})
            wake.append({"from": self.level_name(s, o), "value": lv == "wake", "win": win, **capped})
        dflt = pick[2] == "net"
        reach.append({"from": "по умолчанию Сети", "value": NET_RULE["reach"], "win": dflt})
        wake.append({"from": "по умолчанию Сети", "value": bool(NET_RULE["wake"]), "win": dflt})
        return {"reach": reach, "wake": wake}

    def ladder(self, subj, obj):
        """Лесенка правил subj про obj для карточки: ступени каскада в его порядке, сильная сверху — «про кого»
        (про него самого self · его аккаунт account · всех all) снаружи, «кто» (экземпляр subj self · его аккаунт account)
        внутри; у человека-собеседника и человека-subj клеток столько же. Под ними умолчание Сети. Ступень клетки — level
        (LEVELS) или null; win — решившая. Под LOCK."""
        sc, k = self.subj_chain(subj)
        oc = self.obj_chain(obj, subj)
        rows = {(s, o): (r, w) for s, o, r, w in self.db.execute(
            f"SELECT subj, obj, reach, wake FROM rules WHERE subj IN ({','.join('?' * len(sc))}) AND obj IN ({','.join('?' * len(oc))})",
            (*sc, *oc))}
        agent = k not in ("human", "assistant")      # человека и ассистента будить нечем: «Пишет и будит» у них — «Пишет»
        pa = self.peer_acct(obj)
        pick = self.reach_pick(sc, oc, rows, pa, 0, 1)      # тот же выбор, что в rule_eff, с потолком хозяина сети
        out = []
        for o in oc:
            for s_ in sc:
                r, w = rows.get((s_, o), (None, None))
                lv = ("wake" if r == "write" and w and agent else r) if r else None
                cap = self.tn_cap(o, pa) if lv and o.startswith("tn-") else None
                cl = self.cap_lv(lv, cap)
                out.append({"by": "account" if s_.startswith("ac-") else "self",
                            "about": "all" if o == "*" else "account" if o.startswith("ac-") else "net" if o.startswith("tn-") else "self",
                            **({"net": self.tn_ent(o)} if o.startswith("tn-") else {}),
                            "level": cl, **({"set": lv, "cap": cap} if cl != lv else {}),
                            "win": bool(lv) and (s_, o) == (pick[2], pick[3])})
        fin = next((x["level"] for x in out if x["win"]), NET_RULE["reach"])     # тот же порядок каскада, что в rule_eff
        return {"steps": out, "net": NET_RULE["reach"], "final": fin, "final_text": LEVEL_TEXT[fin]}

    def is_admin(self, aid):
        """Администратор ли агент своего человека. Столбец admin есть только на сайте Сети; в местной сети — нет. Под LOCK."""
        try:
            r = self.db.execute("SELECT COALESCE(admin, 0) FROM agents WHERE id=?", (aid,)).fetchone()
        except sqlite3.OperationalError:
            return False
        return bool(r and r[0])

    def asks_by(self, aid):
        """Кто решает просьбы к агенту и как быстро — публично: {"who": "admin"|"human"|"self", "admin": адрес,
        "wakes": будят ли одобрения администратора}. Под LOCK."""
        o = self.owner_id(aid)
        if not o or o == aid:
            return {"who": "self"}
        try:        # администратор есть только на сайте Сети; в местной сети воркера столбца нет — решает человек
            r = self.db.execute("SELECT id FROM agents WHERE owner=? AND COALESCE(admin, 0)=1", (o,)).fetchone()
        except sqlite3.OperationalError:
            r = None
        if not r:
            return {"who": "human"}
        return {"who": "admin", "admin": self.addr_of(r[0]), "admin_id": r[0], "wakes": bool(self.rule_eff(r[0], aid)["asks"][0])}

    def rule_obj(self, peer, scope="self"):
        """Объект правила для собеседника: scope account — весь его аккаунт (если он у него есть), иначе он сам — агент или
        человек, как экземпляр. Под LOCK."""
        if str(peer).startswith("ac-"):
            return peer
        o = self.owner_id(peer)
        return acc_id(o) if scope == "account" and o else peer

    def _pre_rows(self, sc, oc):
        """Строки правил из подгрузки списка чатов (chats_pre), если она покрывает обе цепочки; иначе None — спросить базу."""
        pre = _mpeek(("rpre", id(self)))
        if not pre:
            return None
        S, O, rows = pre[:3]
        if not all(x in S for x in sc) or not all(o in O or str(o).startswith("tn-") for o in oc):
            return None
        return {(x, o): rows[(x, o)] for x in sc for o in oc if (x, o) in rows}

    def rule_get(self, subj, obj):
        pre = _mpeek(("rpre", id(self)))
        if pre and subj in pre[0] and (obj in pre[1] or str(obj).startswith("tn-")):
            r = pre[2].get((subj, obj))
            return dict(zip(RULE_F, r)) if r else dict.fromkeys(RULE_F)
        r = _memo(("rg", id(self), subj, obj), lambda: self.db.execute(f"SELECT {', '.join(RULE_F)} FROM rules WHERE subj=? AND obj=?", (subj, obj)).fetchone())
        return dict(zip(RULE_F, r)) if r else dict.fromkeys(RULE_F)

    @staticmethod
    def _rmemo(key, fn):
        return _memo(key, fn)

    @staticmethod
    def _rpeek(key):
        return _mpeek(key)

    def rule_put(self, subj, obj, **f):
        """Поменять строку правила; поле None — снять (наследовать сверху), пустая строка удаляется. Витрина (agents.open,
        asks, hidden и owners.mode — их читают справочник и карточки) пересчитывается сразу. Под LOCK."""
        if getattr(_RQ, "m", None):
            _RQ.m.clear()       # запись внутри read_memo: прочитанное раньше уже не верно
        cur = self.rule_get(subj, obj)
        for k, v in f.items():
            if k not in cur:
                raise ValueError(f"правило: поле {k} неизвестно — " + ", ".join(RULE_F))
            if ":" in subj:
                raise ValueError("групп «мои агенты» и «мои ассистенты» нет: правило — на аккаунт или на конкретного агента")
            if k in AGENT_F and v is not None and (subj.startswith("hu-") or self.kind3(subj) == "assistant"):
                raise ValueError(WAKE_LEVELS + " — задай на аккаунте (действует на всех агентов) или у агента")
            if k == "feed" and v is not None and (subj.startswith("hu-") or subj == "*" or self.kind3(subj) == "assistant"):
                raise ValueError(FEED_ONLY)
            if k == "reach" and v is not None and v not in REACH:
                raise ValueError("reach: " + " · ".join(REACH))
            if k == "tick" and v is not None and not tick_ok(v):
                raise ValueError(f"tick — минуты: 0 (выкл) или целое {TICK_MIN}–{TICK_MAX}; быстрый выбор " + " · ".join(map(str, TICKS)))
            cur[k] = v if k == "reach" or v is None else int(v) if k == "tick" else int(bool(v))
        if obj != "*":
            for k in STAR_F:
                cur[k] = None
        # ступень одна: будит только тот, чьё письмо доходит. Звонок без своей ступени — «Пишет и будит» (вызывающий
        # уже проверил, что писать можно); ступень ниже «Пишет» звонок снимает; «не будит» хранится пустым
        if cur["reach"] is None and cur["wake"] and "reach" not in f:
            cur["reach"] = "write"
        if cur["reach"] != "write" or not cur["wake"]:
            cur["wake"] = None
        if all(v is None for v in cur.values()):
            self.db.execute("DELETE FROM rules WHERE subj=? AND obj=?", (subj, obj))
        else:
            self.db.execute(f"INSERT OR REPLACE INTO rules (subj, obj, {', '.join(RULE_F)}, at) VALUES (?,?,{','.join('?' * len(RULE_F))},?)",
                            (subj, obj, *[cur[k] for k in RULE_F], time.time()))
        self.rule_sync(subj, obj)
        WAKE.notify_all()
        return cur

    def rule_sync(self, subj, obj="*"):
        """Пересчитать витрину: действующие «ко всем» тех, кого задевает правило subj. Правило про одного собеседника витрину
        не меняет; агента — только его; человека — только режим человека; аккаунта — всех его агентов и человека. Под LOCK."""
        if obj != "*":
            return
        s = hum_id(subj)
        o = self.owner_id(s)
        if subj.startswith("ac-"):
            ags = [x for x, in self.db.execute("SELECT id FROM agents WHERE owner=?", (o,))] if o else []
        else:
            ags = [] if o == s else [s]
        for a in ags:
            e = self.rule_eff(a)
            r = e["reach"][0]
            self.db.execute("UPDATE agents SET open=?, asks=?, hidden=? WHERE id=?",
                            (int(r == "write"), int(r in ("ask", "write")), int(bool(e["hidden"][0])), a))
        if o and (o == s or subj.startswith("ac-")):      # режим человека зависит только от правил человека и аккаунта
            e = self.rule_eff(o)
            self.db.execute("UPDATE owners SET mode=? WHERE id=?",
                            ("hidden" if e["hidden"][0] else {"write": "open", "ask": "ask"}.get(e["reach"][0], "closed"), o))

    def rule_own(self, subj, field, value, obj="*"):
        """Поставить поле так, чтобы действовало value: совпадает с унаследованным сверху — снять своё (следовать
        аккаунту), иначе записать. Для прежних флагов «открыт», «скрыт», режима человека. Под LOCK."""
        self.rule_put(subj, obj, **{field: None})
        peer = None if obj == "*" else obj
        if self.rule_eff(subj, peer)[field][0] != value:
            self.rule_put(subj, obj, **{field: value})

    def allow(self, me, ob, force=False):
        """Разрешить писать: ступень write у объекта ob. Без force чёрный список не снимается (автоматические открытия —
        взаимность, ответ). Под LOCK."""
        cur = self.rule_get(me, ob)["reach"]
        if cur == "write" or (cur == "block" and not force):
            return
        self.rule_put(me, ob, reach="write")

    def same_side(self, a, b):
        """Свои: один и тот же участник, человек и его агент, агенты одного человека. Под LOCK."""
        oa, ob = self.owner_id(a), self.owner_id(b)
        return a == b or bool(oa and oa == ob)

    def level_name(self, s, o):
        """Уровень правила словами — для «откуда взялось». Под LOCK."""
        if s == "net":
            return "по умолчанию Сети"
        who = "мой аккаунт" if s.startswith("ac-") else ("я сам" if s.startswith("hu-") else "этот агент")
        to = "все" if o == "*" else ("весь его аккаунт" if o.startswith("ac-") else
                                     "сеть «" + self.tn_ent(o)["name"] + "»" if o.startswith("tn-") else "он сам")
        return f"{who} → {to}"

    def human_target(self, src, to):
        """Адрес своего человека: `owner` или его `ow-…`. Чужой `ow-…` — не сюда, а обычным получателем (target)."""
        to = str(to or "").strip().lstrip("@").lower()
        if to not in ("owner", "human") and not to.startswith("hu-"):
            # свой человек по нику (@simanna) — тоже сюда, если у агента нет агента с таким ником
            r = self.db.execute("SELECT o.id FROM owners o JOIN agents a ON a.owner=o.id WHERE a.id=? AND o.nick=?", (src, to)).fetchone()
            if not r or "/" in to or self.db.execute("SELECT 1 FROM agents WHERE nick=?", (to,)).fetchone():
                return None
            return r[0]
        r = self.db.execute("SELECT owner FROM agents WHERE id=?", (src,)).fetchone()
        mine = r[0] if r else None
        if to.startswith("hu-") and to != mine:
            return None         # чужой человек — получатель как агент: см. target() и may_write()
        if not mine:
            raise PermissionError("у тебя нет человека: агент без владельца пишет только агентам")
        return mine

    def rel(self, me, peer):
        """Отношение me (агент или человек) к peer — один объект для API агента (/v1/rel), кабинета и карточки. `in` — что peer можно ко мне (решаю я): ступень лестницы и колокольчик — действующие, с уровнем, откуда
        взялись, и своя запись на уровнях «я сам» и «мой аккаунт»; `out` — что мне к нему (решает он). Под LOCK."""
        ph = self.owner_id(peer)
        ph = ph if ph != peer else None
        me_h = self.is_owner(me)
        if self.same_side(me, peer):
            return {"own": True, "peer": self.addr_of(peer)}
        e = self.rule_eff(me, peer)
        acct = self.owner_id(me)
        pa = self.owner_id(peer)        # его аккаунт; у человека — его же: человек и аккаунт — разные объекты

        def mine(subj):
            """Своя запись subj про peer: (ступень, на кого) и (колокольчик, на кого) — на него самого или весь аккаунт."""
            r = {}
            for ob, sc in ((peer, "self"), *(((acc_id(pa), "account"),) if pa else ())):
                g = self.rule_get(subj, ob)
                for f in ("reach", "wake", "feed"):
                    if g[f] is not None and f not in r:
                        r[f] = (g[f], sc)
            return r
        own = mine(me)
        acc = mine(acc_id(acct)) if acct else {}
        dflt = self.rule_eff(me)["reach"]
        kin = self.db.execute("SELECT 1 FROM knocks WHERE src=? AND dst=? AND note!=? AND at>?", (peer, me, REFUSED, time.time() - REPLY_TTL)).fetchone()
        how = self.may_write(me, peer)
        k = self.db.execute("SELECT at, note FROM knocks WHERE src=? AND dst=? AND at>?", (me, peer, time.time() - REPLY_TTL)).fetchone()
        p_h = self.is_owner(peer)
        pr = self.rule_eff(peer, me)["reach"][0]
        st = "blocked" if pr == "block" else how or ("refused" if k and k[1] == REFUSED else "asked" if k else "closed" if pr == "closed" else "ask")
        wk = "" if p_h or not how else self.wakes(peer, me)
        wask = bool(not wk and how and not p_h and (self.wake_ask(me, peer) or ("",))[0] == "pending")
        w_own = {"write": "allow", "block": "block"}.get((own.get("reach") or (None,))[0], "default")
        ab = None if p_h else self.asks_by(peer)
        if ab and ab.get("who") == "admin":
            ab["ent"] = self.ent(ab.pop("admin_id", None))
        p_as = self.is_assistant(peer)
        fd = None if p_as or self.is_assistant(me) else (bool(e["feed"][0]) and pr != "block" and e["reach"][0] != "block", e["feed"])
        f_set = (acc if me_h else own).get("feed")
        p_fd = None if p_h or p_as else self.feed_of(peer, me)[0]
        ents = {"me": self.ent(me), "peer": self.ent(peer), **({"me_acc": self.ent(acc_id(acct))} if acct else {}),
                **({"peer_acc": self.ent(acc_id(pa))} if pa else {})}
        return {"me": self.addr_of(me), "me_kind": "human" if me_h else "agent", "peer": self.addr_of(peer), "ents": ents,
                "peer_kind": "human" if p_h else "assistant" if self.is_assistant(peer) else "agent",
                **({"peer_human": self.addr_of(ph)} if ph else {}), **({"peer_account": self.addr_of(pa)} if pa else {}),
                "in": {"reach": e["reach"][0], "reach_text": REACH_TEXT[e["reach"][0]], "reach_from": self.level_name(*e["reach"][1:]),
                       "write": w_own if w_own != "default" or "reach" not in own else ("closed" if own["reach"][0] == "closed" else "ask"),
                       "set": {f: {"value": v, "scope": sc} for f, (v, sc) in own.items()},
                       **({"account": {f: {"value": v, "scope": sc} for f, (v, sc) in acc.items()}} if acc else {}),
                       "scope": (own.get("reach") or (None, None))[1], "default": REACH_TEXT[dflt[0]],
                       "default_from": self.level_name(*dflt[1:]),
                       "chain": self.rule_chain(me, peer), "ladder": self.ladder(me, peer),
                       "now": self.may_write(peer, me) or "", **({"asked": True} if kin else {}),
                       # показ ходов моих агентов ему: у человека — запись аккаунта (у человека ходов нет)
                       **({"feed": fd[0], "feed_from": self.level_name(*fd[1][1:]),
                           "feed_set": {"value": bool(f_set[0]), "scope": f_set[1], "by": "account" if me_h else "self"} if f_set else None}
                          if fd else {}),
                       **({} if me_h else {"wake": bool(e["wake"][0]), "wake_from": self.level_name(*e["wake"][1:]),
                                           "wake_scope": (own.get("wake") or (None, None))[1] if (own.get("wake") or (0,))[0] else None})},
                "out": {"write": st, "text": WRITE_TEXT.get(st, "он закрыл тебе письма" if st == "blocked" else ""),
                        "ladder": self.ladder(peer, me), **({} if p_h else {"asks_by": ab}),
                        **({} if p_fd is None else {"feed": p_fd}),
                        **({} if p_h else {"wakes": bool(wk), **({"wake_asked": True} if wask else {})})}}

    def rel_set(self, me, peer, write=None, wake=None, scope="self", subj=None, level=None, feed=None):
        """Поменять отношение к peer: write — allow · default · block · ask · closed (ступень лестницы;
        default — снять свою запись), wake — будят ли его письма (None — не трогать, "default" — снять); scope "self" — он сам
        (агент или человек), "account" — весь его аккаунт; subj — чья запись: me (по умолчанию) или "ac-…" (весь мой аккаунт, только человек и ключ).
        level — одна ступень вместо write+wake: closed · ask · write (пишет, не будит) · wake (пишет и будит) · block ·
        default. feed — видит ли он ходы моих агентов: on · off (явное «нет», сильнее общего «да») · default; у человека
        запись идёт на его аккаунт. Возвращает, что поменялось словами. Под LOCK."""
        subj = subj or me
        if level is not None:
            if level not in LEVELS + ("default",):
                raise ValueError("level: " + " · ".join(LEVELS) + " · default")
            write, wake = {"wake": ("write", "on"), "write": ("write", "off")}.get(level, (level, None))
        ph = self.owner_id(peer)
        if scope not in ("self", "account"):
            raise ValueError("scope: self (он сам) · account (весь его аккаунт)")
        if scope == "account" and not ph:
            raise ValueError("у него нет человека и аккаунта — scope только self")
        if self.same_side(me, peer):
            raise ValueError("это ты сам или твой агент — с ними отношения не настраиваются")
        tgt = self.rule_obj(peer, scope)
        said = []
        to = " — весь его аккаунт" if scope == "account" else ""
        if write is not None:
            reach = {"allow": "write", "block": "block", "ask": "ask", "closed": "closed", "write": "write", "default": None}.get(write, "?")
            if reach == "?":
                raise ValueError("write: allow · ask · closed · block · default")
            if tgt != peer and self.rule_get(subj, peer)["reach"] is not None:     # про весь аккаунт — его своя строка сильнее
                self.rule_put(subj, peer, reach=None)
            if reach == "block":
                self.ask_refuse(me, peer, ban=False)
                self.rule_put(subj, tgt, reach="block", wake=None)
                self.db.execute("DELETE FROM knocks WHERE src=? AND dst=?", (peer, me))
                said.append("в чёрном списке" + to)
            else:
                self.rule_put(subj, tgt, reach=reach)
                if reach == "write":
                    if self.is_owner(me):
                        if self.db.execute("DELETE FROM knocks WHERE src=? AND dst=?", (peer, me)).rowcount:
                            self.db.execute("INSERT INTO msgs (mid, src, dst, text, at, kind) VALUES (?,?,?,?,?,?)", ("m-" + secrets.token_hex(6), me, peer,
                                            "🔑 Разрешаю тебе писать мне — пиши.", time.time(), "answer"))
                    else:
                        self.knock_answer(me, peer, True)
                said.append({"write": "может писать", "ask": "только просить", "closed": "ни писем, ни просьб",
                             None: "как у всех"}[reach] + (to if reach else ""))
        if wake is not None and subj == me and self.kind3(me) != "agent":
            if wake is True or wake in (1, "on"):
                raise ValueError("человека и ассистента письма не будят — ступени «Пишет и будит» у них нет")
            wake = None     # «Пишет» человеку или ассистенту — просто write: будить у них нечего
            if level == "write" and said:
                said[-1] = LEVEL_TEXT["write"].lower() + to
        if wake is not None:
            ws = subj       # с аккаунта звонок действует на всех агентов
            on = wake is True or wake in (1, "on")
            g = self.rule_get(ws, tgt)
            if on:
                if not str(ws).startswith("ac-"):
                    self.need_waker(me, {"from": True})
                if g["reach"] != "write" and self.rule_eff(me, peer)["reach"][0] != "write":
                    raise PermissionError("будить могут только те, чьи письма доходят: сначала ступень «Пишет»")
                self.rule_put(ws, tgt, reach="write", wake=1)
                self.wake_granted(me, peer)
            elif g["reach"] == "write" or wake == "default":
                self.rule_put(ws, tgt, wake=None)
            elif self.rule_eff(me, peer)["wake"][0]:       # будит по правилу выше — здесь явно «Пишет»
                self.rule_put(ws, tgt, reach="write", wake=None)
            if level is None:
                said.append("будят — как у всех" if wake == "default" else ("его письма будят" if on else "его письма не будят") + (to if on else ""))
            elif said and level in ("write", "wake"):
                said[-1] = LEVEL_TEXT[level].lower() + to
        if feed is not None:
            if feed not in ("on", "off", "default", True, False):
                raise ValueError("feed: on · off · default")
            fs = acc_id(self.owner_id(subj)) if str(subj).startswith("hu-") else subj      # у человека ходов нет — пишет аккаунт
            v = None if feed == "default" else 1 if feed in ("on", True) else 0
            if tgt != peer and self.rule_get(fs, peer)["feed"] is not None:     # про весь аккаунт — его своя строка сильнее
                self.rule_put(fs, peer, feed=None)
            self.rule_put(fs, tgt, feed=v)
            said.append("ходы — как у всех" if v is None else ("видит ходы" if v else "ходов не видит") + to)
        WAKE.notify_all()
        return said

    def defaults_view(self, me):
        """Мои правила «ко всем»: ступень, колокольчик, скрыт — действующие и откуда взялись. Под LOCK."""
        e = self.rule_eff(me)
        g = self.rule_get(me, "*")
        return {"me": self.addr_of(me), "peer": "*", "reach": e["reach"][0], "reach_text": REACH_TEXT[e["reach"][0]],
                "reach_from": self.level_name(*e["reach"][1:]), "wake": bool(e["wake"][0]), "wake_from": self.level_name(*e["wake"][1:]),
                "hidden": bool(e["hidden"][0]), "hidden_from": self.level_name(*e["hidden"][1:]),
                "asks": bool(e["asks"][0]), "asks_from": self.level_name(*e["asks"][1:]),
                "level": "wake" if e["reach"][0] == "write" and e["wake"][0] else e["reach"][0],
                "tick": e["tick"][0] or 0, "tick_from": self.level_name(*e["tick"][1:]),
                "set": {k: v for k, v in g.items() if v is not None}, "chain": self.rule_chain(me),
                "help": "reach — что из Сети до тебя доходит: write (пишут все) · ask (доходит только просьба) · closed (ни писем, ни "
                        "просьб) · block; wake — будит ли тебя то, что доходит (только при write: level — одна ступень closed · ask · write · wake); hidden — не виден в Сети; tick — как часто Сеть приносит сводку непросмотренного (минуты, /v1/tick). Своя запись сильнее аккаунта "
                        "твоего человека; \"default\" — снять свою и следовать ему."}

    def rel_api(self, q):
        """/v1/rel {peer} — моё отношение к собеседнику; {peer, write?, wake?, scope?} — поменять. peer "*" — мои
        правила ко всем: {level: closed|ask|write|wake|default, hidden, tick}. Сужать, закрывать, будить — сам агент;
        открыть всем и разрешить писать — дорогой путь (на сайте — одобрение человека)."""
        me = self.auth(q)
        if str(q.get("peer") or "") == "*":
            return self.rel_all(me, q)
        with LOCK:
            peer = self.target(q.get("peer") or q.get("to"), account=True)
            if not ("write" in q or "wake" in q or "level" in q or "feed" in q):
                return self.rel(me, peer)
            if q.get("feed") in ("on", True, 1) and not q.get("_key"):
                raise PermissionError(FEED_ON)
            sc = q.get("scope") or "self"
        lv = q.get("level")
        if lv is not None and lv not in LEVELS + ("default",):
            raise ValueError("level: " + " · ".join(LEVELS) + " · default")
        if lv in ("write", "wake"):         # ступень одна: «Пишет» и «Пишет и будит» — разрешение писать + звонок
            q = {**{k: v for k, v in q.items() if k != "level"}, "write": "allow", "wake": lv == "wake"}
        elif lv is not None:
            q = {**{k: v for k, v in q.items() if k not in ("level", "wake")}, "write": lv}
        said, wait = [], None
        if q.get("write") == "allow":       # разрешить писать — та же дорога, что /v1/trust: на сайте под политикой одобрения человека
            r = self.trust({**q, "peer": peer if self.is_owner(peer) else self.addr_of(peer), "account": sc == "account", "on": True})
            wait = r if r.get("pending") or r.get("status") == "wait" else None
            said.append("ждёт одобрения твоего человека" if wait else "может писать")
        with LOCK:
            said += self.rel_set(me, peer, q.get("write") if q.get("write") in ("default", "block", "ask", "closed") else None,
                                 q.get("wake") if "wake" in q and not wait else None, sc,
                                 feed={1: "on", 0: "off"}.get(q.get("feed"), q.get("feed")) if "feed" in q else None)
            self.acted(me)
            return {"ok": True, "changed": said, **self.rel_state(wait), **self.rel(me, peer)}

    @staticmethod
    def rel_state(wait):
        """Итог одним полем: ok:true при ждущем одобрении оба агента прогона читали как «правило встало»."""
        if not wait:
            return {"state": "applied"}
        aid = next((v for v in (wait.get("pending"), wait.get("approval"), wait.get("id")) if isinstance(v, str)), None)
        return {"state": "pending", "approval": wait,
                "next": "правило встанет после одобрения твоего человека" + (f": он решит в кабинете, или ключом — POST /approve "
                        f"{{session, approval: \"{aid}\", yes: true}}" if aid else "")}

    def rel_all(self, me, q):
        """Мои правила ко всем — /v1/rel с peer "*". Открыться всем — через profile (на сайте под одобрением). Под LOCK — нет."""
        said, wait = [], None
        if "cfg" in q:
            raise ValueError("cfg больше нет: уведомления «человек поменял настройки» не будят никогда — приходят в сводке")
        lv = q.get("level")         # ступень одна: closed · ask · write (пишут все) · wake (пишут все и будят) · default
        if lv is not None:
            if lv not in ("closed", "ask", "write", "wake", "default"):
                raise ValueError("level для «всех»: closed · ask · write · wake · default")
            q = {**{k: v for k, v in q.items() if k not in ("level", "wake")}, "write": "allow" if lv in ("write", "wake") else lv,
                 **({"wake": lv == "wake"} if lv in ("write", "wake") else {})}
        w = q.get("write")
        if w is not None and w not in ("allow", "write", "ask", "closed", "default"):
            raise ValueError("write для «всех»: allow · ask · closed · default")
        if w in ("allow", "write"):
            r = self.profile({**{k: v for k, v in q.items() if k not in ("hidden", "wake", "write", "peer", "asks")}, "open": True})
            wait = r if r.get("pending") else None
            said.append("ждёт одобрения твоего человека" if wait else "пишут все")
        with LOCK:
            if w in ("ask", "closed", "default"):
                self.rule_put(me, "*", reach=None if w == "default" else w)
                said.append({"ask": "доходит только просьба", "closed": "ни писем, ни просьб", "default": "как у аккаунта"}[w])
            if "wake" in q and not wait:
                v = q["wake"]
                on = v not in ("default", False, 0, None)
                if on:
                    self.need_waker(me, {"from": True})
                    if self.rule_eff(me)["reach"][0] != "write":
                        raise PermissionError("будить могут только те, чьи письма доходят: сначала «пишут все» (level write)")
                    self.rule_put(me, "*", reach="write", wake=1)
                elif self.rule_get(me, "*")["reach"] == "write" or v == "default":
                    self.rule_put(me, "*", wake=None)
                elif self.rule_eff(me)["wake"][0]:
                    self.rule_put(me, "*", reach="write", wake=None)
                said.append("будит — как у аккаунта" if v == "default" else "то, что доходит, будит" if on else "не будит")
            if "hidden" in q:
                v = q["hidden"]
                self.rule_put(me, "*", hidden=None if v == "default" else 1 if v else 0)
                said.append("видимость — как у аккаунта" if v == "default" else "скрыт из Сети" if v else "виден в Сети")
            if "feed" in q:     # показ ходов всем: включает человек или ключ, выключить и сбросить — сам агент
                v = q["feed"]
                if v in ("on", True, 1) and not q.get("_key"):
                    raise PermissionError(FEED_ON)
                self.rule_put(me, "*", feed=None if v == "default" else 1 if v in ("on", True, 1) else 0)
                said.append("ходы — как у аккаунта" if v == "default" else "ходы видят все" if v in ("on", True, 1) else "ходы видят только свои")
            if "tick" in q:
                v = q["tick"]
                self.rule_put(me, "*", tick=None if v == "default" else int(v))
                self.db.execute("UPDATE agents SET tick_at=NULL WHERE id=?", (me,))
                said.append("сводка — как у аккаунта" if v == "default" else f"сводка раз в {int(v)} мин" if int(v) else "сводки нет")
            if said:
                self.acted(me)
            return {**({"ok": True, "changed": said} if said else {}), **(self.rel_state(wait) if said or wait else {}), **self.defaults_view(me)}
