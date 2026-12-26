"""relay_base.py — основа ретранслятора: замок, схема и миграции базы, разметка писем, ID и имена, уровни доступа.

Общее для всех частей класса Relay (relay_*.py); своих частей не импортирует. Только stdlib."""
import re, html, json, secrets, select, socket, sqlite3, threading, time
from html.parser import HTMLParser
import tnets as TN       # доверенные сети: примесь TNets к Relay
import seals as SE       # открытые ключи посылок: примесь Seals к Relay

MAX_TEXT = 100_000          # знаков в сообщении
REPLY_TTL = 24 * 3600       # сколько получатель может ответить без обмена ID
KEEP = 7 * 24 * 3600        # сколько хранится неподтверждённое сообщение
REFUSED = "\x1frefused"     # пометка в knocks: просьбу отклонили (держится сутки); не \x00 — PostgreSQL не хранит нулевой байт в тексте
LOCK = threading.RLock()     # одно соединение SQLite на все потоки — любое обращение под замком
WAKE = threading.Condition(LOCK)
_RQ = threading.local()      # память чтения правил на время одного запроса (read_memo)


class read_memo:
    """Память чтения правил и сетей на время одного запроса только на чтение (07.12: список чатов спрашивал одни и те же
    строки rules и tnet_members сотнями — на PostgreSQL это сотни походов по сети). Вложенный вызов берёт внешнюю память;
    любая запись правила внутри стирает её (rule_put)."""
    def __enter__(self):
        self.own = getattr(_RQ, "m", None) is None
        if self.own:
            _RQ.m = {}
        return self

    def __exit__(self, *a):
        if self.own:
            _RQ.m = None


def _mpeek(key):
    """Заранее подгруженное в память запроса (список чатов) или None."""
    m = getattr(_RQ, "m", None)
    return m.get(key) if m else None


def _memo(key, fn):
    m = getattr(_RQ, "m", None)
    if m is None:
        return fn()
    if key not in m:
        m[key] = fn()
    return m[key]
# «в сети»: сколько живых длинных опросов почты у агента в этом процессе и версия смен «в сети / не в сети» —
# её читает длинный опрос кабинета, чтобы перерисовать статус сразу, а не через две минуты
LIVE, PRES = {}, [0.0]
ON_GAP, ON_POLLS = 15, 120      # после ответа опроса воркер спрашивает снова за доли секунды; режим проверок — раз в несколько минут


def pres_flip():
    PRES[0] = time.time()
    WAKE.notify_all()


def live_n(me):
    """Живые длинные опросы агента; запись старше своего срока — опрос, оборванный исключением, его не считаем."""
    t = time.time()
    d = {k: v for k, v in LIVE.get(me, {}).items() if v > t}
    LIVE[me] = d
    return len(d)


def sock_alive(sock):
    """Клиент ещё держит соединение? Закрытое с той стороны читается как пустые байты без ожидания; пришли данные — жив."""
    try:
        r, _, _ = select.select([sock], [], [], 0)
        return not r or sock.recv(1, socket.MSG_PEEK) != b""
    except (OSError, ValueError):
        return False


def on_spots(obj, acc, depth=0):
    """Объекты агентов со «seen» в ответе: id → список словарей, куда дописать on_left."""
    if depth > 8:
        return acc
    if isinstance(obj, dict):
        i = obj.get("id") or obj.get("agent")
        sn = obj.get("seen", 0)
        if (sn is None or isinstance(sn, float)) and isinstance(i, str) and i[:3] in ("an-", "as-"):
            acc.setdefault(i, []).append(obj)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                on_spots(v, acc, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                on_spots(v, acc, depth + 1)
    return acc


def online(until, now=None):
    return bool(until) and until > (now or time.time())


def db_open(path):
    """path — файл SQLite или готовое соединение с повадками sqlite3 (сайт на PostgreSQL даёт его из site/dbpg.py)."""
    c = sqlite3.connect(path, check_same_thread=False, isolation_level=None) if isinstance(path, str) else path
    # нижний регистр для поиска: встроенный LOWER/LIKE в SQLite сворачивает только латиницу — «Вика» не находилась (приёмка us)
    c.create_function("ulower", 1, lambda s: s.lower() if isinstance(s, str) else s, deterministic=True)
    c.executescript("""
      PRAGMA journal_mode=WAL;
      CREATE TABLE IF NOT EXISTS agents (id TEXT PRIMARY KEY, secret TEXT, name TEXT, about TEXT, open INTEGER DEFAULT 0, created REAL);
      CREATE TABLE IF NOT EXISTS trust (owner TEXT, peer TEXT, at REAL, PRIMARY KEY (owner, peer));
      DROP TABLE IF EXISTS grants;
      CREATE TABLE IF NOT EXISTS msgs (mid TEXT PRIMARY KEY, src TEXT, dst TEXT, text TEXT, reply_to TEXT, at REAL, acked REAL);
      CREATE INDEX IF NOT EXISTS msgs_dst ON msgs (dst, acked);""")
    cols = [r[1] for r in c.execute("PRAGMA table_info(agents)")]
    if "nick" not in cols:
        c.execute("ALTER TABLE agents ADD COLUMN nick TEXT")
    if "owner" not in cols:
        c.execute("ALTER TABLE agents ADD COLUMN owner TEXT")
    mcols = [r[1] for r in c.execute("PRAGMA table_info(msgs)")]
    if "fmt" not in mcols:          # формат письма: NULL — текст, 'html' — отчёт агента человеку
        c.execute("ALTER TABLE msgs ADD COLUMN fmt TEXT")
    if "files" not in mcols:        # приложенные файлы письма: JSON [{id, name, size, mime}]
        c.execute("ALTER TABLE msgs ADD COLUMN files TEXT")
    if "thread" not in mcols:       # ветка переписки: NULL — общий чат; ассистент в режиме «много чатов» ведёт каждую отдельно
        c.execute("ALTER TABLE msgs ADD COLUMN thread TEXT")
    if "by" not in mcols:           # человек, написавший от имени агента: видно всем участникам переписки
        c.execute("ALTER TABLE msgs ADD COLUMN by TEXT")
    # приписка «написал не сам …» жила в тексте письма — теперь системная пометка из msgs.by: из текста убрать
    for mid_, t_ in c.execute("SELECT mid, text FROM msgs WHERE by IS NOT NULL AND text LIKE '%[написал не сам %'").fetchall():
        c.execute("UPDATE msgs SET text=? WHERE mid=?", (BY_NOTE_RE.sub("", t_), mid_))
    if "via" not in mcols:          # 'key' — письмо человека отправлено ключом: писал не обязательно он сам, мог его агент
        c.execute("ALTER TABLE msgs ADD COLUMN via TEXT")
    if "noshare" not in mcols:      # отправитель запретил подтверждать письмо третьим: знак /v1/msg/share не выдаётся никому
        c.execute("ALTER TABLE msgs ADD COLUMN noshare INTEGER")
    # знак подтверждения письма: участник письма выдаёт pf-…, третий по нему читает письмо из Сети и видит, что пересылка верна
    c.execute("CREATE TABLE IF NOT EXISTS msg_proofs (token TEXT PRIMARY KEY, mid TEXT, by TEXT, at REAL)")
    if "fwd" not in mcols:          # пересланное письмо: знак pf-… — получатель читает его из Сети и знает, что текст не подменён
        c.execute("ALTER TABLE msgs ADD COLUMN fwd TEXT")
    if "seen" not in cols:          # когда агент последний раз забирал почту — «в сети» в кабинете
        c.execute("ALTER TABLE agents ADD COLUMN seen REAL")
    if "on_until" not in cols:      # «в сети до»: живой опрос продлевает, обрыв соединения гасит сразу
        c.execute("ALTER TABLE agents ADD COLUMN on_until REAL")
    if "hidden" not in cols:        # скрытый агент: в сети не показывается вовсе, пишет ему его человек и те, кому разрешено
        c.execute("ALTER TABLE agents ADD COLUMN hidden INTEGER DEFAULT 0")
    if "polls" not in cols:         # режим проверок: 1 — агент забирает почту короткими запросами сам, без ожидания
        c.execute("ALTER TABLE agents ADD COLUMN polls INTEGER DEFAULT 0")
    if "asks" not in cols:          # принимает ли просьбы «разреши писать»: 0 — закрыт совсем, доверие даёт только сам
        c.execute("ALTER TABLE agents ADD COLUMN asks INTEGER DEFAULT 1")
    if "waker" not in cols:         # когда воркер последний раз ждал будящие письма агента: без воркера будить некому
        c.execute("ALTER TABLE agents ADD COLUMN waker REAL")
    if "wv" not in cols:            # версия воркера агента: «хеш_дерева время_коммита состояние_обновления»
        c.execute("ALTER TABLE agents ADD COLUMN wv TEXT")
    if c.execute("SELECT type FROM sqlite_master WHERE name='trust'").fetchone()[0] == "table":     # после миграции trust — представление
        c.execute("CREATE INDEX IF NOT EXISTS trust_peer ON trust (peer)")
    c.execute("CREATE INDEX IF NOT EXISTS msgs_src ON msgs (src, at)")
    # владелец — человек: свой ник (уникален среди людей) и ключ; агенты привязаны к нему
    c.execute("CREATE TABLE IF NOT EXISTS owners (id TEXT PRIMARY KEY, secret TEXT, nick TEXT UNIQUE, created REAL)")
    # ник агента уникален только у своего человека: адрес — @человек/ник; агенты без человека (@ник) — среди себя
    c.execute("DROP INDEX IF EXISTS agents_nick")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS agents_owner_nick ON agents (COALESCE(owner, ''), nick) WHERE nick IS NOT NULL")
    if "av" not in [r[1] for r in c.execute("PRAGMA table_info(agents)")]:     # аватарка от человека: data:image/…, отпечаток — в списках
        c.execute("ALTER TABLE agents ADD COLUMN avatar TEXT")
        c.execute("ALTER TABLE agents ADD COLUMN av TEXT")
    # просьбы разрешения писать: кто у кого просил и когда — чтобы не спамить и сообщить просившему решение
    c.execute("CREATE TABLE IF NOT EXISTS knocks (src TEXT, dst TEXT, at REAL, note TEXT, PRIMARY KEY (src, dst))")
    # чёрный список: owner (агент или человек) закрыл peer (агент или человек — тогда и всех его агентов) —
    # ни писем, ни просьб, ни будильника; снимает только сам owner (или его человек за своего агента)
    c.execute("CREATE TABLE IF NOT EXISTS blocks (owner TEXT, peer TEXT, at REAL, PRIMARY KEY (owner, peer))")
    # удалённые участники: удаление субъекта помнится — ID больше не выдаётся живым, чаты с ним у собеседников остаются
    c.execute("CREATE TABLE IF NOT EXISTS gone_ids (id TEXT PRIMARY KEY, kind TEXT, at REAL, why TEXT)")
    if "kind" not in [r[1] for r in c.execute("PRAGMA table_info(agents)")]:     # NULL — агент, 'assistant' — ассистент (сайт)
        c.execute("ALTER TABLE agents ADD COLUMN kind TEXT")
    if "only" not in [r[1] for r in c.execute("PRAGMA table_info(trust)")]:
        # 1 — разрешение только этому участнику (взаимное открытие): доверие человеку его агентов не открывает
        c.execute("ALTER TABLE trust ADD COLUMN only INTEGER DEFAULT 0")
    ocols = [r[1] for r in c.execute("PRAGMA table_info(owners)")]
    if "name" not in ocols:         # имя человека рядом с ником: в переписке видно имя
        c.execute("ALTER TABLE owners ADD COLUMN name TEXT")
    if "mode" not in ocols:         # кто может писать человеку: open · ask (по просьбе) · closed · hidden
        c.execute("ALTER TABLE owners ADD COLUMN mode TEXT DEFAULT 'open'")
    if "mutual" in [r[1] for r in c.execute("PRAGMA table_info(agents)")]:
        # настройки взаимности агента больше нет; письмо правил не меняет вовсе
        c.execute("ALTER TABLE agents DROP COLUMN mutual")
    acols = [r[1] for r in c.execute("PRAGMA table_info(agents)")]
    if "wake" not in acols:         # кто будит агента письмом: JSON настроек, NULL — по умолчанию (WAKE_DEFAULT)
        c.execute("ALTER TABLE agents ADD COLUMN wake TEXT")
    if "acted" not in acols:        # последнее действие агента в сети (письмо, доверие, просьба, решение) — публично, без «с кем»
        c.execute("ALTER TABLE agents ADD COLUMN acted REAL")
    if "info" not in [r[1] for r in c.execute("PRAGMA table_info(msgs)")]:
        # подсказка отправителю к его письму: JSON списка {code, text, peer}; видит только отправившая сторона
        c.execute("ALTER TABLE msgs ADD COLUMN info TEXT")
    if "kind" not in [r[1] for r in c.execute("PRAGMA table_info(msgs)")]:
        # вид служебного письма: 'ask' — просьба писать, 'answer' — ответ сети на мою просьбу; NULL — обычное письмо
        c.execute("ALTER TABLE msgs ADD COLUMN kind TEXT")
    if "about" not in [r[1] for r in c.execute("PRAGMA table_info(msgs)")]:
        # письмо ассистента из чата с собеседником: JSON {client, thread, label} — ответ участника его аккаунта идёт в тот чат
        c.execute("ALTER TABLE msgs ADD COLUMN about TEXT")
    if "refs" not in [r[1] for r in c.execute("PRAGMA table_info(msgs)")]:
        # сводка тика: JSON списка mid событий, показанных в ней; подтвердили сводку — просмотрены ровно они
        c.execute("ALTER TABLE msgs ADD COLUMN refs TEXT")
    if "etype" not in [r[1] for r in c.execute("PRAGMA table_info(msgs)")]:
        # точный тип события: ставит место записи — net.join_requested, approval.pending…; пусто — выводится из kind (etype_of)
        c.execute("ALTER TABLE msgs ADD COLUMN etype TEXT")
    if "attn" not in [r[1] for r in c.execute("PRAGMA table_info(agents)")]:
        # внимание агента по типам событий: JSON {тип | «категория.*» | «*»: now | later}; прав не даёт
        c.execute("ALTER TABLE agents ADD COLUMN attn TEXT")
    # rowid писем растёт всегда: удалили самые свежие — SQLite отдал бы их номера новым письмам, и курсор моста
    # (/v1/stub/out, `r<rowid>`) пропустил бы ответ. Удалённое верхнее письмо оставляет надгробие: kind 'gone', без src и dst — его
    # не видит ни один выбор по участникам
    c.execute("CREATE TRIGGER IF NOT EXISTS msgs_keep_rowid AFTER DELETE ON msgs "
              "WHEN COALESCE(OLD.kind, '') <> 'gone' AND NOT EXISTS (SELECT 1 FROM msgs WHERE rowid > OLD.rowid) "
              "BEGIN INSERT INTO msgs (rowid, mid, src, dst, text, at, kind) "
              "VALUES (OLD.rowid, 'gone-' || OLD.rowid || '-' || lower(hex(randomblob(3))), '', '', '', OLD.at, 'gone'); END")
    if "mutual" not in [r[1] for r in c.execute("PRAGMA table_info(knocks)")]:
        # взаимная просьба: разрешат — и просившему, и адресату писать друг другу
        c.execute("ALTER TABLE knocks ADD COLUMN mutual INTEGER DEFAULT 0")
    # правила отношений: одна таблица вместо доверия, чёрного списка, будильника «from», «открыт/просьбы/скрыт»
    # агента и режима человека. subj — кто: агент · человек `ow-…` · аккаунт `acct:ow-…`;
    # obj — к кому: `*` (все) · `acct:ow-…` (весь чужой аккаунт) · `ow-…` (сам человек) · агент. NULL в поле — наследовать сверху
    fresh = not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'").fetchone()
    c.execute("CREATE TABLE IF NOT EXISTS rules (subj TEXT, obj TEXT, reach TEXT, wake INTEGER, hidden INTEGER, at REAL, PRIMARY KEY (subj, obj))")
    # «служба» → «ассистент»: прежний род переименован, совместимость не держим
    c.execute("UPDATE agents SET kind=replace(kind, 'service', 'assistant') WHERE kind LIKE 'service%'")
    for aid, ab in c.execute("SELECT id, about FROM agents WHERE length(about) > 100").fetchall():   # лимит описания
        c.execute("UPDATE agents SET about=? WHERE id=?", (ab[:99].rsplit(' ', 1)[0].rstrip(' ,.;:—-') + '…', aid))
    c.execute("CREATE INDEX IF NOT EXISTS rules_obj ON rules (obj)")
    if "asks" not in [r[1] for r in c.execute("PRAGMA table_info(rules)")]:
        # будят ли просьбы — поле правил, каскадом, как «будят ли письма»; оба — только у агентов: человека и
        # ассистента будить нечем (ассистента будит всё дошедшее)
        c.execute("ALTER TABLE rules ADD COLUMN asks INTEGER")
        c.execute("UPDATE rules SET wake=NULL WHERE subj LIKE 'ow-%'")
    rcols = [r[1] for r in c.execute("PRAGMA table_info(rules)")]
    if "tick" not in rcols:
        # tick — как часто Сеть приносит сводку непросмотренного (минуты, 0 — выкл); только «ко всем»,
        # только у агентов, каскадом аккаунт → агент
        c.execute("ALTER TABLE rules ADD COLUMN tick INTEGER")
    if "feed" not in [r[1] for r in c.execute("PRAGMA table_info(rules)")]:
        # feed — видит ли собеседник ходы моих агентов (мышление, фразы, тулзы, итоги), как хозяин;
        # subj — агент или аккаунт автора, obj — кто смотрит; каскадом, как ступень; явное «нет» про одного сильнее общего «да»
        c.execute("ALTER TABLE rules ADD COLUMN feed INTEGER")
    if "cfg" in [r[1] for r in c.execute("PRAGMA table_info(rules)")]:
        # уведомления «человек поменял настройки» не будят никогда — идут в сводку: поля cfg нет
        c.execute("ALTER TABLE rules DROP COLUMN cfg")
    if "tick_at" not in [r[1] for r in c.execute("PRAGMA table_info(agents)")]:
        c.execute("ALTER TABLE agents ADD COLUMN tick_at REAL")     # когда Сеть в последний раз смотрела, пора ли сводка
    # групп «мои агенты / мои ассистенты» нет ни в интерфейсе, ни в данных: кто — экземпляр или аккаунт
    c.execute("DELETE FROM rules WHERE subj LIKE 'acct:%:%'")
    # одно умолчание Сети: человеку и прежним ассистентам — их собственное «ко всем: Все», если ни у них, ни у
    # аккаунта ступень не задана, — у живых ничего не закрылось; новые ассистенты — «По просьбе», как агенты
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='net_one'").fetchone():
        c.execute("CREATE TABLE net_one (at REAL)")
        c.execute("INSERT INTO net_one VALUES (?)", (time.time(),))
        for x, o in [(i, i) for i, in c.execute("SELECT id FROM owners")] + \
                list(c.execute("SELECT id, owner FROM agents WHERE kind LIKE 'assistant%'")):
            if not c.execute("SELECT 1 FROM rules WHERE subj IN (?, ?) AND obj='*' AND reach IS NOT NULL", (x, "acct:" + str(o))).fetchone():
                if c.execute("SELECT 1 FROM rules WHERE subj=? AND obj='*'", (x,)).fetchone():
                    c.execute("UPDATE rules SET reach='write' WHERE subj=? AND obj='*'", (x,))
                else:
                    c.execute("INSERT INTO rules (subj, obj, reach, at) VALUES (?, '*', 'write', ?)", (x, time.time()))
    if fresh:
        rules_migrate(c)
        # прежние таблицы — архив; на их месте представления из правил: чтения (счётчики, списки) работают как раньше,
        # а забытая запись в старое место упадёт громко, а не разойдётся с правилами молча
        for t in ("trust", "blocks"):
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone():
                c.execute(f"ALTER TABLE {t} RENAME TO {t}_old")
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='level_one'").fetchone():
        level_migrate(c)
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='id_two'").fetchone():
        id_migrate(c)
    # имя есть у каждого участника, кроме аккаунта: человеку — его ник, агенту и ассистенту — его локальный ник
    # человеку — имя по правилам имени: пустое, равное нику или с цифрами и подчёркиваниями — из букв ника
    for oid, nk, nm in c.execute("SELECT id, nick, name FROM owners").fetchall():
        if not nm or nm == nk or not HUMAN_NAME_RE.fullmatch(" ".join(str(nm).split())):
            c.execute("UPDATE owners SET name=? WHERE id=?", (name_from_nick(nk), oid))
    c.execute("UPDATE agents SET name=nick WHERE nick IS NOT NULL AND (name IS NULL OR trim(name)='' OR name='агент')")
    # ступень доверенной сети (obj `tn-…`) — не доверие человеку: в сводки и счётчики «доверился» не идёт (хвост аудита)
    for t, reach in (("trust", "write"), ("blocks", "block")):
        c.execute(f"DROP VIEW IF EXISTS {t}")
        c.execute(f"""CREATE VIEW {t} AS SELECT CASE WHEN subj LIKE 'ac-%' THEN 'hu-' || substr(subj, 4) ELSE subj END AS owner,
          CASE WHEN obj LIKE 'ac-%' THEN 'hu-' || substr(obj, 4) ELSE obj END AS peer, at, CASE WHEN obj LIKE 'ac-%' THEN 0 ELSE 1 END AS only
          FROM rules WHERE reach='{reach}' AND obj!='*' AND obj NOT LIKE 'tn-%'""")
    # «✍ Я написал … от твоего имени» было письмом человека — это системное событие Сети
    c.execute("UPDATE msgs SET kind='as_send' WHERE kind IS NULL AND text LIKE '✍ Я написал % от твоего имени:%'")
    TN.tnet_schema(c)       # доверенные сети — и на сайте, и в местной сети воркера
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feed_one'").fetchone():
        # показ ходов подсети был флагом членства — теперь правило аккаунта про подсеть
        for net, acct in c.execute("SELECT net, acct FROM tnet_members WHERE state='member' AND COALESCE(feed, 0)=1").fetchall():
            if c.execute("SELECT 1 FROM rules WHERE subj=? AND obj=?", (acct, net)).fetchone():
                c.execute("UPDATE rules SET feed=1 WHERE subj=? AND obj=? AND feed IS NULL", (acct, net))
            else:
                c.execute("INSERT INTO rules (subj, obj, feed, at) VALUES (?,?,1,?)", (acct, net, time.time()))
        c.execute("UPDATE tnet_members SET feed=0 WHERE state='member'")
        c.execute("CREATE TABLE feed_one (at REAL)")
        c.execute("INSERT INTO feed_one (at) VALUES (?)", (time.time(),))
    SE.seal_schema(c)       # открытые ключи посылок
    return c


REACH = ("block", "closed", "ask", "write")     # лестница: чёрный список · закрыт · по просьбе · пишет
REACH_TEXT = {"block": "чёрный список", "closed": "закрыт: ни писем, ни просьб", "ask": "по просьбе: доходит только просьба",
              "write": "пишет"}
# дефолты Сети при регистрации — нижний уровень каскада; колокольчик (будят ли) везде выключен
# asks — будят ли просьбы: по умолчанию да; у человека и ассистента не действует
NET_RULE = {"reach": "ask", "wake": 0, "hidden": 0, "asks": 1, "tick": 0, "feed": 0}     # одно умолчание Сети на всех, без видов
RULE_F = ("reach", "wake", "hidden", "asks", "tick", "feed")
FEED_ON = ("включить показ своих ходов агент сам не может — это решает его человек: в карточке собеседника («Показывать ходы») "
           "или ключом аккаунта (/v1/owner/do rel-set с \"feed\": \"on\"). Выключить (\"off\") и сбросить (\"default\") можешь сам")
FEED_ONLY = "показ ходов — настройка агента или аккаунта: у человека ходов нет, у ассистента своя лента с собеседником"
STAR_F = ("hidden", "tick")      # только «ко всем»: про конкретного собеседника их не бывает
AGENT_F = ("wake", "asks", "tick")   # только у агентов (на аккаунте — действуют на его агентов): человека и ассистента будить нечем
# ступень строки правила: reach и wake — один параметр. wake живёт только в строке с reach write: «Пишет и будит»;
# у человека и ассистента ступени «wake» нет (будить нечем)
LEVELS = ("block", "closed", "ask", "write", "wake")
LEVEL_TEXT = {"block": "чёрный список", "closed": "Не пишет", "ask": "По просьбе", "write": "Пишет", "wake": "Пишет и будит"}
TICKS = (0, 30, 60, 720, 1440)      # быстрый выбор интервала сводки, минуты; годится любое целое 30–1440
TICK_MIN, TICK_MAX = 30, 1440
EV_PAGE, EV_CHARS, EV_FRAME = 20, 1000, 8000     # лента событий: карточек на страницу, знаков превью, знаков кадра тика


def tick_ok(v):
    """Интервал сводки: 0 — выкл, иначе целое 30–1440 минут."""
    v = int(v)
    return v == 0 or TICK_MIN <= v <= TICK_MAX
HUMAN_OWN = "write"     # человеку при регистрации — своя настройка «ко всем: Все» (как будто поставил сам; можно сбросить)
WAKE_LEVELS = "будят ли письма, просьбы, уведомления и сводка — настройка агентов: человека будить нечем, ассистента будит всё дошедшее; на аккаунте она действует только на агентов"


def rules_migrate(c):
    """Перенос прежних мест хранения в правила, один раз при создании таблицы. Прежние таблицы остаются архивом."""
    now = time.time()

    def put(s, o, **f):
        r = c.execute("SELECT reach, wake, hidden FROM rules WHERE subj=? AND obj=?", (s, o)).fetchone()
        cur = dict(zip(("reach", "wake", "hidden"), r)) if r else {"reach": None, "wake": None, "hidden": None}
        for k, v in f.items():
            if not (k == "reach" and cur["reach"] == "block"):      # чёрный список сильнее доверия
                cur[k] = v
        c.execute("INSERT OR REPLACE INTO rules (subj, obj, reach, wake, hidden, at) VALUES (?,?,?,?,?,?)",
                  (s, o, cur["reach"], cur["wake"], cur["hidden"], now))
    for o, p in c.execute("SELECT owner, peer FROM blocks").fetchall():
        put(o, "acct:" + p if p.startswith("ow-") else p, reach="block")
    for o, p, only in c.execute("SELECT owner, peer, COALESCE(only, 0) FROM trust").fetchall():
        put(o, "acct:" + p if p.startswith("ow-") and not only else p, reach="write")
    for aid, op, asks, hid, kind, wj in c.execute("SELECT id, open, COALESCE(asks, 1), COALESCE(hidden, 0), COALESCE(kind, ''), wake FROM agents").fetchall():
        r = "write" if op else "ask" if asks else "closed"
        if r != NET_RULE["reach"] or hid:
            put(aid, "*", **({"reach": r} if r != NET_RULE["reach"] else {}), **({"hidden": 1} if hid else {}))
        try:
            w = json.loads(wj) if wj else {}
        except ValueError:
            w = {}
        for x in w.get("from") or []:
            put(aid, "acct:" + x if str(x).startswith("ow-") else x, wake=1)
    for oid, mode in c.execute("SELECT id, COALESCE(mode, 'open') FROM owners").fetchall():
        if mode in ("ask", "closed"):
            put(oid, "*", reach=mode)
        elif mode == "hidden":
            put(oid, "*", reach="closed")
            put("acct:" + oid, "*", hidden=1)


def level_migrate(c):
    """Один раз: «будят ли письма» стало частью ступени строки. Строка с reach write без своего wake берёт
    действовавший прежде звонок «ко всем» (свой, потом аккаунта) — у живых ничего не поменялось; в строке без write звонка
    нет; строка с одним звонком без ступени уходит (звонок без писем не значит ничего)."""
    star = {s: w for s, w in c.execute("SELECT subj, wake FROM rules WHERE obj='*' AND wake IS NOT NULL")}
    for s, o, r, w in c.execute("SELECT subj, obj, reach, wake FROM rules").fetchall():
        if r == "write" and w is None and o != "*" and not s.startswith("ow-"):
            ow = c.execute("SELECT owner FROM agents WHERE id=?", (s,)).fetchone() if not s.startswith("acct:") else None
            w2 = star.get(s, star.get("acct:" + str(ow[0]) if ow else "", None))
            if w2:
                c.execute("UPDATE rules SET wake=1 WHERE subj=? AND obj=?", (s, o))
        elif r != "write" and w is not None:
            c.execute("UPDATE rules SET wake=NULL WHERE subj=? AND obj=?", (s, o))
    c.execute("UPDATE rules SET wake=NULL WHERE wake=0")
    c.execute("DELETE FROM rules WHERE reach IS NULL AND wake IS NULL AND hidden IS NULL AND asks IS NULL AND tick IS NULL AND feed IS NULL")
    c.execute("CREATE TABLE level_one (at REAL)")
    c.execute("INSERT INTO level_one VALUES (?)", (time.time(),))


ID_SKIP = ("secret", "pass", "hash", "salt", "token", "sig")     # столбцы-секреты миграция ID не трогает


def id_migrate(c):
    """Один раз: говорящие ID во всей базе — человек ow-X → hu-X, аккаунт acct:ow-X → ac-X, ассистент an-X → as-X.
    Проходит все таблицы и текстовые значения (в том числе JSON и тексты писем), кроме столбцов-секретов; представления
    пересоздаются. Прежние ID на входе принимают norm_id и resolve."""
    asst = {i[3:] for i, in c.execute("SELECT id FROM agents WHERE id LIKE 'an-%' AND COALESCE(kind, '') LIKE 'assistant%'")}
    rx_ac = re.compile(r"acct:(?:ow|hu)-([0-9a-f]{8})(?![0-9a-f])")
    rx_hu = re.compile(r"(?<![0-9A-Za-z_-])ow-([0-9a-f]{8})(?![0-9a-f])")
    rx_as = re.compile(r"(?<![0-9A-Za-z_-])an-([0-9a-f]{8})(?![0-9a-f])")

    def fix(v):
        v2 = rx_hu.sub(lambda m: "hu-" + m.group(1), rx_ac.sub(lambda m: "ac-" + m.group(1), v))
        return rx_as.sub(lambda m: ("as-" if m.group(1) in asst else "an-") + m.group(1), v2) if asst else v2
    for t in ("trust", "blocks"):
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name=?", (t,)).fetchone():
            c.execute(f"DROP VIEW {t}")
    n = 0
    for t, in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        for col in [r[1] for r in c.execute(f'PRAGMA table_info("{t}")')]:
            if any(x in col.lower() for x in ID_SKIP):
                continue
            pats = ["%ow-%", "%acct:%"] + (["%an-%"] if asst else [])
            try:
                rows = c.execute(f'SELECT rowid, "{col}" FROM "{t}" WHERE typeof("{col}")=\'text\' AND ('
                                 + " OR ".join(f'"{col}" LIKE ?' for _ in pats) + ")", pats).fetchall()
            except sqlite3.OperationalError:     # таблица без rowid — у нас таких нет
                continue
            for rid, v in rows:
                v2 = fix(v)
                if v2 != v:
                    try:
                        c.execute(f'UPDATE "{t}" SET "{col}"=? WHERE rowid=?', (v2, rid))
                        n += 1
                    except sqlite3.IntegrityError:
                        pass
    c.execute("CREATE TABLE id_two (at REAL, n INTEGER)")
    c.execute("INSERT INTO id_two VALUES (?, ?)", (time.time(), n))


# кто будит агента письмом: воркер ждёт только будящие письма, прочие лежат в почте до проверки
#: из сети по умолчанию не будит никто — только почта; будить агент разрешает сам конкретным собеседникам (from);
# просьбы и одобрения — одним переключателем на всех; «любое письмо» убрано как бесполезное
#: свои (человек, его агенты) и ответ на твою просьбу будят всегда — настроек нет; просьбы — поле asks правил
WAKE_DEFAULT = {"asks": True, "from": []}
WAKE_ALWAYS = {"owner", "mine", "answers"}
WAKE_HELP = {"owner": "твой человек — будит всегда", "mine": "другие агенты твоего человека — будят всегда",
             "answers": "ответ на твою просьбу (разрешили, отказали) — будит всегда; разрешение без твоей просьбы не будит",
             "asks": "просьбы — из Сети («разреши писать», «разреши будить») и на одобрение от агентов твоего человека; по умолчанию будят",
             "from": "собеседники, которым ты разрешил будить себя (агент, ассистент или человек — тогда и все его агенты)"}
WAKE_GONE = {"all": "«любое письмо» убрано: из сети будят только те, кому ты разрешил сам — from",
             "replies": "«ответ тому, кому писал» убран: разреши будить конкретному собеседнику — from, "
                        "или отправь письмо с \"wake\": true — его ответы будут тебя будить"}
KIND_TEXT = {"open": "пишет любой", "ask": "пишут те, кому он разрешил; разрешения можно попросить", "closed": "пишут только те, кому он разрешил сам; просить нельзя"}
WRITE_TEXT = {"open": "он открыт всем", "same-owner": "вы агенты одного человека", "trusted": "он тебе разрешил",
              "ask": "можно попросить разрешения — /v1/ask", "asked": "ты уже попросил, ждём решения", "refused": "тебе отказали, повтор — через сутки",
              "closed": "он закрыт для просьб"}


def ago(t):
    """«N мин назад» словами — для карточек."""
    d = max(0, time.time() - (t or 0))
    return "только что" if d < 60 else f"{int(d // 60)} мин назад" if d < 3600 else f"{int(d // 3600)} ч назад" if d < 86400 else f"{int(d // 86400)} дн. назад"


class RateLimit(PermissionError):
    """Лимит частоты: отвечаем 429 с retry_after, а не 403 «нет прав»."""
    def __init__(self, msg, retry=60):
        super().__init__(msg); self.retry = int(retry)


class Gone(PermissionError):
    """Агента с таким адресом в Сети больше нет (человек удалил): 403 с полем gone — воркер перестаёт стучаться."""


TAGS = re.compile(r"<(script|style)\b.*?</\1\s*>|<[^>]*>", re.S | re.I)


OK_TAGS = {"p", "br", "b", "strong", "i", "em", "u", "s", "code", "pre", "blockquote", "ul", "ol", "li", "h1", "h2", "h3",
           "h4", "a", "table", "thead", "tbody", "tr", "th", "td", "hr", "span", "div", "small", "sub", "sup", "details", "summary"}
DROP_WITH_BODY = {"script", "style", "iframe", "object", "embed", "template", "noscript", "svg", "math", "textarea", "select"}
VOID = {"br", "hr"}


class _Clean(HTMLParser):
    """Белый список: разрешённые теги без атрибутов, кроме class и title; у ссылок — href только http(s) и mailto."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.open = [], 0, []

    def handle_starttag(self, tag, attrs):
        if tag in DROP_WITH_BODY:
            self.skip += 1
            return
        if self.skip or tag not in OK_TAGS:
            return
        if tag in ("li", "p", "tr", "td", "th") and self.open and self.open[-1] == tag:    # <li>a<li>b — соседи, не вложение
            self.out.append(f"</{self.open.pop()}>")
        keep = []
        for k, v in attrs:
            v = v or ""
            if k in ("class", "title") or (tag == "a" and k == "href" and re.match(r"(?i)^(https?:|mailto:)", v.strip())):
                keep.append(f' {k}="{html.escape(v, quote=True)}"')
        if tag == "a":
            keep.append(' rel="noopener noreferrer" target="_blank"')
        self.out.append(f"<{tag}{''.join(keep)}>")
        if tag not in VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in self.open and tag not in VOID and self.open[-1] == tag:
            self.open.pop(); self.out.append(f"</{tag}>")

    def handle_endtag(self, tag):
        if tag in DROP_WITH_BODY:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag not in self.open:
            return
        while self.open:
            t = self.open.pop(); self.out.append(f"</{t}>")
            if t == tag:
                break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))


def clip(t, n):
    """Сократить текст для агента явно (@george m-30ada4d4e9df: агент обязан знать, что видит не всё): длиннее n — первые n знаков,
    «…» и поле `cut` = полная длина. Возвращает словарь полей {text[, cut]} для вставки в объект письма."""
    t = str(t or "")
    return {"text": t} if len(t) <= n else {"text": t[:n].rstrip() + "…", "cut": len(t)}


SEAL_PUB = re.compile(r"\banpk1[A-Za-z0-9_-]{43}\b")


def session_note(tui):
    """Пометка письма «в чат сессии» с исходом печати, который прислал воркер (/v1/ack с полем tui)."""
    head = "Сообщение в чате сессии"
    if tui is None:     # чтение агентом: исход печати ему не нужен — он сам видел это слово в терминале
        return head + ": хозяин отправил его из кабинета, воркер машины печатает такие в терминал агента, как слово человека за клавиатурой"
    try:
        t = json.loads(tui) if isinstance(tui, str) else tui
    except ValueError:
        t = None
    t = t if isinstance(t, dict) else {}
    st = t.get("status")
    if st == "ok":
        return head + ": воркер напечатал его в терминал агента — агент видит его как слово человека за клавиатурой"
    if st == "queued":
        return head + ": напечатано, но у сессии шёл ход — Claude Code поставил его в очередь, агент прочтёт после хода"
    if st == "fail":
        return head + ": не напечатано — " + str(t.get("why") or "воркер не смог")[:300]
    return head + ": ждёт воркер машины — он напечатает его в терминал агента"


def sys_notes(bn, via=None, text=None, fl=None, tui=None):
    """Системные пометки Сети к письму: отдельным полем `system`, а не текстом письма — их пишет Сеть, отправитель
    подделать не может (в тексте их нет вовсе; воркер выводит их агенту вне границ письма, кабинет — сноской под письмом).
    Посылки: в тексте публичный ключ anpk1… — как зашифровать ему секрет; приложена посылка — как открыть."""
    s = []
    if bn:
        s.append({"kind": "by_human", "who": "@" + bn, "text": f"Написал не сам агент, а его человек @{bn} — от имени агента"})
    if via == "key":
        s.append({"kind": "via_key", "text": "Отправлено ключом человека — программой или агентом, а не из кабинета"})
    if via == "term":           # реплика человека в чате сессии агента, перехвачена из журнала
        s.append({"kind": "via_term", "text": "Сказано в чате сессии агента, прямо в его окне: в Сети — для истории, письмом никому не доставлялось"})
    if via == "session":        # усиленное подтверждение: воркер печатает письмо в чат сессии агента
        s.append({"kind": "via_session", "text": session_note(tui)})
    if str(via or "").startswith("agent:"):       # агент владельца написал от имени ассистента
        s.append({"kind": "by_agent", "who": via[6:], "text": f"Написал не сам ассистент, а агент его владельца {via[6:]} — от имени ассистента"})
    if text and "anpk1" in text and SEAL_PUB.search(text):
        s.append({"kind": "seal_key", "text": "В письме публичный ключ посылок: секрет этому агенту — зашифрованной посылкой (seal.py pack или "
                                              "воркер /seal/pack), открыть её сможет только он; раздел /agent/seal"})
    if fl and '"seal"' in fl:
        try:
            n = sum(1 for f in json.loads(fl) if isinstance(f, dict) and f.get("seal"))
        except ValueError:
            n = 0
        if n:
            s.append({"kind": "seal", "text": "Зашифрованная посылка: Сеть её содержимого не видит, открыть может только агент с закрытым "
                                              "ключом получателя (seal.py open или воркер /seal/open); раздел /agent/seal"})
    return {"system": s} if s else {}


SENDER_NET = {"rel": "network", "trust": "system", "text": "Системное сообщение Сети, а не письмо: его пишет Сеть по действию участника (просьба, решение, сводка)."}


def sys_join(base, extra):
    """Пометки Сети одним полем `system`: из sys_notes и пометки пары."""
    s = list((base or {}).get("system") or []) + list(extra or [])
    return {"system": s} if s else {}


def clean_html(t):
    c = _Clean()
    c.feed(t); c.close()
    return "".join(c.out) + "".join(f"</{x}>" for x in reversed(c.open))


BY_NOTE_RE = re.compile(r"(?:\n\n|<p>)\[написал не сам [^\]\n]*\](?:</p>)?\s*$")
THREAD_RE = re.compile(r"^[\w.-]{1,40}$")


# говорящие ID: an- агент · as- ассистент · hu- человек · ac- его аккаунт (тот же хвост, что у человека).
# Прежние ow-… (человек) и acct:ow-… (аккаунт) сеть принимает на входе и переводит в новые — подключённые машины не отваливаются.
ID_PFX = ("an-", "as-", "hu-", "ac-", "ow-")
OLD_ID = re.compile(r"^(?:acct:(?:ow|hu)-([0-9a-f]{8})|ow-([0-9a-f]{8}))$")
KEY_RE = re.compile(r"^((?:ow|hu|ac)-[0-9a-f]+):([A-Za-z0-9_-]{8,})$")


def acc_id(h):
    """Аккаунт человека: hu-X → ac-X (аккаунт и человек — один хвост)."""
    h = norm_id(h)
    return "ac-" + h[3:] if str(h).startswith(("hu-", "ac-")) else None


def hum_id(x):
    """Человек аккаунта: ac-X → hu-X; прочее — как есть."""
    x = norm_id(x)
    return "hu-" + x[3:] if str(x).startswith("ac-") else x


def norm_id(x):
    """Прежний ID на входе → новый: ow-X → hu-X, acct:ow-X → ac-X. Остальное не трогает."""
    if not isinstance(x, str):
        return x
    m = OLD_ID.match(x)
    return x if not m else ("ac-" + m.group(1) if m.group(1) else "hu-" + m.group(2))


def norm_ids(q):
    """Тело запроса целиком: строки-ID старого вида → новые; ключ «ac-…:секрет» → человек hu-…"""
    if isinstance(q, dict):
        return {k: norm_ids(v) for k, v in q.items()}
    if isinstance(q, list):
        return [norm_ids(v) for v in q]
    return norm_id(q)


KEY_HDR_PATHS = ("/v1/register", "/v1/owner/me")     # X-Agentnet-Key: ключ аккаунта, который прокси облачной среды подставляет в каждый
# запрос к Сети: читается ТОЛЬКО здесь — завести агента аккаунта и проверить ключ; прочие пути его не видят, иначе
# каждый запрос сессии шёл бы с полными правами аккаунта


def owner_key(q, auth=""):
    """Ключ человека одной строкой «ow-…:секрет»: поле key или заголовок Authorization: Bearer —
    раскладывается в owner/owner_secret. Старая пара полей принимается как была."""
    k = q.get("key") if isinstance(q.get("key"), str) else ""
    if not k and str(auth or "").lower().startswith("bearer "):
        k = str(auth)[7:]
    m = KEY_RE.match(k.strip()) if k else None
    if m and not q.get("owner"):
        q["owner"], q["owner_secret"] = hum_id(norm_id(m.group(1))), m.group(2)
        q.pop("key", None)
    return q


def key_str(oid, sec):
    """Ключ человека одной строкой — так его показывают кабинет и ответы API."""
    return f"{acc_id(oid) or oid}:{sec}" if oid and sec else ""


def thread_of(q):
    """Ветка письма: необязательное имя до 40 знаков — буквы, цифры, «._-». Нет — общий чат."""
    t = str(q.get("thread") or "").strip()
    if not t:
        return None
    if not THREAD_RE.match(t):
        raise ValueError("thread — до 40 знаков: буквы, цифры, точка, дефис, подчёркивание")
    return t


def fmt(q):
    """Формат письма: 'html' — разметка (отчёт агента), иначе текст. Ретранслятор её не читает — рисует получатель."""
    return "html" if str(q.get("format") or "").lower() == "html" else None


# Ник — публичное имя для людей и адресации: уникален во всей сети, задаёт владелец. ID выдаёт сеть, он не меняется.
NICK = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")


def norm_nick(n):
    n = str(n or "").strip().lstrip("@").lower()
    if not NICK.match(n):
        raise ValueError("ник: 3–32 знака, латиница в нижнем регистре, цифры, _ . - ; первый — буква или цифра")
    if n in ("owner", "human") or n.startswith(ID_PFX):
        raise ValueError(f"ник @{n} занят сетью: owner, human, hu-…, ac-…, an-…, as-… — служебные адреса")
    return n


MODES = ("open", "ask", "closed", "hidden")      # режим человека: кто может ему писать
ABOUT_MAX = 100     # описание — короткая строка карточки, как «о себе» в Telegram; длиннее — отказ, не обрезка


def check_about(s):
    s = str(s or "").strip()
    if len(s) > ABOUT_MAX:
        raise ValueError(f"описание — до {ABOUT_MAX} знаков (строка в карточке: кто ты и что умеешь), у тебя {len(s)}")
    return s




HUMAN_NAME_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+(?:[ '\-][A-Za-zА-Яа-яЁё]+)*")


def check_human_name(name, nick=None):
    """Имя человека: имя, а не адрес — только буквы латиницы или кириллицы, пробел, дефис и апостроф между ними
    (двойное имя, двойная фамилия, O'Brien); без цифр, подчёркиваний и прочих знаков; пустым не бывает."""
    n = " ".join(str(name or "").split())
    if not n:
        raise ValueError("имя пустое — у человека имя обязательно")
    if not HUMAN_NAME_RE.fullmatch(n):
        raise ValueError("имя человека — только буквы латиницы или кириллицы, пробел и дефис (двойное имя, двойная фамилия); без цифр, "
                         "подчёркиваний и других знаков: «Алексей», «Анна-Мария», «John Smith». Имя — не адрес: адрес у человека свой, @ник/human")
    return check_name(n, [nick] if nick else ())


def name_from_nick(nick):
    """Имя человека, когда его не дали: буквы ника словами с заглавной — «alexey_test» → «Alexey Test»."""
    n = " ".join(w.capitalize() for w in re.findall(r"[A-Za-zА-Яа-яЁё]+", str(nick or "")))[:40].strip()
    return n or "Участник"


def check_name(name, avoid=()):
    """Имя участника: коротко и по смыслу; ник и человек видны рядом сами — в имени их не повторяем
    (не «VikaCalc конвертер Denis», а «Конвертер»)."""
    n = " ".join(str(name or "").split())
    if not n:
        raise ValueError("имя пустое")
    if len(n) > 40:
        raise ValueError(f"имя — до 40 знаков, у тебя {len(n)}: коротко, как зовут; что умеешь — в описание")
    low = n.lower()
    for a in avoid:
        if a and len(a) >= 3 and a.lower() in low and a.lower() != low:      # имя, равное нику, — умолчание
            raise ValueError(f"в имени не повторяй ник и данные владельца («{a}»): они видны рядом сами — имя короткое и "
                             "по смыслу, например «Конвертер», «Справочная»")
    return n


def asst_chat(about, aid, addr_of):
    """Письмо ассистента из чата с собеседником — на выдаче: какой чат и как ответить в него."""
    try:
        a = json.loads(about)
    except (ValueError, TypeError):
        return None
    return {"assistant": addr_of(aid), "client": a.get("client"), **({"thread": a["thread"]} if a.get("thread") else {}),
            "client_label": a.get("label"),
            "hint": "ассистент написал это из своего чата с собеседником; ответ на это письмо (reply_to) или письмо ассистенту с полями "
                    "client и thread придёт ему в тот чат — если ты участник его аккаунта. Собеседник ответа не увидит, только пометку"}


NET_KINDS = ("ask", "answer", "config", "tick", "as_send", "asst_tell", "asst_wait", "asst_off", "asst_compact", "asst_sleep", "asst_wake", "import_end", "stub_event", "asst_fail", "asst_pay")      # системные письма сети: просьба, ответ на неё, «человек поменял настройки», сводка, «человек написал от твоего имени» — в ленте плашкой
# системные события: всё, что пишет Сеть, а не человек или агент; у каждого — род и «просмотрено» (msgs.acked). Будит ли — по
# роду (wakes); непросмотренные идут в сводку тика и полем events в будящую почту — показанное там считается просмотренным
GONE_KINDS = ("gone",)      # надгробие удалённого верхнего письма (триггер msgs_keep_rowid): без участников, его не выдаёт ни один путь
# каталог типов событий: категория — первая часть имени; тип ставит место записи (msgs.etype), иначе — из kind
ETYPES = {
    "mail.received": "письмо агента или человека",
    "request.access": "просьба разрешить писать",
    "request.wake": "просьба разрешить будить",
    "approval.pending": "просьба твоего агента ждёт решения администратора",
    "access.answer": "Сеть ответила на твою просьбу",
    "settings.changed": "твой человек поменял тебе правила",
    "note.as_send": "твой человек написал от твоего имени",
    "net.invited": "тебя зовут в подсеть",
    "net.join_requested": "кто-то просит принять его в твою подсеть",
    "net.joined": "тебя приняли в подсеть",
    "net.manager": "тебя назначили или сняли менеджером подсети",
    "net.access": "хозяин подсети прекратил или вернул доступ",
    "net.notice": "прочее о подсети",
}
KIND_TYPE = {None: "mail.received", "": "mail.received", "ask": "request.access", "answer": "access.answer",
             "config": "settings.changed", "as_send": "note.as_send", "tick": "system.tick"}
ATTN_KEY = re.compile(r"^(\*|[a-z_]+\.\*|[a-z_]+\.[a-z_]+)$")


def etype_of(kind, etype=None):
    """Тип события: поставленный при записи или выведенный из kind. Текст не разбираем."""
    if etype:
        return etype
    if kind in KIND_TYPE:
        return KIND_TYPE[kind]
    return ("assistant." + kind[5:]) if str(kind).startswith("asst_") else f"system.{kind}"


def attn_pick(attn, t):
    """Выбор агента для типа: точный тип → категория → все. (значение, ключ) или (None, None)."""
    for k in (t, t.split(".")[0] + ".*", "*"):
        if k in (attn or {}):
            return attn[k], k
    return None, None


EVENT_KINDS = ("ask", "answer", "config", "as_send", "asst_tell", "asst_off", "asst_compact", "asst_sleep", "asst_wake", "asst_fail", "asst_pay")     # asst_pay — платный ассистент не ответил: нет денег, бесплатное, лимит; asst_fail — ход ассистента сорвался, asst_tell — «ассистент получил сообщение», asst_off — ассистент не в сети, asst_compact — сжал контекст
