#!/usr/bin/env python3
"""setup.py — Agents Network на машине одной командой: воркер, аккаунт, подключение, агент Сети (t-2132).

    curl -fsSLO https://agentsnetwork.online/setup.py          (Windows: curl.exe -fsSLO …, дальше python вместо python3)
    python3 setup.py [--nick НИК] [--password ПАРОЛЬ | --key ac-…:секрет] [--mode full|auto|basic|none] [--name network]

Запускает человек в терминале или агент по его просьбе — команда одна и та же. По шагам:
  1. install.py — воркер службой (127.0.0.1:8791); новая установка — без автообновления и без ленты работы на сайте
     (включить — --autoupdate on, --feed on, мастер или панель воркера); повторный запуск прежних решений не меняет;
  2. аккаунт: --key — свой ключ из кабинета; иначе регистрация на сайте (ник — --nick или имя пользователя машины с
     хвостом, пароль — --password или случайный); логин и пароль — на экран и в ~/.agentnet/login.txt (600);
  3. машина подключается к Сети ключом аккаунта (тот же шаг, что «Подключить к сети» в панели);
  4. агент Сети — новая фоновая сессия Claude Code (`claude --bg`) в своей пустой папке ~/agents-network-agent: проекта и
     текущей сессии он не видит (пользователь тот же — от файлов машины это не изолирует). Человек пишет ему с сайта и видит
     его работу в кабинете. Режим прав агента:
       full  — по умолчанию: без запросов подтверждения (--dangerously-skip-permissions). Человек ведёт агента с сайта, окон
               одобрения там нет — так задуман продукт;
       auto  — режим, выставленный по умолчанию в настройках Claude Code (permissions.defaultMode в ~/.claude/settings.json);
       basic — правки файлов без вопросов, команды спрашивают подтверждение в окне сессии (`claude attach <имя>`). Claude Code
               в таком режиме придерживает и письма из Сети до одобрения в окне — с сайта агентом не управлять, режим для работы на месте;
       none  — агента не поднимать: воркер и аккаунт, свою сессию подключишь сам (инструкция — curl -s 127.0.0.1:8791/).
Режимы: --preset strong (⭐ усиленный: агент без подтверждений, правила Сети, автообновление, лента, терминал) ·
medium (агент и правила) · light (только узел и аккаунт); человек выбирает режим в мастере первым вопросом после аккаунта.
Сессии подключает к Сети сам узел: номер сессии и её ящик сообщений — из `claude agents --json` и реестра
~/.claude/sessions/<pid>.json, агенту ничего не пишется. --sessions — пикер человека: фоновые сессии машины или новая в папке.
Каждое ожидание печатает, чего ждём, со счётчиком секунд.
Узел уже стоит: setup.py без опций в терминале — панель узла (состояние, настройки, выключить, включить, подключить сессии,
агент Сети, удалить);
одной командой — --status, --stop, --start, --uninstall [-y].
Повторный запуск безопасен: воркер и аккаунт не задваиваются (есть ~/.agentnet/owner.json — регистрации нет), агента с тем
же именем не поднимает второй раз. Ещё одного агента — `python3 setup.py --agent-only --name второй`. Нужен python 3.8+,
для агента — Claude Code (`claude`). Без внешних пакетов.
Скачан один файл (не из клона) — setup.py сам кладёт код в ~/agents-network: git есть — `git clone` открытого репозитория
(обновления потом — git pull), нет — архив того же репозитория с GitHub; дальше запускает setup.py оттуда с теми же опциями.
Другое место — --repo-dir.
"""
import argparse, getpass, hashlib, json, os, re, secrets, shutil, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("AGENTNET_HOME", Path.home() / ".agentnet"))
REPO = "https://github.com/fiuasaui/agents-network"
CC_TESTED = "2.1.346"       # Claude Code, на котором проверен узел (Linux 2.1.346, Windows 2.1.347); новее — считаем рабочими


REP = {"relay": "https://agentsnetwork.online", "step": "", "off": os.environ.get("AGENTNET_NO_REPORT") == "1", "sent": 0}


def say(*a, rep=True):
    """Строка человеку. Шаг установки («4. агент: …», с начала строки) запоминаем для журнала сбоев; строка с ✗ уходит в него,
    кроме rep=False — меню и ошибки ввода человека (неверный ник, пустой буфер) сбоями не считаем."""
    print(*a, flush=True)
    if not rep:
        return
    s = re.sub(r"\033\[[0-9;]*m", "", " ".join(map(str, a)))
    m = re.match(r"(\d+)\. ([^:—…]{1,40})", s)
    if m:
        REP["step"] = f"{m.group(1)}. {m.group(2).strip()}"
    if "✗" in s:
        report(s)


def scrub(s):
    """Служебный журнал без личного: домашняя папка → ~, имя пользователя в путях и ключи — звёздочками."""
    s = str(s or "")
    for home in {str(Path.home()), str(Path.home()).replace("\\", "/")}:
        if len(home) > 3:
            s = s.replace(home, "~")
    try:
        u = getpass.getuser()
        if len(u) >= 3:
            s = re.sub(rf"(?i)([\\/]){re.escape(u)}([\\/])", r"\1<user>\2", s)
    except Exception:  # noqa: BLE001
        pass
    s = re.sub(r"(ac-[0-9a-f]{6,}):[^\s\"',}]+", r"\1:***", s)
    s = re.sub(r"\b(sk|mk|tt|pf)[-_][A-Za-z0-9_-]{8,}", r"\1-***", s)
    return re.sub(r"(?i)(secret|password|passwd|token|key)([\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+", r"\1\2***", s)


def _node_ver():
    """Версия кода узла (хеш дерева) — у работающего воркера, иначе из конфига."""
    try:
        port = json.loads((HOME / "config.json").read_text(encoding="utf-8")).get("port") or 8791
        return str(worker(port, "/update", timeout=3).get("version") or "")[:12]
    except Exception:  # noqa: BLE001
        return ""


def report(error, step=None, tb=""):
    """Сбой шага мастера — в служебный журнал Сети: шаг, текст, версии; без писем, ключей и имён в путях.
    Выключить: --no-report или AGENTNET_NO_REPORT=1. Не больше 10 за запуск; сбой отправки не мешает мастеру."""
    if REP["off"] or REP["sent"] >= 10:
        return
    REP["sent"] += 1
    import platform
    if not tb and "воркер не ответил" in str(error):     # причина — в выводе воркера на машине человека (сбой nr-8f51024e22fc, 16.12)
        try:
            tb = "worker.out, конец:\n" + "\n".join((HOME / "worker.out").read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
        except OSError as e:
            tb = f"worker.out не прочитан: {e}"
    try:
        cc = subprocess.run([shutil.which("claude") or "claude", "--version"], capture_output=True, text=True, timeout=20).stdout.split()[0]  # portable-ok: консольный запуск
    except (OSError, IndexError, subprocess.SubprocessError):
        cc = "нет"
    try:
        acc = json.loads((HOME / "owner.json").read_text(encoding="utf-8")).get("owner") or ""
    except (OSError, ValueError):
        acc = ""
    try:
        http(REP["relay"] + "/v1/node/report", {"src": "setup", "step": step or REP["step"], "error": scrub(error)[:2000], "tb": scrub(tb)[-4000:],
             "version": _node_ver(), "os": f"{platform.system()} {platform.release()}", "python": platform.python_version(),
             "cc": cc, "account": acc if acc.startswith(("hu-", "ac-")) else ""}, timeout=10)
    except Exception:  # noqa: BLE001
        pass


def http(url, body=None, headers=None, timeout=30):
    rq = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}")
        except ValueError:
            return {"error": f"HTTP {e.code}"}


def worker(port, path, body=None, timeout=30):
    return http(f"http://127.0.0.1:{port}{path}", body, timeout=timeout)


def wait_for(label, sec, check, every=1.0):
    """Ждать check() до sec секунд и всё это время показывать, чего ждём. В терминале — одна строка со счётчиком, без терминала — строка раз в 10 с. Ответ — итог check() или None."""
    t0, shown, tty = time.time(), -1, sys.stdout.isatty()
    try:
        while True:
            r = check()
            if r:
                return r
            el = int(time.time() - t0)
            if el >= sec:
                return None
            if tty:
                sys.stdout.write(f"\r   {label}… {el} с из {sec}\033[K"); sys.stdout.flush()
            elif el // 10 != shown and el:
                shown = el // 10; say(f"   {label}… {el} с")
            time.sleep(every)
    finally:
        if tty:
            sys.stdout.write("\r\033[K"); sys.stdout.flush()


def wait_worker(port, sec=40):
    def up():
        try:
            return worker(port, "/update", timeout=3)
        except OSError:
            return None
    return up() or (wait_for("жду, пока воркер ответит", sec, up) if sec > 1 else None)


def signup(relay, nick, pw):
    """Регистрация на сайте: задачка от спама (sha256 с 20 нулевыми битами — около секунды) и ник с паролем."""
    hdr = {"Origin": relay}
    ch = http(relay + "/v1/pow?for=signup", headers=hdr)
    if not ch.get("challenge"):
        sys.exit(f"сайт не дал задачку регистрации: {ch.get('error') or ch}")
    n, bits = 0, int(ch["bits"])
    while int.from_bytes(hashlib.sha256(f"{ch['challenge']}:{n}".encode()).digest(), "big") >> (256 - bits):
        n += 1
    return http(relay + "/api/signup", {"nick": nick, "password": pw, "challenge": ch["challenge"], "nonce": str(n)}, hdr)


# ---------- папки: всё в одной папке <где запустили>/agents-network ----------
# node — код узла (открытый репозиторий), <имя агента> — папка агента Сети с его файлами. Ключ машины, настройки и журнал —
# в ~/.agentnet (одна на машину): по ней setup.py из любой папки видит, что узел уже стоит. Корень пишем в config.json узла.
def default_root():
    if (HERE / "install.py").exists():          # запущен из кода узла: <корень>/node/setup.py, либо ручной клон
        return HERE.parent if HERE.name == "node" else HERE
    return Path.cwd() / "agents-network"


def resolve_paths(a):
    """Корень, папка кода и папка агента: опции → config.json узла → умолчания. Прежняя раскладка (~/agents-network-agent)
    узнаётся, пока в config.json нет корня."""
    cfg = read_cfg()
    a.root = str(Path(a.root or cfg.get("root") or default_root()).expanduser().resolve())
    if not a.repo_dir_set:
        a.repo_dir = str(Path(a.root) / "node")
    if not a.dir_set:
        old = Path.home() / "agents-network-agent"
        a.dir = cfg.get("agent_dir") or (str(old) if cfg and not cfg.get("root") and old.exists() else str(Path(a.root) / a.name))


def installed_code(port):
    """Код узла, который уже стоит: по корню из config.json или по ответу воркера. Нет — None."""
    r = read_cfg().get("root")
    for d in ([Path(r) / "node"] if r else []):
        if (d / "install.py").exists():
            return d
    try:
        d = Path(worker(port, "/update", timeout=2).get("code") or "")
        return d if (d / "install.py").exists() else None
    except (OSError, ValueError, AttributeError):
        return None


def _ver(s):
    return tuple(int(x) for x in re.findall(r"\d+", s)[:3])


def cc_version():
    """Версия Claude Code (`claude --version` → «2.1.347 (Claude Code)»); не узнать — пустая строка."""
    cl = shutil.which("claude")
    try:
        out = subprocess.run([cl, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30).stdout if cl else ""  # portable-ok: консольный запуск
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\d+\.\d+\.\d+", out)
    return m.group(0) if m else ""


def claude_login():
    """Вошёл ли Claude Code в аккаунт или видит ключ (`claude auth status`): True · False · None — не узнать (старая версия)."""
    cl = shutil.which("claude")
    if not cl:
        return None
    try:
        r = subprocess.run([cl, "auth", "status", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)  # portable-ok: консольный запуск
        return bool(json.loads(r.stdout).get("loggedIn"))
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


LOGIN_HOW = ("Claude Code на этой машине не вошёл в аккаунт — агент Сети без этого не ответит ни на одно письмо.\n"
             "   Войди: набери claude, в нём /login (подписка Claude или ключ API; свой шлюз — переменные ANTHROPIC_BASE_URL и\n"
             "   ANTHROPIC_AUTH_TOKEN в окружении). Потом снова python setup.py — панель → «поднять агента Сети».")


def trust_dir(d):
    """Фоновая сессия Claude Code стартует только в папке, которой доверяли (диалог доверия): свою новую пустую папку
    агента отмечаем доверенной в ~/.claude.json. Другие папки и настройки не трогаем."""
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
    try:
        j = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
        pr = j.setdefault("projects", {}).setdefault(os.path.realpath(d).replace("\\", "/"), {})
        if not pr.get("hasTrustDialogAccepted"):
            pr["hasTrustDialogAccepted"] = True
            tmp = cfg.with_name(cfg.name + ".tmp-agentnet")
            tmp.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8"); os.replace(tmp, cfg)
            say(f"   папка {d} отмечена доверенной для Claude Code")
    except (OSError, ValueError) as e:
        say(f"   не смог отметить папку доверенной ({e}) — если сессия не встанет, открой её раз руками: cd {d} && claude")


def has_agent(name):
    """Агент с этим локальным именем уже подключён к воркеру — по файлу сессий воркера (тот же пользователь машины)."""
    try:
        ids = json.loads((HOME / "identities.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(isinstance(i, dict) and i.get("local") == name for i in ids.values())


# ---------- сессии Claude Code машины: подключает к Сети сам узел ----------
# Раньше агент Сети сам выполнял команду входа (curl … /join): на Windows она могла уйти в PowerShell, и вход зависел от того,
# послушается ли модель. Теперь узел подключает сессию сам: номер сессии и её «почтовый ящик» (канал сообщений Claude Code)
# берём из `claude agents --json` и реестра сессий ~/.claude/sessions/<pid>.json. Агенту ничего не пишем: о Сети он узнаёт из
# первого письма.
def cc_sessions():
    """Сессии Claude Code машины (фоновые, включая уснувшие, и в обычных окнах)."""
    cl = shutil.which("claude")
    if not cl:
        return []
    try:
        r = subprocess.run([cl, "agents", "--json", "--all"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)  # portable-ok: консольный запуск
        out = json.loads(r.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [x for x in out if isinstance(x, dict) and x.get("sessionId")]


def sess_socket(pid):
    """Ящик сообщений живой сессии: канал Windows или сокет Unix — по реестру сессий Claude Code."""
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        p = json.loads((cfg / "sessions" / f"{pid}.json").read_text(encoding="utf-8")).get("messagingSocketPath") or ""
    except (OSError, ValueError):
        p = ""
    if p or os.name == "nt":
        return p
    for d in (os.environ.get("XDG_RUNTIME_DIR"), f"/run/user/{os.getuid()}", "/tmp"):
        if d and os.path.exists(os.path.join(d, "cc-socks", f"{pid}.sock")):
            return os.path.join(d, "cc-socks", f"{pid}.sock")
    return ""


def slug(s):
    s = re.sub(r"[^a-z0-9_-]+", "-", (s or "").lower()).strip("-_")[:32]
    return s if len(s) >= 2 else "agent"


def no_ask_card(x):
    """Окна ответа Claude Code (вопрос AskUserQuestion, одобрение плана и др., список — NO_ASK воркера) у сессии узла выключены
    флагом её карточки: меню ждёт нажатий в окне, человек в Сети его не видит. Тот же флаг ставит
    воркер (no_ask). → True, если дописан сейчас."""
    st = job_state(x)
    try:
        d = json.loads(st.read_text(encoding="utf-8"))
        fl = list(d.get("respawnFlags") or [])
    except (OSError, ValueError, AttributeError):
        return False
    no = ("AskUserQuestion", "EnterPlanMode", "ExitPlanMode", "ShowOnboardingRolePicker", "OfferChromeSetup", "PublishPlugin", "SendToProject")
    if "--disallowedTools" in fl and fl.index("--disallowedTools") + 1 < len(fl):
        i = fl.index("--disallowedTools") + 1
        have = [v for v in re.split(r"[ ,]+", fl[i]) if v]
        add = [v for v in no if v not in have]
        if not add:
            return False
        fl[i] = ",".join(have + add)
    else:
        fl += ["--disallowedTools", ",".join(no)]
    d["respawnFlags"] = fl
    try:
        st.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return False
    return True


def connect_session(port, x, local, about="", take=False):
    """Подключить фоновую сессию x (строка `claude agents --json`) к Сети именем local. Уснувшую сначала будит.
    Окно вопросов Claude Code выключаем до пробуждения; живую, которая сейчас не работает, перезапускаем, чтобы флаг подействовал."""
    sid = x["sessionId"]
    if no_ask_card(x) and x.get("pid") and x.get("state") != "working" and not respawn(x):
        x = next((y for y in cc_sessions() if y.get("sessionId") == sid), x)
    if not x.get("pid"):
        cl = shutil.which("claude") or "claude"
        subprocess.run([cl, "respawn", x.get("id") or sid[:8]], capture_output=True, text=True, timeout=60)  # portable-ok: консольный запуск
        x = wait_for("бужу сессию", 40, lambda: next((y for y in cc_sessions() if y.get("sessionId") == sid and y.get("pid")), None), 2) or x
        if not x.get("pid"):
            return {"error": "сессия не проснулась — открой её: claude attach " + (x.get("name") or sid[:8])}
    sock = wait_for("жду ящик сообщений сессии", 30, lambda: sess_socket(x["pid"]), 1)
    if not sock:
        return {"error": f"у сессии не нашёлся ящик сообщений (~/.claude/sessions/{x['pid']}.json) — обнови Claude Code"}
    q = {"session": sid, "socket": sock, "local": local, "name": local, "about": about or f"сессия Claude Code в {x.get('cwd') or '?'}"}
    if take:
        q["take"] = True
    for i in range(2):
        try:
            return worker(port, "/join", q, timeout=90)
        except OSError as e:
            if i:
                return {"error": f"воркер не ответил: {e}"}
            # воркер перезапустился посреди ответа (автообновление у прежнего узла) — ждём его и повторяем один раз
            report(f"воркер оборвал /join: {e} — жду и повторяю", REP["step"])
            say(f"   воркер оборвал ответ ({e}) — похоже, перезапустился; жду его и повторяю")
            if not wait_for("жду воркер", 90, lambda: _up(port), 2):
                return {"error": f"воркер не ответил: {e}, и за 90 с не поднялся"}


def _up(port):
    try:
        return worker(port, "/update", timeout=3).get("pid")
    except OSError:
        return None


def joined_sessions(port):
    """Префиксы номеров сессий, которые уже в Сети через этот узел, и их имена."""
    try:
        ag = worker(port, "/api/agents", {}, timeout=5).get("agents") or []
    except OSError:
        return {}
    return {str(g.get("session") or "").rstrip("…")[:8]: g.get("local") for g in ag if g.get("session")}


def _nosfx(s):
    s = s or ""
    return s[:-4] if s.endswith("[1m]") else s


def cc_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


_LT = {}


def last_turn(sid, fresh=False):
    """Время последнего хода модели по журналу сессии (~/.claude/projects/*/<sid>.jsonl) или None — ходов не было. Ответ
    запоминаем: экраны перерисовываются часто, а обход папок журналов на Windows небыстрый; fresh — перечитать."""
    if sid in _LT and not fresh:
        return _LT[sid]
    _LT[sid] = _last_turn(sid)
    return _LT[sid]


def _last_turn(sid):
    """Время последнего ответа модели — по полю timestamp последней записи "type":"assistant" в журнале сессии. Ищем с конца, кусками до 8 МБ.
    0 — ответов нет (или журнала ещё нет); None — сказать нельзя (ответ глубже 8 МБ, журнал не читается)."""
    import calendar
    for f in (cc_dir() / "projects").glob(f"*/{sid}.jsonl"):
        try:
            size = f.stat().st_size
            with open(f, "rb") as h:
                step, end = 256_000, size
                while end > 0 and size - end < 8_000_000:
                    beg = max(0, end - step)
                    h.seek(beg)
                    chunk = h.read(end - beg + 4096)
                    for ln in reversed(chunk.split(b"\n")):
                        if b'"type":"assistant"' in ln:
                            m = re.search(rb'"timestamp":"([^"]+)"', ln)
                            if m:       # всегда UTC с «Z»: 2026-12-15T13:01:31.105Z
                                return calendar.timegm(time.strptime(m.group(1).decode()[:19], "%Y-%m-%dT%H:%M:%S"))
                    end = beg
                    step *= 2
            return 0 if size < 8_000_000 else None
        except (OSError, ValueError):
            return None
    return 0        # журнала нет — сессия ещё ни разу не отвечала


def ago(t):
    if t is None:
        return "ход ?"
    if not t:
        return "без ходов"
    s = max(0, time.time() - t)
    return ("ход только что" if s < 60 else f"ход {int(s // 60)} мин" if s < 3600 else f"ход {int(s // 3600)} ч" if s < 86400 else f"ход {int(s // 86400)} дн")


def sess_label(x, on):
    """Строка списка сессий — коротко, в стандартную ширину окна: имя · работает/спит · последний ход · в Сети."""
    nm = (x.get("name") or x["sessionId"][:8])[:22]
    st = "работает" if x.get("pid") else "спит"
    net = " · " + c("в Сети", "g") if x["sessionId"][:8] in on else ""
    return f"{nm.ljust(22)} {st} · {ago(last_turn(x['sessionId']))}{net}"


def job_state(x):
    return cc_dir() / "jobs" / (x.get("id") or x["sessionId"][:8]) / "state.json"


def sess_file(x):
    return HOME / "sessions" / f"{x['sessionId']}.json"


def sess_cfg(x):
    try:
        d = json.loads(sess_file(x).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def card_model(x):
    """Модель, которую человек выбрал прямо в окне сессии (/model): Claude Code пишет её флагом --model в карточку фоновой
    сессии, и он сильнее файла настроек, пока его не сменят здесь. → имя без [1m] или ""."""
    try:
        fl = json.loads(job_state(x).read_text(encoding="utf-8")).get("respawnFlags") or []
    except (OSError, ValueError):
        return ""
    return _nosfx(fl[fl.index("--model") + 1]) if "--model" in fl and fl.index("--model") + 1 < len(fl) else ""


def gw_env():
    """Шлюз LLM, заданный только переменными этого окна (ANTHROPIC_BASE_URL + токен или ключ): фоновый сервис Claude Code
    их не видит — сессию на шлюзе он не запустит и не перезапустит. → (адрес, ключ) или None."""
    url = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
    key = (os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    return (url, key) if url and key else None


def respawn(x, again=True):
    """Перезапуск фоновой сессии: перечитывает настройки и файлы памяти; разговор и номер сохраняются. Отказ «сессия идёт через
    шлюз LLM, а сервис его не видит» — переменные шлюза из окна в файл настроек этой сессии (sess_apply) и ещё раз (проверено
    на hel 16.12: с шлюзом во флаге --settings карточки `claude respawn` проходит)."""
    cl = shutil.which("claude") or "claude"
    t0 = time.time()
    r = subprocess.run([cl, "respawn", x.get("id") or x["sessionId"][:8]], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)  # portable-ok: консольный запуск человеком
    if r.returncode:
        out = (r.stdout + r.stderr).strip()
        g = gw_env()
        if again and "LLM gateway" in out and g and not (sess_cfg(x).get("env") or {}).get("ANTHROPIC_BASE_URL"):
            say(f"   сессия идёт через шлюз {g[0]}, а фоновый сервис Claude Code не видит переменных этого окна — записываю адрес и ключ "
                f"в настройки только этой сессии ({sess_file(x)}) и перезапускаю ещё раз")
            return sess_apply(x, g[0], g[1], _nosfx(sess_cfg(x).get("model") or ""), again=False)
        return f"не перезапустилась: {out[:200]}"
    y = wait_for("жду сессию", 40, lambda: next((y for y in cc_sessions() if y.get("sessionId") == x["sessionId"] and y.get("pid")
                                                  and int(y.get("startedAt") or 0) / 1000 >= t0 - 2), None), 2)
    return None if y else "перезапуск запрошен, но сессия за 40 с не поднялась — посмотри окно: claude attach " + (x.get("id") or "")


def sess_apply(x, url, key, model, again=True):
    """Настройки сессии: адрес API, ключ и модель — в файл этой сессии ~/.agentnet/sessions/<номер>.json (600),
    путь — флагом --settings в карточке фоновой сессии (respawnFlags); Claude Code читает его при каждом запуске, другие
    сессии машины не задеты. К модели дописываем суффикс [1m] — окно 1M (Claude Code шлёт имя без него)."""
    env = {}
    if url:
        env["ANTHROPIC_BASE_URL"] = url
    if key:
        env["ANTHROPIC_AUTH_TOKEN" if url else "ANTHROPIC_API_KEY"] = key
    m = model and (model if model.endswith("[1m]") else model + "[1m]")
    if m:
        for k in ("OPUS", "SONNET", "FABLE"):
            env[f"ANTHROPIC_DEFAULT_{k}_MODEL"] = m
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = m[:-4]
    f = sess_file(x)
    st = job_state(x)
    had_model = bool(sess_cfg(x).get("model"))     # Claude Code сам дописывает --model из файла в карточку — при сбросе снять
    try:
        job = json.loads(st.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"нет карточки фоновой сессии {st}"
    flags = list(job.get("respawnFlags") or [])
    def drop(name):
        while name in flags:
            j = flags.index(name)
            del flags[j:j + 2]
    drop("--settings")
    if env or m:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({**({"model": m} if m else {}), "env": env}, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass
        flags += ["--settings", str(f)]
        if m or had_model:
            drop("--model")
        if key and not url:
            approve_key(key)
    else:
        if had_model:
            drop("--model")
        f.unlink(missing_ok=True)
    job["respawnFlags"] = flags
    if m or env:      # снимок провайдера при рождении сессии (имена моделей) иначе подставится туда, чего нет в файле
        job["providerEnv"] = {k: v for k, v in (job.get("providerEnv") or {}).items() if not k.startswith("ANTHROPIC_")}
    st.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    return respawn(x, again)


def approve_key(key):
    """Свой ключ Anthropic без адреса: фоновая сессия не может спросить «использовать этот ключ?» — отмечаем согласие сами
    (customApiKeyResponses в ~/.claude.json, последние 20 знаков), как это делает /config."""
    f = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        r = d.setdefault("customApiKeyResponses", {"approved": [], "rejected": []})
        tail = key[-20:]
        r["rejected"] = [x for x in r.get("rejected") or [] if x != tail]
        r["approved"] = [x for x in r.get("approved") or [] if x != tail] + [tail]
        tmp = f.with_name(f.name + ".tmp-agentnet")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8"); os.replace(tmp, f)
    except (OSError, ValueError):
        pass


def attach(x):
    """Окно сессии в этом же терминале: claude attach; Ctrl+Z — обратно в мастер, сессия работает дальше."""
    cl = shutil.which("claude") or "claude"
    say(c(f"  открываю сессию «{x.get('name') or x['sessionId'][:8]}» · вернуться сюда — Ctrl+Z, сессия будет работать дальше", "d"))
    try:
        subprocess.call([cl, "attach", x.get("id") or x["sessionId"][:8]])  # portable-ok: консольный запуск человеком, окно — этот терминал
    except (OSError, KeyboardInterrupt):
        pass
    say("")


def net_key(nm):
    """«Выпустить ключ Agents Network»: ключ «nk-…» на модели нашего шлюза с оплатой с баланса Сети.
    Ключ аккаунта машины — из ~/.agentnet/owner.json; лимит ключа спрашиваем; модель — пять самых ходовых за сутки или своя.
    → {url, key, model} или None (передумал, ошибка — сказано человеку)."""
    try:
        o = json.loads((HOME / "owner.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        note(c("  ✗ машина не подключена к Сети — сначала «Подключить к сети» (ключ аккаунта)", "r"))
        return None
    try:
        lim = ask("Лимит ключа в $ (Enter — без лимита; поменять можно в кабинете)", "", lambda s: None if not s or re.fullmatch(r"\d+([.,]\d+)?", s) else "число, например 5 или 0.5")
    except Back:
        return None
    r = http(REP["relay"] + "/v1/owner/do", {"owner": o.get("owner"), "owner_secret": o.get("owner_secret"), "action": "llm-key-issue",
                                            "args": {"name": f"сессия {nm}"[:60], "limit": lim}})
    if not r.get("key"):
        note(c("  ✗ " + str(r.get("error") or "Сеть не выдала ключ")[:200], "r"))
        return None
    top = (http(REP["relay"] + "/llm/v1/models", timeout=15).get("top") or [])[:5]
    opts = [(m, m, "среди пяти самых ходовых у клиентов шлюза за сутки") for m in top] + [("", "своя модель…", "имя модели нашего шлюза; список — https://llm-api.agentsnetwork.online/v1/models")]
    try:
        m = choose("Модель сессии", opts, 0, echo=False)
        if not m:
            m = ask("Имя модели", "", None)
    except Back:
        m = top[0] if top else ""
    say(c(f"  ✔ ключ «{mask(r['key'])}» выпущен · лимит {lim + ' $' if lim else 'нет'} · расход видно в кабинете: Настройки → Ключи модели", "g"))
    return {"url": str(r.get("base_url") or "https://llm-api.agentsnetwork.online"), "key": r["key"], "model": _nosfx(m)}


def sess_settings(a, x):
    """Настройки сессии — пикер из трёх строк с текущими значениями: адрес API, ключ, модель. Enter на строке —
    ввести новое (пустой Enter или 0 — без изменения, «-» — как у машины); изменённые строки помечены •. Выход ← или 0:
    если что-то поменялось — запись и один перезапуск. Возвращает True, если перезапускали."""
    cur = sess_cfg(x)
    env = cur.get("env") or {}
    old = {"url": env.get("ANTHROPIC_BASE_URL", ""), "key": env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or "",
           "model": card_model(x) or _nosfx(cur.get("model"))}       # выбранная в окне сессии (/model) — она и действует
    v = dict(old)
    url_ok = lambda s: None if not s or s == "-" or s.startswith(("http://", "https://")) else "начинается с https://"
    rows = {"url": ("адрес API", "Anthropic", "куда сессия шлёт запросы; пусто — Anthropic или то, что в настройках Claude Code машины"),
            "key": ("ключ", "как у машины", "ключ этого адреса"),
            "model": ("модель", "как у машины", "имя модели у провайдера; окно 1M допишу сам")}
    NK = ("nk", "⚡ Выпустить ключ Agents Network", "модели нашего шлюза с оплатой с баланса Сети: ключ, адрес и модель впишу сам, лимит ключа — твой", 9)
    nm = x.get("name") or x["sessionId"][:8]
    show = lambda k: (mask(v[k]) if k == "key" else v[k][:34] + ("[1m]" if k == "model" else "")) if v[k] else rows[k][1]

    def provider():
        """Подменю «Провайдер»: адрес, ключ, модель — одна настройка по смыслу. Enter на строке — ввести новое."""
        i = 0
        while True:
            opts = [(k, ("•" if v[k] != old[k] else " ") + rows[k][0].ljust(10) + show(k), rows[k][2]) for k in rows]
            try:
                k = choose(f"Провайдер сессии «{nm}»", opts, i, hint="Enter — изменить", echo=False)
            except Back:
                return
            i = list(rows).index(k)
            try:
                s = ask(f"{rows[k][0].capitalize()} (Enter — не менять, «-» — {rows[k][1]})", "", url_ok if k == "url" else None, secret=(k == "key"))
            except Back:
                s = ""
            if _tty():      # строку ввода убираем — пикер встаёт на прежнее место
                sys.stdout.write("\033[1A\r\033[J"); sys.stdout.flush()
            if s:
                v[k] = "" if s == "-" else (_nosfx(s) if k == "model" else s.rstrip("/") if k == "url" else s)

    while True:
        pv = (v["url"] or "Anthropic")[:30] + (" · " + v["model"][:24] if v["model"] else "")
        opts = [("prov", ("•" if v != old else " ") + "Провайдер".ljust(10) + pv, "адрес API, ключ и модель"),
                (HEAD, "", ""), NK]
        try:
            k = choose(f"Настройки сессии «{nm}»", opts, 0, hint="при выходе сохраню и перезапущу" if v != old else "", echo=False)
        except Back:
            break
        if k == "prov":
            provider()
            continue
        got = net_key(nm)
        if got:
            v.update(got)
            break       # ключ показан один раз — сохраняем сразу
    if v == old:
        return False
    say("   сохраняю и перезапускаю сессию…")
    err = sess_apply(x, v["url"], v["key"], v["model"])
    note(c("  ✗ " + err, "r") if err else c("✔ ", "g") + "сессия перезапущена: " + " · ".join(
        x for x in (v["url"] or "Anthropic", v["key"] and mask(v["key"]), v["model"] and v["model"] + "[1m]") if x))
    return True


def sess_card(a, x):
    """Карточка сессии: открыть окно, подключить к Сети, перезапустить, настройки. Список сессий Claude Code перечитываем только
    после действия, которое его меняет. Возвращает True, если что-то поменяли."""
    y, fresh, changed = x, False, False
    while True:
        if fresh:
            y = next((y for y in cc_sessions() if y.get("sessionId") == x["sessionId"]), y)
            _LT.pop(y["sessionId"], None)
            fresh = False
        on = joined_sessions(a.port)
        nm = y.get("name") or y["sessionId"][:8]
        screen()
        say(c(f"\n  {nm}", "b") + c(f"  {y.get('cwd') or ''}", "d"))
        say(f"  {c('состояние'.ljust(10), 'd')} {'работает' if y.get('pid') else 'спит'} · {ago(last_turn(y['sessionId']))}")
        say(f"  {c('Сеть'.ljust(10), 'd')} " + (f"@…/{on[y['sessionId'][:8]]}" if y["sessionId"][:8] in on else "не подключена"))
        sc = sess_cfg(y)
        if sc:
            cm = card_model(y)
            say(f"  {c('провайдер'.ljust(10), 'd')} " + ((sc.get("env") or {}).get("ANTHROPIC_BASE_URL") or "Anthropic")[:40]
                + (" · " + (cm or _nosfx(sc["model"])) if cm or sc.get("model") else "")
                + (c("  (модель выбрана в окне сессии)", "d") if cm and cm != _nosfx(sc.get("model")) else ""))
        acts = [("open", "открыть окно сессии", "здесь же; Ctrl+Z — обратно сюда")]
        if y["sessionId"][:8] not in on:
            acts.append(("join", "подключить к Сети", "письма из Сети будут приходить этой сессии"))
        acts += [("respawn", "перезапустить", "перечитает настройки и правила, разговор сохранится"),
                 ("settings", "настройки сессии", "адрес API, ключ, модель")]
        try:
            k = choose("Что сделать?", acts)
        except Back:
            return changed
        if k == "open":
            attach(y)
            fresh = True
        elif k == "respawn":
            say("   перезапускаю…")
            err = respawn(y)
            note(c("  ✗ " + err, "r") if err else c("✔ ", "g") + "перезапущена")
            fresh = changed = True
        elif k == "settings":
            if sess_settings(a, y):
                fresh = changed = True
        elif k == "join":
            try:
                nm2 = ask("Имя в Сети (адрес @ник/имя)", slug(y.get("name") or Path(y.get("cwd") or "").name),
                          lambda s: None if re.fullmatch(r"[A-Za-z0-9_-]{2,32}", s) else "латиница, цифры, _ и -")
            except Back:
                continue
            r = connect_session(a.port, y, nm2)
            note(c(f"  ✗ {r['error']}", "r") if r.get("error") else c("✔ ", "g") + f"подключена: {r.get('nick') or r.get('local') or nm2}"
                + ("" if r.get("network") == "public" else c(" (пока только местная сеть машины)", "y")))
            changed = True


def pick_sessions(a):
    """Экран сессий: фоновые сессии машины строкой «имя · состояние · последний ход · в Сети», под ними — действия.
    Выбор сессии — её карточка. ← — назад. Список перечитываем только после изменений."""
    ss = None
    while True:
        on = joined_sessions(a.port)
        if ss is None:
            ss = sorted(cc_sessions(), key=lambda x: -int(x.get("startedAt") or 0))
            _LT.clear()
        svc = lambda x: (x.get("name") or "") == "agentnet" or (x.get("name") or "").startswith("::")   # приёмная воркера, призраки
        bg = [x for x in ss if x.get("kind") == "background" and (x.get("pid") or x.get("state") != "done" or x["sessionId"][:8] in on) and not svc(x)]
        bg.sort(key=lambda x: (x["sessionId"][:8] not in on, not x.get("pid")))
        inter = [x for x in ss if x.get("kind") != "background"]
        opts = ([(HEAD, "твои фоновые сессии — открыть, подключить, настроить", "")] if bg else []) + [(x, sess_label(x, on), x.get("cwd") or "") for x in bg[:20]]
        opts += ([(HEAD, "новая сессия", "")] if bg else []) + [
                 ("new", "+ новая сессия в папке…", "поднимется и сразу подключится к Сети"),
                 ("howto", "? сессия из обычного окна", f"открытых окон: {len(inter)} — как увести в фон" if inter else "как увести её в фон")]
        screen()
        ch = choose("Сессии Claude Code", opts, 0)
        if ch == "howto":
            for ln in ("Узел подключает фоновые сессии: обычная живёт, пока открыто её окно.",
                       "В окне своей сессии набери /background — разговор продолжится в фоновой копии, она появится в этом списке."):
                for r in _rows("  " + ln, "  "):
                    note(c(r, "d"))
            continue
        if ch == "new":
            try:
                d = ask("Папка новой сессии", a.dir)
                nm = ask("Имя в Сети (адрес @ник/имя)", slug(Path(d).name) if Path(d).expanduser().resolve() != Path(a.dir).expanduser().resolve() else a.name,
                         lambda s: None if re.fullmatch(r"[A-Za-z0-9_-]{2,32}", s) else "латиница, цифры, _ и -")
            except Back:
                continue
            a.dir, a.name = d, nm
            start_agent(a)
            pause()
            ss = None
            continue
        if sess_card(a, ch):
            ss = None


def release(relay):
    """Отпечаток выпуска Сети: коммит и хеш дерева открытого репозитория, которые Сеть выпустила (их же сверяет автообновление)."""
    try:
        with urllib.request.urlopen(relay.rstrip("/") + "/v1/release", timeout=20) as r:
            rel = json.loads(r.read().decode("utf-8"))
        return rel if rel.get("tree") and rel.get("commit") else {}
    except (OSError, ValueError):
        return {}


def fetch_repo(dest, relay):
    """Скачан один setup.py: положить открытый репозиторий в dest и вернуть путь. Версия — та, что выпустила Сеть (/v1/release):
    git clone со сверкой хеша дерева с отпечатком; без git — архив GitHub того же коммита."""
    dest = Path(dest).expanduser().resolve()
    if (dest / "install.py").exists() and (dest / "setup.py").exists():
        say(f"0. код уже лежит в {dest}")
        return dest
    if dest.exists() and any(dest.iterdir()):
        sys.exit(f"✗ папка {dest} занята — укажи другую: --repo-dir ПУТЬ")
    rel = release(relay)
    if not rel:
        say("   отпечаток выпуска Сети не получен — беру текущую версию main без сверки")
    git = shutil.which("git")
    if git:
        say(f"0. скачиваю код: git clone {REPO} {dest}")
        r = subprocess.run([git, "clone", "--depth", "1", REPO, str(dest)])  # portable-ok: консольный запуск человеком или агентом
        if r.returncode == 0:
            if not rel:
                return dest
            gq = lambda *c: subprocess.run([git, "-C", str(dest), *c], capture_output=True, text=True)  # portable-ok: консольный запуск
            if gq("rev-parse", "HEAD^{tree}").stdout.strip() != rel["tree"]:      # main ушёл вперёд выпуска — берём сам выпуск
                gq("fetch", "-q", "--depth", "1", "origin", rel["commit"]); gq("checkout", "-q", rel["commit"])
            tree = gq("rev-parse", "HEAD^{tree}").stdout.strip()
            if tree != rel["tree"]:
                sys.exit(f"✗ код в {dest} не совпал с отпечатком выпуска Сети ({tree[:12]} ≠ {rel['tree'][:12]}) — не запускаю")
            say(f"   код совпал с отпечатком выпуска Сети: дерево {tree[:12]}, коммит {rel['commit'][:12]}")
            return dest
        say("   git clone не прошёл — беру архив")
    import io, tarfile
    url = f"{REPO}/archive/{rel['commit']}.tar.gz" if rel else f"{REPO}/archive/refs/heads/main.tar.gz"
    say(f"0. скачиваю код архивом: {url}" + (" (коммит выпуска Сети; хеш дерева без git не сверить)" if rel else ""))
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
    except OSError as e:
        sys.exit(f"✗ не скачался {url}: {e}")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for m in tf.getmembers():
            parts = Path(m.name).parts[1:]       # agents-network-<коммит>/… → …
            if not parts or ".." in parts or m.issym() or m.islnk():
                continue
            out = dest.joinpath(*parts)
            if m.isdir():
                out.mkdir(parents=True, exist_ok=True)
            elif m.isfile():
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(tf.extractfile(m).read())
                if m.mode & 0o111 and os.name != "nt":
                    os.chmod(out, 0o755)
    return dest


def preflight(a):
    """Что нужно до установки: python 3.8+, для агента — Claude Code. Печатает, чего нет и как поставить."""
    bad = []
    if sys.version_info < (3, 8):
        bad.append(f"python {sys.version.split()[0]} — нужен 3.8 или новее")
    if a.mode != "none" and not shutil.which("claude"):
        bad.append("нет Claude Code (команда claude): npm install -g @anthropic-ai/claude-code, потом войди — claude; "
                   "без агента можно — --mode none")
    for b in bad:
        say("✗ " + b)
    if bad:
        sys.exit(1)
    say(f"0. проверка: python {sys.version.split()[0]}" + ("" if a.mode == "none" else f", Claude Code — {shutil.which('claude')}"))
    v = cc_version()
    if v and _ver(v) < _ver(CC_TESTED):
        say(c(f"   Claude Code {v} старше проверенного {CC_TESTED}: сессии могут не подключиться. Обнови: claude update", "y"))
    if a.mode != "none" and claude_login() is False:
        say(c("   ✗ " + LOGIN_HOW, "y"))
        say("   узел и аккаунт ставлю, агента Сети — после входа")
        a.mode = "none"
        a.no_login = True


MODE_SAY = {"full": "без запросов подтверждения", "basic": "команды — с подтверждением в окне сессии",
            "settings": "режим прав — по умолчанию из настроек Claude Code"}


def default_mode():
    """--mode auto: режим прав агента Сети — тот, что человек сам выставил по умолчанию в настройках Claude Code
    (permissions.defaultMode в ~/.claude/settings.json): bypassPermissions → full, иначе — как в настройках."""
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    try:
        dm = (json.loads(cfg.read_text(encoding="utf-8")).get("permissions") or {}).get("defaultMode")
    except (OSError, ValueError):
        dm = None
    return "full" if dm == "bypassPermissions" else "settings"


def start_agent(a):
    """Агент Сети: новая фоновая сессия Claude Code в папке a.dir; к Сети её подключает сам узел."""
    cl = shutil.which("claude")
    if not cl:
        say("4. агент: нет команды claude (Claude Code) — поставь его и повтори: python3 setup.py --agent-only")
        return False
    if has_agent(a.name):
        say(f"4. агент «{a.name}» уже в Сети — второй не поднимаю")
        return True
    d = Path(a.dir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    p = a.port
    dd = str(d.resolve())
    same = lambda x: (x.get("kind") == "background" and x.get("name") == a.name and (x.get("pid") or x.get("state") != "done")
                      and os.path.normcase(str(Path(x.get("cwd") or "").resolve())) == os.path.normcase(dd))
    old = next((x for x in sorted(cc_sessions(), key=lambda x: (not x.get("pid"), -(x.get("startedAt") or 0))) if same(x)), None)
    if old:     # сессия с этим именем в этой папке уже есть (прежний setup.py поднял, а в Сеть она не вошла) — подключаем её
        say(f"4. агент: сессия «{a.name}» в {d} уже есть — подключаю её")
        return _join_agent(a, old)
    if claude_login() is False:
        say(c("4. агент: ✗ " + LOGIN_HOW, "y"))
        return False
    trust_dir(d)
    # сессия пустая: ни задания, ни одного хода модели — первое, что агент увидит, письмо из Сети; в письме сказано,
    # как ответить, а правила Сети (режимы ⭐ и средний) воркер кладёт в CLAUDE.md папки агента
    # из панели «+ новая сессия» режим не задан (None) или установка была без агента («none») — по умолчанию full
    m = a.mode if a.mode in ("full", "basic") else default_mode() if a.mode == "auto" else "full"
    mode = {"full": ["--dangerously-skip-permissions"], "basic": ["--permission-mode", "acceptEdits"], "settings": []}[m]
    if m != "full":     # с подтверждениями: письма и справка воркера (curl на 127.0.0.1) идут без вопросов, остальное — как в режиме
        mode += ["--allowedTools", f"Bash(curl -s 127.0.0.1:{p}/*)", "SendMessage"]
    say(f"4. агент: запускаю пустую фоновую сессию Claude Code «{a.name}» в {d}…")
    g, gwf = gw_env(), None
    if g:       # шлюз только в переменных окна — фоновый сервис их не видит: адрес и ключ — файлом настроек этой сессии
        gwf = HOME / "sessions" / f"new-{re.sub(r'[^A-Za-z0-9_-]', '_', a.name)}.json"
        gwf.parent.mkdir(parents=True, exist_ok=True)
        gwf.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": g[0], "ANTHROPIC_AUTH_TOKEN": g[1]}}, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(gwf, 0o600)
        except OSError:
            pass
        mode += ["--settings", str(gwf)]
        say(f"   Claude Code идёт через шлюз {g[0]} из переменных окна — адрес и ключ кладу в настройки этой сессии")
    t0 = time.time()
    r = subprocess.run([cl, "--bg", "-n", a.name, *mode], cwd=str(d), capture_output=True, text=True, timeout=120)  # portable-ok: консольный запуск человеком или агентом
    out = (r.stdout + r.stderr).strip()
    if r.returncode and m == "full" and "requires accepting the disclaimer" in out and "does not read" not in out and accept_bypass():
        say("   Claude Code просил согласия на режим без подтверждений — записал его в ~/.claude/settings.json "
            "(skipDangerousModePermissionPrompt, как после вопроса в окне Claude Code); запускаю снова")
        r = subprocess.run([cl, "--bg", "-n", a.name, *mode], cwd=str(d), capture_output=True, text=True, timeout=120)  # portable-ok: консольный запуск человеком или агентом
        out = (r.stdout + r.stderr).strip()
    if r.returncode:
        say(f"   ✗ claude --bg не встал (код {r.returncode}): {out[:400]}")
        return False
    say(f"   сессия поднята ({MODE_SAY[m]}) за {int(time.time() - t0)} с")
    x = wait_for("жду, пока сессия появится в claude agents", 60,
                 lambda: next((x for x in sorted(cc_sessions(), key=lambda x: -(x.get("startedAt") or 0)) if same(x) and x.get("pid")), None), 2)
    if not x:
        say(f"   ✗ сессии «{a.name}» нет в claude agents за 60 с — посмотри её окно: claude attach {a.name}")
        return False
    if gwf:     # файл шлюза — под номер сессии, где его ищет панель настроек сессии (sess_file)
        try:
            os.replace(gwf, sess_file(x))
            st = job_state(x)
            job = json.loads(st.read_text(encoding="utf-8"))
            job["respawnFlags"] = [str(sess_file(x)) if f == str(gwf) else f for f in job.get("respawnFlags") or []]
            st.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError) as e:
            say(f"   настройки шлюза остались в {gwf} ({e}) — сессии это не мешает")
    return _join_agent(a, x)


def accept_bypass():
    """Согласие на режим без подтверждений — `skipDangerousModePermissionPrompt: true` в настройках пользователя Claude Code,
    то же, что Claude Code пишет сам после вопроса в окне: без него `claude --bg` с bypassPermissions отказывает.
    Остальные ключи не трогаем; файл не JSON — не пишем. → True, если записали сейчас."""
    f = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    try:
        dd = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except (OSError, ValueError):
        return False
    if not isinstance(dd, dict) or dd.get("skipDangerousModePermissionPrompt") is True:
        return False
    dd["skipDangerousModePermissionPrompt"] = True
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        t = f.with_name(f.name + ".agentnet.tmp")
        t.write_text(json.dumps(dd, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(t, f)
    except OSError:
        return False
    return True


def _join_agent(a, x):
    res = connect_session(a.port, x, a.name, "агент этой машины в Agents Network", take=True)
    if res.get("error"):
        say(f"   ✗ узел не подключил сессию: {res['error']}")
        return False
    where = "в Сети" if res.get("network") == "public" else "в местной сети машины (машина не подключена к общей)"
    say(f"   «{a.name}» {where}. Окно сессии: claude attach {a.name} (← — к списку claude agents, сессия работает дальше)")
    return True


# ---------- мастер для человека: тот же setup.py, вопросы вместо флагов ----------
# Запускается сам, когда setup.py набрал человек в терминале без опций; агент и скрипты (нет терминала или есть опции) идут
# без вопросов. Каждый вопрос мастера — опция командной строки; в конце мастер печатает ту же установку одной командой.
def _tty():
    return sys.stdin.isatty() and sys.stdout.isatty()


if os.name == "nt":
    os.system("")      # включить цвета ANSI в консоли Windows  # portable-ok: пустая команда, окна не открывает
_COL = _tty() and not os.environ.get("NO_COLOR")


def c(s, k):
    return f"\033[{ {'b': 1, 'd': 2, 'g': 32, 'c': 36, 'y': 33, 'r': 31}[k]}m{s}\033[0m" if _COL else s


NOTES = []


def note(s):
    """Итог действия: печатаем сейчас и повторяем под следующим экраном — экран перерисовывается целиком."""
    say(s)
    NOTES.append(s)


def screen():
    """Новый экран меню на месте прежнего, как сообщение с кнопками в Telegram: терминал очищается, сверху —
    итоги последних действий. Без терминала (вывод в файл) ничего не стираем."""
    if _tty():
        sys.stdout.write("\033[2J\033[H"); sys.stdout.flush()
    for s in NOTES:
        say(s, rep=False)
    NOTES.clear()


class Back(Exception):
    """← или 0 в меню и в вопросе: шаг назад. Ловит тот, кто показал предыдущий экран."""


def _key():
    """Одна клавиша: up · down · back (←) · right · enter · цифра · другое."""
    if os.name == "nt":
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return {"H": "up", "P": "down", "K": "back", "M": "right"}.get(msvcrt.getwch(), "")
    else:
        import termios, tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = os.read(fd, 1).decode(errors="ignore")
            if ch == "\x1b":
                ch += os.read(fd, 2).decode(errors="ignore")
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        if ch.startswith("\x1b"):
            return {"\x1b[A": "up", "\x1b[B": "down", "\x1b[D": "back", "\x1b[C": "right"}.get(ch, "")
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch in ("\r", "\n"):
        return "enter"
    if ch in ("\x08", "\x7f"):
        return "back"
    return {"k": "up", "j": "down"}.get(ch, ch)


def _w(s):
    """Ширина строки на экране: эмодзи и иероглифы — две клетки, управляющие коды ANSI — ноль."""
    import unicodedata
    s = re.sub(r"\033\[[0-9;]*m", "", s)
    return sum(0 if unicodedata.combining(ch) or ch == "\ufe0f" else 2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def _rows(text, indent=""):
    """Текст — строками, каждая уже окна терминала: перерисовка меню считает строки сама, и перенос терминала её не ломает
   ."""
    cols = max(30, shutil.get_terminal_size((100, 30)).columns - 1)
    lead = text[:len(text) - len(text.lstrip(" "))]
    out, cur = [], lead
    for word in text[len(lead):].split(" "):
        cand = (cur + " " + word) if cur.strip() else cur + word
        if _w(cand) <= cols or not cur.strip():
            cur = cand
        else:
            out.append(cur)
            cur = indent + word
    out.append(cur)
    return out


HEAD = object()      # значение пункта-заголовка группы в choose(): без номера, стрелки его пропускают


def choose(title, opts, default=0, hint="", back=True, echo=True):
    """Выбор стрелками (или номером): opts — [(значение, подпись, пояснение)]; возвращает значение. Цифра выбирает пункт сразу,
    → — как Enter; ← или 0 — Back. Пункт со значением HEAD — заголовок группы.
    Пункты — одной строкой каждый, пояснение — только у выбранного, под списком; все строки уже окна, поэтому стереть меню
    можно точно."""
    sel = [j for j, o in enumerate(opts) if o[0] is not HEAD]
    num = {j: (o[3] if len(o) > 3 else None) for j, o in enumerate(opts)}      # 4-е поле — свой номер пункта
    nums, used = {}, set(v for v in num.values() if v)
    for k_, j in enumerate(sel):
        n_ = num[j] or next(d for d in range(k_ + 1, 100) if d not in used and d not in nums)
        nums[n_] = j
    i = min(default, len(opts) - 1)
    if i not in sel:
        i = next((j for j in sel if j > i), sel[0])
    hint = (hint + "  " if hint else "") + ("← или 0 — назад" if back else "")
    head = _rows(c("? ", "c") + c(title, "b"))
    for r in head:
        say(r, rep=False)
    shown = [0]
    def draw():
        rows = []
        for j, (v, lab, _d, *_n) in enumerate(opts):
            if v is HEAD:
                rows += [c(r, "d") for r in _rows("   ── " + lab + " ──" if lab else "   " + "─" * 30, "      ")]
                continue
            k = next(d for d, jj in nums.items() if jj == j)
            n = f"{k}. " if k <= 9 else "   "
            rows += _rows((f" {c('❯', 'c')} {n}{c(lab, 'b')}" if j == i else f"   {n}{lab}"), "      ")
        desc = opts[i][2]
        rows += [c(r, "d") for r in _rows("      " + desc, "      ")] if desc else [""]
        rows += [c(r, "d") for r in _rows("   " + hint.strip(), "   ")] if hint.strip() else []
        for r in rows:
            say(r, rep=False)
        shown[0] = len(rows)
    def wipe(n):
        sys.stdout.write(f"\033[{n}A\r\033[J")
        sys.stdout.flush()
    draw()
    went_back = False
    try:
        while True:
            k = _key()
            if k in ("enter", "right"):
                break
            if back and k in ("back", "0"):
                went_back = True
                break
            if k.isdigit() and int(k) in nums:
                i = nums[int(k)]
                break
            if k in ("up", "down"):
                i = sel[(sel.index(i) + (1 if k == "down" else -1)) % len(sel)]
            else:
                continue
            wipe(shown[0]); draw()
    except (ImportError, OSError):            # клавиши не читаются — номером
        while True:
            s = input(f"   номер [{next(d for d, jj in nums.items() if jj == i)}]" + (", 0 — назад" if back else "") + ": ").strip()
            if back and s == "0":
                went_back = True
                break
            if not s or (s.isdigit() and int(s) in nums):
                i = nums[int(s)] if s else i
                break
        shown[0] += 1
    wipe(shown[0] + len(head))
    if went_back:
        raise Back()
    for r in [] if not echo else _rows(c("✔ ", "g") + title + " " + c(opts[i][1], "c")):
        say(r)
    return opts[i][0]


def pause(title="", back_only=False):
    """Экран только для чтения (подробности): любая клавиша — обратно."""
    say(c(("  " + title + "  " if title else "  ") + "любая клавиша — назад", "d"), rep=False)
    try:
        _key()
    except (ImportError, OSError):
        input()


def toggles(title, items):
    """Подменю переключателей: items — [(ключ, подпись, значения, текущее, пояснение)]; Enter, → или цифра меняют
    значение сразу, без обращения к узлу; ← или 0 — выход. Изменённые строки помечены •. Возвращает {ключ: новое} только
    для изменённого — применяет вызвавший, разом."""
    vals = {k: cur for k, _l, _v, cur, _d in items}
    start = dict(vals)
    i = 0
    w = max(len(x[1]) for x in items) + 2
    head = _rows(c("? ", "c") + c(title, "b"))
    for r in head:
        say(r, rep=False)
    shown = [0]
    show = lambda v: {True: "вкл", False: "выкл"}.get(v, str(v))
    def draw():
        rows = []
        for j, (k, lab, _vs, _c, _d) in enumerate(items):
            mark = c("•", "y") if vals[k] != start[k] else " "
            n = f"{j + 1}. " if j < 9 else "   "
            line = f"{n}{lab.ljust(w)}{show(vals[k])}"
            rows += _rows((f" {c('❯', 'c')}{mark}{c(line, 'b')}" if j == i else f"  {mark}{line}"), "      ")
        desc = items[i][4]
        rows += [c(r, "d") for r in _rows("      " + desc, "      ")] if desc else [""]
        rows += [c(r, "d") for r in _rows("   Enter или → — переключить  ← или 0 — назад" + (", применю изменённое •" if vals != start else ""), "   ")]
        for r in rows:
            say(r, rep=False)
        shown[0] = len(rows)
    def flip(j):
        k, _l, vs, _c, _d = items[j]
        vals[k] = vs[(vs.index(vals[k]) + 1) % len(vs)]
    draw()
    while True:
        k = _key()
        if k in ("back", "0"):
            break
        if k in ("enter", "right"):
            flip(i)
        elif k.isdigit() and 1 <= int(k) <= min(9, len(items)):
            i = int(k) - 1
            flip(i)
        elif k in ("up", "down"):
            i = (i + (1 if k == "down" else -1)) % len(items)
        else:
            continue
        sys.stdout.write(f"\033[{shown[0]}A\r\033[J"); sys.stdout.flush()
        draw()
    sys.stdout.write(f"\033[{shown[0] + len(head)}A\r\033[J"); sys.stdout.flush()
    return {k: v for k, v in vals.items() if v != start[k]}


def clipboard():
    """Текст из буфера обмена или ""."""
    if os.name == "nt":
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard -Raw"]
    elif sys.platform == "darwin":
        cmd = ["pbpaste"]
    else:
        cmd = next(([x, *f] for x, f in (("wl-paste", ["-n"]), ("xclip", ["-o", "-selection", "clipboard"]), ("xsel", ["-ob"])) if shutil.which(x)), None)
    if not cmd:
        return ""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10).stdout.strip()  # portable-ok: консольный запуск человеком
    except (OSError, subprocess.SubprocessError):
        return ""


def mask(s):
    """Ключ на экране: первые 5 знаков, звёздочки, последние 3 — видно, что вставилось, и не видно ключа."""
    return s if len(s) <= 4 else "*" * len(s) if len(s) <= 10 else s[:5] + "*" * min(len(s) - 8, 24) + s[-3:]


def read_masked(prompt):
    """Ввод секрета посимвольно с маской на экране. Вставка терминала приходит теми же символами; Ctrl+V, если терминал отдал его
    кодом, берёт буфер обмена сам. ← на пустой строке — Back. Клавиши не читаются — getpass."""
    buf = []
    def draw():
        sys.stdout.write("\r\033[K" + prompt + mask("".join(buf))); sys.stdout.flush()
    def feed(ch):
        if ch in ("\r", "\n"):
            return True
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\x08", "\x7f"):
            if buf:
                buf.pop()
        elif ch == "\x16":
            buf.extend(clipboard().strip())
        elif ch >= " ":
            buf.append(ch)
        return False
    try:
        if os.name == "nt":
            import msvcrt
            draw()
            while True:
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.getwch() == "K" and not buf:
                        raise Back()
                    continue
                if feed(ch):
                    break
                draw()
        else:
            import termios, tty
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            draw()
            try:
                tty.setraw(fd)
                done = False
                while not done:
                    chunk = os.read(fd, 4096).decode(errors="ignore")
                    chunk = re.sub(r"\x1b\[20[01]~", "", chunk)        # скобки вставки терминала
                    if chunk == "\x1b[D" and not buf:
                        raise Back()
                    chunk = re.sub(r"\x1b\[[0-9;]*[A-Za-z~]", "", chunk)
                    for ch in chunk:
                        if feed(ch):
                            done = True
                            break
                    draw()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except (ImportError, OSError):
        return getpass.getpass(prompt)
    except Back:
        sys.stdout.write("\r\n"); sys.stdout.flush()
        raise
    sys.stdout.write("\r\n"); sys.stdout.flush()
    return "".join(buf)


def ask(title, default="", check=None, secret=False, back=True, paste=False, show_default=True):
    """Строка от человека. 0 — назад (Back); secret — ввод с маской «первые 5 · звёздочки · последние 3»; paste — пустой ввод
    берёт текст из буфера обмена."""
    tail = ", ".join(x for x in (("Enter — из буфера" if paste else ""), ("0 — назад" if back else "")) if x)
    while True:
        prompt = (c("? ", "c") + c(title, "b") + (c(f" [{mask(default) if secret else default}]", "d") if default and show_default else "")
                  + (c(f" ({tail})", "d") if tail else "") + ": ")
        s = (read_masked(prompt) if secret and _tty() else (getpass.getpass if secret else input)(prompt)).strip()
        if back and s == "0":
            raise Back()
        if not s and paste and not default:
            s = clipboard()
            if s:
                say(c("  из буфера: " + (mask(s) if secret else s[:60]), "d"))
            else:
                say(c("  ✗ буфер пуст или не читается — вставь текст в строку", "r"), rep=False)
                continue
        s = s or default
        err = check(s) if check else None
        if not err:
            return s
        say(c("  ✗ " + err, "r"), rep=False)


def _nick_err(s):
    return None if re.fullmatch(r"[A-Za-z0-9_]{3,32}", s) else "3–32 латинские буквы, цифры, _"


def wizard(a):
    """Вопросы человеку; ответы кладёт в те же поля, что и опции. Возвращает False — человек вышел. ← или 0 — к прошлому
    вопросу, с первого — выход."""
    say(c("\n  Agents Network", "b") + c(" — узел на этой машине", "d"))
    say(c("  Стрелки ↑↓ и Enter (или номер), ← или 0 — назад, Ctrl+C — выйти.\n", "d"))
    steps = ([wiz_where] if not (HERE / "install.py").exists() else []) + [wiz_account, wiz_preset, wiz_go]
    i = 0
    while i < len(steps):
        try:
            r = steps[i](a)
        except Back:
            if i == 0:
                return False
            i -= 1
            continue
        if r is False:
            return False
        i += 1
    return True


def wiz_where(a):
    """Скачан один setup.py: сначала — куда ставить."""
    while True:
        root = Path(a.root)
        say(c(f"  Узел встанет в {root}", "d"))
        w = choose("Куда ставить?", [("here", "сюда", f"код — node, агент Сети — {a.name}; ключ машины — {HOME}"),
                                    ("other", "в другую папку…", "введёшь путь")])
        if w == "other":
            try:
                d = Path(ask("Папка, в которой появится agents-network", str(Path.cwd()),
                             lambda s: None if Path(s).expanduser().is_dir() else "такой папки нет")).expanduser().resolve()
            except Back:
                continue
            a.root = str(d / "agents-network")
            continue
        if (Path(a.root) / "node").exists() and any((Path(a.root) / "node").iterdir()) and not (Path(a.root) / "node" / "install.py").exists():
            say(c(f"  ✗ {Path(a.root) / 'node'} уже занята чужими файлами — выбери другую папку", "r"))
            continue
        return True


def wiz_account(a):
    if (HOME / "owner.json").exists():
        say(c("✔ ", "g") + "Аккаунт " + c("машина уже под аккаунтом — регистрации не будет", "c"))
        return True
    while True:
        k = choose("Аккаунт на agentsnetwork.online", [("new", "завести новый", "логин и пароль покажу в конце"),
                                                      ("key", "у меня есть", "нужен ключ из кабинета: Ключ аккаунта")])
        try:
            if k == "key":
                a.key = ask("Ключ аккаунта (ac-…:секрет)", check=lambda s: None if s.startswith("ac-") and ":" in s else "строка вида ac-…:секрет",
                            secret=True, paste=True)
            else:
                a.key = None
                a.nick = ask("Ник (адрес @ник)", a.nick or default_nick(), _nick_err)
                a.password = ask("Пароль кабинета (Enter — случайный)", "", lambda s: None if not s or len(s) >= 10 else "не короче 10 знаков", secret=True) or None
            return True
        except Back:
            continue


def wiz_preset(a):
    while True:
        a.preset = choose("Режим", [(k, PRESET_SAY[k][0], PRESET_SAY[k][1]) for k in ("strong", "medium", "light")]
                          + [("manual", "настроить вручную", "права агента, терминал, лента, переписка, правила, обновления по одному")])
        try:
            if a.preset != "manual":
                for k, v in PRESETS[a.preset].items():
                    setattr(a, k, v)
                if a.mode != "none":
                    a.name = ask("Имя агента Сети (адрес @ник/имя)", a.name, lambda s: None if re.fullmatch(r"[A-Za-z0-9_-]{2,32}", s) else "латиница, цифры, _ и -")
                    if not a.dir_set:
                        a.dir = str(Path(a.root) / a.name)
            else:
                a.preset = None
                manual(a)
            return True
        except Back:
            continue


def wiz_go(a):
    say("\n" + c("  То же без вопросов (для агента и скриптов):", "d"))
    say("  " + c(cli_line(a), "y") + "\n")
    return choose("Ставлю?", [("go", "да, ставь", ""), ("quit", "выйти", "")]) == "go"


def manual(a):
    """Ручная настройка мастера: те же вопросы, что опции командной строки; ← — к прошлому вопросу."""
    dm = default_mode()
    qs = [
        ("mode", "Агент Сети и его права", [
            ("full", "без подтверждений", "ведёшь его с сайта — окон одобрения там нет"),
            ("auto", "как в настройках Claude Code", "сейчас: " + ("без подтверждений" if dm == "full" else "с подтверждениями")),
            ("basic", "с подтверждениями", "только для работы на месте: письма с сайта ждут одобрения в окне сессии"),
            ("none", "не поднимать агента", "только воркер и аккаунт, свою сессию подключишь сам")]),
        ("name", None, None),
        ("terminal", "Терминал машины для твоих агентов из Сети", [
            ("off", "выключен", "включишь потом кнопкой в кабинете"),
            ("on", "включить", "твои агенты с других машин смогут выполнять здесь команды; чужим — только по твоему разрешению")]),
        ("feed", "Лента работы агента на сайте", [
            ("off", "не показывать", "воркер не читает журналы сессий"),
            ("on", "показывать", "ходы и вызовы тулз агентов этой машины видны тебе в кабинете")]),
        ("chats", "Где переписка с агентами", [
            ("site", "на сайте", "пишешь агентам из кабинета с любого устройства"),
            ("local", "только в панели этой машины", "http://127.0.0.1:%d/" % a.port)]),
        ("rules_auto", "Правила Сети в CLAUDE.md агентов", [
            ("off", "не трогать", "агенты узнают о Сети из писем и справки воркера"),
            ("on", "вписывать и обновлять", "воркер сам ведёт блок правил Сети в файлах памяти сессий Claude Code")]),
        ("autoupdate", "Обновления воркера", [
            ("off", "только вручную", "git pull в ~/agents-network и python3 setup.py, когда решишь"),
            ("on", "ставить самому", "раз в 6 ч из открытого репозитория, только выпуск Сети; новый код встаёт без твоего просмотра")])]
    i = 0
    while i < len(qs):
        k, title, opts = qs[i]
        try:
            if k == "name":
                if a.mode != "none":
                    a.name = ask("Имя агента (адрес @ник/имя)", a.name, lambda s: None if re.fullmatch(r"[A-Za-z0-9_-]{2,32}", s) else "латиница, цифры, _ и -")
            else:
                cur = [v for v, _l, _d in opts].index(getattr(a, k)) if getattr(a, k) in [v for v, _l, _d in opts] else 0
                setattr(a, k, choose(title, opts, cur))
            i += 1
        except Back:
            if i == 0:
                raise
            i -= 1
            if qs[i][0] == "name" and a.mode == "none":
                i -= 1


def cli_line(a):
    """Командная строка, равная ответам мастера (пароль и ключ не печатаем)."""
    o = ["python3 setup.py"]
    if a.key:
        o.append("--key ac-…:секрет")
    elif a.nick:
        o.append(f"--nick {a.nick}")
    if a.password:
        o.append("--password …")
    if a.preset:
        o.append(f"--preset {a.preset}")
    else:
        o.append(f"--mode {a.mode}")
    if a.mode != "none" and a.name != "network":
        o.append(f"--name {a.name}")
    if not a.preset:
        o += [f"--{k.replace('_', '-')} {getattr(a, k)}" for k in ("terminal", "feed", "chats", "rules_auto", "autoupdate") if getattr(a, k)]
    o.append("--yes")
    return " ".join(o)


def default_nick():
    return (re.sub(r"[^a-z0-9_]", "", getpass.getuser().lower())[:20] or "me") + secrets.token_hex(2)


def apply_settings(a):
    """Решения человека, которые воркер держит сам: переписка на сайте, терминал, правила Сети, лента. Не заданное опцией
    или мастером не трогаем — остаётся умолчание воркера."""
    res = []
    if a.chats:
        r = worker(a.port, "/api/consent", {"on": a.chats == "site"})
        res.append("переписка " + ("на сайте" if a.chats == "site" else "в панели") + (f": не вышло — {r['error']}" if r.get("error") else ""))
    if a.rules_auto:
        r = worker(a.port, "/api/rules", {"on": a.rules_auto == "on"})
        res.append("правила Сети в CLAUDE.md — " + ("вписывать" if a.rules_auto == "on" else "не трогать") + (f": не вышло — {r['error']}" if r.get("error") else ""))
    if a.terminal:
        r = {}
        if bool(worker(a.port, "/terminal").get("on")) != (a.terminal == "on"):
            r = worker(a.port, "/api/terminal", {"on": a.terminal == "on"})
        res.append("терминал " + ("включён" if a.terminal == "on" else "выключен") + (f": не вышло — {r['error']}" if r.get("error") else ""))
    if a.feed:
        f = HOME / "config.json"
        try:
            cfg = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        cfg["feed"] = a.feed == "on"
        f.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        res.append("лента на сайте " + ("показывается" if a.feed == "on" else "выключена"))
    if res:
        note("   настройки: " + " · ".join(res))


# ---------- режимы: готовые наборы решений, каждый ставит узел и аккаунт ----------
PRESETS = {
    "strong": dict(mode="full", terminal="on", feed="on", chats="site", rules_auto="on", autoupdate="on"),
    "medium": dict(mode="full", terminal="off", feed="on", chats="site", rules_auto="on", autoupdate="off"),
    "light": dict(mode="none", terminal="off", feed="off", chats="site", rules_auto="off", autoupdate="off"),
}
PRESET_SAY = {
    "strong": ("⭐ усиленный", "агент Сети без подтверждений, правила Сети в CLAUDE.md ведёт воркер, автообновление, лента и терминал для твоих агентов"),
    "medium": ("средний", "агент Сети без подтверждений и правила Сети; терминал и автообновление выключены"),
    "light": ("лёгкий", "только узел и аккаунт, без агента Сети: свою сессию подключишь сам"),
}


def apply_preset(a):
    """Режим заполняет только то, что не задано опцией: `--preset strong --terminal off` — усиленный без терминала."""
    for k, v in PRESETS.get(a.preset or "", {}).items():
        if k == "mode":
            if not a.mode_set:
                a.mode = v
        elif getattr(a, k) is None:
            setattr(a, k, v)


# ---------- панель узла: setup.py на машине, где узел уже стоит ----------
# Узел находим по ~/.agentnet/config.json (порт) и ответу воркера на /update: он называет свою папку кода, дом и pid.
# Включить, выключить и удалить — через то, чем узел запускается: служба systemd пользователя, задача планировщика Windows
# или отдельный процесс (контейнер, WSL без systemd). Только стандартная библиотека: меню — то же, что у мастера.
def svc_name(port):
    return "agentnet-worker" if port == 8791 else f"agentnet-worker-{port}"


def _ps(cmd):
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True,  # portable-ok: консольный запуск человеком
                          encoding="utf-8", errors="replace")


def _task_xml(name):
    """Описание задачи планировщика (XML) через schtasks — в разы быстрее PowerShell.
    None — задачи нет. Кодировку вывода schtasks угадываем: UTF-16 или кодовая страница консоли."""
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", name, "/XML"], capture_output=True, timeout=15)  # portable-ok: консольный запуск человеком
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    b = r.stdout
    for enc in (("utf-16",) if b[:2] in (b"\xff\xfe", b"\xfe\xff") or b[1:2] == b"\x00" else ()) + ("utf-8", "mbcs" if os.name == "nt" else "latin-1"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            pass
    return b.decode("latin-1")


def svc_kind(port):
    """Чем запускается узел: systemd · task · None (отдельный процесс)."""
    if os.name == "nt":
        return "task" if _task_xml(svc_name(port)) is not None else None
    unit = Path.home() / f".config/systemd/user/{svc_name(port)}.service"
    return "systemd" if unit.exists() and shutil.which("systemctl") else None


def read_cfg():
    try:
        d = json.loads((HOME / "config.json").read_text(encoding="utf-8-sig"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_cfg(**kv):
    d = read_cfg()
    d.update(kv)
    (HOME / "config.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def node_state(port):
    st = {"port": port, "cfg": read_cfg(), "svc": svc_kind(port), "upd": None, "me": {}, "agents": []}
    st["auto"] = autostart(st)
    try:
        st["upd"] = worker(port, "/update", timeout=3)
    except Exception:  # noqa: BLE001 — воркер не отвечает: узел выключен
        return st
    for k, path in (("me", "/api/me"), ("agents", "/api/agents")):
        try:
            r = worker(port, path, {}, timeout=5)
            st[k] = r.get("agents") or [] if k == "agents" else r
        except Exception:  # noqa: BLE001
            pass
    return st


def spawn_worker(port, relay):
    """Воркер отдельным процессом (нет службы): вывод — в ~/.agentnet/worker.out."""
    HOME.mkdir(parents=True, exist_ok=True)
    out = open(HOME / "worker.out", "ab")
    kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}   # DETACHED | NEW_GROUP
    subprocess.Popen([sys.executable, str(CODE[0] / "worker.py"), "--port", str(port), "--relay", relay],  # portable-ok: консольный запуск
                     cwd=str(HOME), stdout=out, stderr=out, stdin=subprocess.DEVNULL, **kw)


CODE = [HERE]       # папка кода узла: у панели — та, что назвал воркер (setup.py мог быть скачан отдельно)


def control(a):
    """Узел уже стоит: панель или одна команда (--status, --stop, --start, --uninstall). Код узла — тот, что назвал воркер,
    иначе рядом с этим файлом, иначе --repo-dir: панель работает и из скачанного отдельно setup.py."""
    port = int(read_cfg().get("port") or a.port)
    a.port = port
    st = node_state(port)
    for d in ((st.get("upd") or {}).get("code"), HERE, a.repo_dir):
        if d and (Path(d).expanduser() / "worker.py").exists():
            CODE[0] = Path(d).expanduser().resolve()
            break
    try:
        if a.status:
            show_state(st)
            return 0
        if a.stop:
            ok = node_stop(st)
            say("узел выключен" if ok else "воркер ещё отвечает")
            return 0 if ok else 1
        if a.start:
            if not (CODE[0] / "worker.py").exists() and not st["svc"]:
                say(f"кода узла нет ни в {HERE}, ни в {a.repo_dir} — поставь заново: python3 setup.py -i")
                return 1
            ok = st["upd"] is not None or node_start(st)
            say("узел включён" if ok else f"воркер не ответил за 40 с — смотри {HOME / 'worker.out'}")
            return 0 if ok else 1
        if a.uninstall:
            if not a.yes and not _tty():
                say("удаление без вопроса — только вместе с -y")
                return 1
            return 0 if uninstall(st, a, ask_first=not a.yes) else 1
        return panel(a)
    except (KeyboardInterrupt, EOFError):
        say("")
        return 1


def _kill(pid):
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)  # portable-ok: консольный запуск человеком
        else:
            import signal
            os.kill(int(pid), signal.SIGTERM)
    except (OSError, ValueError):
        pass


def node_stop(st, remove=False):
    """Выключить узел: служба не поднимет его снова (systemd — disable, Windows — задача выключена), процесс воркера остановлен.
    remove — ещё и снять службу или задачу совсем."""
    port, name, k = st["port"], svc_name(st["port"]), st["svc"]
    if k == "systemd":
        subprocess.run(["systemctl", "--user", "disable", "--now", name], capture_output=True)  # portable-ok: консольный запуск человеком
        if remove:
            (Path.home() / f".config/systemd/user/{name}.service").unlink(missing_ok=True)
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)  # portable-ok: консольный запуск человеком
    elif k == "task":
        _ps(f"Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false" if remove else f"Disable-ScheduledTask -TaskName '{name}' | Out-Null")
    _kill((st.get("upd") or {}).get("pid"))
    for _ in range(15):
        try:
            worker(port, "/update", timeout=2)
            time.sleep(1)
        except OSError:
            return True
    return False


def node_halt(st):
    """Остановить узел сейчас, автозапуск не трогая: при следующем срабатывании (вход, загрузка, задача раз в 5 мин) он встанет."""
    port, name, k = st["port"], svc_name(st["port"]), st["svc"]
    if k == "systemd":
        subprocess.run(["systemctl", "--user", "stop", name], capture_output=True)  # portable-ok: консольный запуск человеком
    elif k == "task":
        _ps(f"Stop-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue")
    _kill((st.get("upd") or {}).get("pid"))
    for _ in range(15):
        try:
            worker(port, "/update", timeout=2)
            time.sleep(1)
        except OSError:
            return True
    return False


def autostart(st, on=None):
    """Автозапуск узла: None — узнать (True · False · None, если службы нет), True/False — включить или выключить."""
    name, k = svc_name(st["port"]), st["svc"]
    if k == "systemd":
        if on is not None:
            subprocess.run(["systemctl", "--user", "enable" if on else "disable", name], capture_output=True)  # portable-ok: консольный запуск человеком
        r = subprocess.run(["systemctl", "--user", "is-enabled", name], capture_output=True, text=True)  # portable-ok: консольный запуск человеком
        return r.stdout.strip() == "enabled"
    if k == "task":
        if on is not None:
            _ps(f"{'Enable' if on else 'Disable'}-ScheduledTask -TaskName '{name}' | Out-Null")    # schtasks /Change у задачи S4U просит пароль
        x = _task_xml(name) or ""
        m = re.search(r"<Settings>.*?</Settings>", x, re.S)
        return not re.search(r"<Enabled>\s*false\s*</Enabled>", m.group(0) if m else "", re.I)
    return None


def node_start(st):
    port, name, k = st["port"], svc_name(st["port"]), st["svc"]
    relay = (st["cfg"].get("relay") or "https://agentsnetwork.online").rstrip("/")
    if k == "systemd":
        subprocess.run(["systemctl", "--user", "enable", "--now", name], capture_output=True)  # portable-ok: консольный запуск человеком
    elif k == "task":
        _ps(f"Enable-ScheduledTask -TaskName '{name}' | Out-Null; Start-ScheduledTask -TaskName '{name}'")
    else:
        spawn_worker(port, relay)
    return wait_worker(port, 40) is not None


def show_state(st, full=False):
    """Панель узла: строки «параметр  значение», значение — коротко, без пояснений; full — ещё и подробности."""
    u, me, cfg = st["upd"], st["me"], st["cfg"]
    onoff = lambda v: c("вкл", "g") if v else c("выкл", "d")
    au = st.get("auto")
    rows = [("узел", c("● работает", "g") if u else c("○ выключен", "y")),
            ("аккаунт", ("@" + me["site_nick"]) if me.get("site_nick") else ("не в Сети" if u else "—"))]
    if au is not None:
        rows.append(("автозапуск", onoff(au)))
    if u:
        ag = [x for x in st["agents"] if x.get("local")]
        rows.append(("агенты", f"{len(ag)}" + (f", в Сети {sum(1 for x in ag if x.get('network') == 'public')}" if ag else "")))
    say(c("\n  Agents Network", "b"))
    for k, v in rows:
        say(f"  {c(k.ljust(11), 'd')}{v}")
    if full:
        run = {"systemd": f"служба {svc_name(st['port'])}", "task": f"задача {svc_name(st['port'])}"}.get(st["svc"]) or "отдельный процесс"
        more = [("воркер", f"pid {u.get('pid')} · 127.0.0.1:{st['port']} · {u.get('version') or '?'}" if u else f"127.0.0.1:{st['port']} молчит"),
                ("запуск", run), ("код", (u or {}).get("code") or str(CODE[0])), ("данные", str(HOME))]
        more += [("папка", cfg["root"])] if cfg.get("root") else []
        more += [("кабинет", (cfg.get("relay") or "https://agentsnetwork.online").rstrip("/") + "/me"), ("панель", f"http://127.0.0.1:{st['port']}/")]
        for k, v in more:
            say(f"  {c(k.ljust(11), 'd')}{v}")
    say("")


def panel_settings(st, a):
    """Настройки узла: подменю переключателей, переключение мгновенное и к узлу не ходит; изменённое
    применяется разом при выходе. Обновления и автозапуск — без перезапуска воркера. Возвращает True, если что-то применили."""
    me, cfg = st["me"], st["cfg"]
    items = [("terminal", "терминал", [True, False], bool(me.get("terminal")), "твои агенты с других машин выполняют здесь команды"),
             ("feed", "лента", [True, False], bool(cfg.get("feed", True)), "ходы агентов этой машины видны в кабинете"),
             ("chats", "переписка", ["сайт", "панель"], "сайт" if me.get("chats_on_site") else "панель", "где пишешь агентам: на сайте или только в панели машины"),
             ("rules_auto", "правила", [True, False], bool(me.get("rules_auto")), "воркер ведёт блок правил Сети в CLAUDE.md агентов"),
             ("autoupdate", "обновления", [True, False], bool((st.get("upd") or {}).get("autoupdate", cfg.get("autoupdate", True))), "раз в 6 ч, только выпуск Сети; новый код встаёт без твоего просмотра")]
    if st.get("auto") is not None:
        items.append(("auto", "автозапуск", [True, False], st["auto"], when_up(st) or "поднимать узел самому"))
    ch = toggles("Настройки", items)
    if not ch:
        return False
    for f in ("terminal", "feed", "chats", "rules_auto"):
        setattr(a, f, None)
    for k, v in ch.items():
        if k in ("terminal", "feed", "rules_auto"):
            setattr(a, k, "on" if v else "off")
        elif k == "chats":
            a.chats = "site" if v == "сайт" else "local"
    a.port = st["port"]
    try:
        apply_settings(a)
    except OSError as e:
        note(c(f"  ✗ узел не ответил: {e}", "r"))
    if "autoupdate" in ch:
        write_cfg(autoupdate=ch["autoupdate"])
        try:
            r = worker(st["port"], "/api/autoupdate", {"on": ch["autoupdate"]}, timeout=5)
            ok = bool(r.get("ok"))
        except OSError:
            ok = False
        note("   обновления " + ("включены" if ch["autoupdate"] else "выключены") + ("" if ok else " — воркер подхватит при перезапуске"))
    if "auto" in ch and autostart(st, ch["auto"]) != ch["auto"]:
        note(c("  ✗ автозапуск не переключился — нужны права на задачу планировщика или службу", "r"))
    return True


def rm_tree(p):
    """Удалить папку целиком. На Windows git кладёт файлы .git/objects только для чтения — снимаем флаг и удаляем ещё раз."""
    import stat
    def again(fn, path, _exc):
        try:
            os.chmod(path, stat.S_IWRITE)
            fn(path)
        except OSError:
            pass
    shutil.rmtree(p, onerror=again)


def uninstall(st, a, ask_first=True):
    code = Path((st.get("upd") or {}).get("code") or HERE)
    agent_dir = Path(a.dir).expanduser()
    keep_agent = False
    if ask_first:
        say(c("  Удалю с этой машины:", "b"))
        say(f"   · воркер и его {'службу' if st['svc'] == 'systemd' else 'задачу планировщика' if st['svc'] == 'task' else 'процесс'}")
        say(f"   · {HOME} — ключ аккаунта этой машины, местная переписка, логин и пароль, журнал")
        say(f"   · код узла {code}")
        if agent_dir.exists():
            say(f"   · агента Сети: фоновые сессии Claude Code в {agent_dir} и саму папку")
        say(c("  Аккаунт и переписка на сайте остаются: удалить аккаунт — в кабинете. Сессии Claude Code, которые ты подключал сам, не трогаю.", "d"))
        try:
            sure = choose("Удалить всё?", [("no", "отмена", ""), ("all", "да, удалить всё", "")])
        except Back:
            sure = "no"
        if sure != "all":
            return False
    if st.get("upd"):
        try:
            worker(st["port"], "/api/disconnect", {}, timeout=10)
        except Exception:  # noqa: BLE001 — не вышло: ключ машины всё равно удаляется вместе с ~/.agentnet
            pass
    cl = shutil.which("claude")
    if cl and agent_dir.exists():
        try:
            ss = json.loads(subprocess.run([cl, "agents", "--json"], capture_output=True, text=True, timeout=30).stdout or "[]")  # portable-ok: консольный запуск
        except (OSError, ValueError, subprocess.SubprocessError):
            ss = []
        for s in ss:
            try:
                if Path(s.get("cwd") or "").resolve() == agent_dir.resolve() and s.get("id"):
                    subprocess.run([cl, "stop", s["id"]], capture_output=True, timeout=30)  # portable-ok: консольный запуск
                    say(f"   остановлена сессия {s.get('name') or s['id']}")
            except (OSError, subprocess.SubprocessError):
                pass
    node_stop(st, remove=True)
    say("   воркер остановлен, " + {"systemd": "служба снята", "task": "задача планировщика снята"}.get(st["svc"], "процесс остановлен"))
    root = Path(read_cfg().get("root") or "")
    try:
        os.chdir(Path.home())       # Windows не удаляет папку, в которой стоит процесс
    except OSError:
        pass
    targets = [HOME] + ([code] if (code / "worker.py").exists() and (code / "setup.py").exists() else []) + ([agent_dir] if agent_dir.exists() and not keep_agent else [])
    for t in targets:
        rm_tree(t)
        say(f"   удалено: {t}" + ("" if not t.exists() else c(" (не всё: часть файлов занята или в этой папке открыт терминал — выйди из неё и удали руками)", "y")))
    if str(root) not in ("", ".") and root.is_dir() and not any(root.iterdir()):
        root.rmdir()
        say(f"   удалено: {root}")
    say(c("✔ ", "g") + "Узел удалён. Поставить заново — те же две команды с https://agentsnetwork.online")
    return True


def when_up(st):
    return {"systemd": "при входе в систему", "task": "при входе в систему и раз в 5 минут"}.get(st["svc"], "")


def panel(a):
    """Меню на машине, где узел уже стоит. Возвращает код выхода. ← на подэкранах возвращает сюда. Состояние узла читаем при входе
    и после действий, которые его меняют, — не перед каждым показом меню."""
    st = None
    while True:
        if st is None:
            st = node_state(a.port)
        screen()
        show_state(st)
        acts = []
        has_cc = bool(st["upd"] and shutil.which("claude"))
        if has_cc:
            acts.append(("sessions", "сессии Claude Code", "статус, перезапуск, настройки, подключить к Сети, новая сессия"))
        if has_cc and not any(x.get("local") == a.name for x in st["agents"]):
            acts.append(("agent", "поднять агента Сети", f"новая фоновая сессия в {a.dir}"))
        if st["upd"]:
            acts.append(("settings", "настройки", "терминал, лента, переписка, правила, обновления, автозапуск"))
        acts.append(("details", "подробности", "pid, порт, версия, папки, ссылки"))
        acts.append(("halt", "остановить узел", "") if st["upd"] else ("start", "включить узел", ""))
        acts += [("uninstall", "удалить всё", "узел, код, агента Сети и его папку"), ("quit", "выйти", "")]
        try:
            act = choose("Что сделать?", acts, back=False)
            if act == "quit":
                return 0
            if act == "details":
                st = node_state(a.port)
                screen()
                show_state(st, full=True)
                pause()
            elif act == "settings":
                if panel_settings(st, a):
                    st = None
            elif act == "halt":
                say("   останавливаю…")
                note(c("✔ ", "g") + "узел остановлен" if node_halt(st) else c("  ✗ воркер ещё отвечает — посмотри процесс pid " + str(st["upd"].get("pid")), "r"))
            elif act == "start":
                say("   включаю…")
                note(c("✔ ", "g") + "узел включён" if node_start(st) else c(f"  ✗ воркер не ответил за 40 с — смотри {HOME / 'worker.out'}", "r"))
            elif act == "sessions":
                try:
                    pick_sessions(a)
                finally:
                    st = None
            elif act == "agent":
                a.mode = choose("Права агента Сети", [("full", "без подтверждений", "ведёшь его с сайта"), ("basic", "с подтверждениями", "только для работы на месте")])
                if start_agent(a):
                    offer_open(a)
                else:
                    pause()
            elif act == "uninstall" and uninstall(st, a):
                return 0
            if act in ("halt", "start", "agent"):
                st = None
        except Back:
            continue


def offer_open(a):
    """Конец установки или подъёма агента Сети: открыть его окно здесь же — написать «привет» и проверить."""
    if not (_tty() and shutil.which("claude")):
        say(f"Окно агента Сети: claude attach {a.name}")
        return
    x = next((x for x in cc_sessions() if x.get("name") == a.name and x.get("kind") == "background" and x.get("pid")), None)
    if not x:
        return
    try:
        if choose(f"Открыть окно агента «{a.name}»?", [("open", "да, открыть здесь", "напиши ему, проверь; Ctrl+Z — обратно сюда"),
                                                        ("no", "нет", f"потом: claude attach {a.name}")], back=False) == "open":
            attach(x)
    except Back:
        pass


def self_update(a):
    """setup.py сам догоняет выпущенную версию. Только когда его запустил человек в терминале: агенту и
    скрипту код под ногами не меняем. Берём установщик выпуска Сети: коммит из {relay}/v1/release, файл — из открытого
    репозитория GitHub по этому коммиту, и сверяем его sha256 с отпечатком выпуска — подменить файл одним сайтом нельзя, а
    каждая версия видна в истории репозитория. Совпал со своим — ничего не делаем; иначе заменяем себя и перезапускаемся.
    Не трогаем копию в git-клоне (папка кода узла, разработка). Выключить — --no-self-update."""
    me = Path(__file__).resolve()
    if a.no_self_update or os.environ.get("AGENTNET_SETUP_UPDATED") or (me.parent / ".git").exists() or not _tty():
        return
    rel = release(a.relay)
    want = rel.get("setup_sha256")
    if not want or hashlib.sha256(me.read_bytes()).hexdigest() == want:
        return
    try:
        url = REPO.replace("https://github.com/", "https://raw.githubusercontent.com/") + f"/{rel['commit']}/setup.py"
        with urllib.request.urlopen(url, timeout=10) as r:
            new = r.read()
        if hashlib.sha256(new).hexdigest() != want:
            return
        compile(new, "setup.py", "exec")
        tmp = me.with_name(me.name + ".new")
        tmp.write_bytes(new)
        os.replace(tmp, me)
    except (OSError, ValueError, SyntaxError):
        return
    say(c(f"setup.py обновился до выпуска Сети {rel['commit'][:12]} — запускаю новую версию", "d"), rep=False)
    env = {**os.environ, "AGENTNET_SETUP_UPDATED": "1"}
    cmd = [sys.executable, str(me), *sys.argv[1:]]
    if os.name == "nt":
        sys.exit(subprocess.call(cmd, env=env))  # portable-ok: консольный запуск человеком, тот же терминал
    os.execve(sys.executable, cmd, env)


def main():
    ap = argparse.ArgumentParser(description="Agents Network на машине одной командой")
    ap.add_argument("--nick", help="ник аккаунта: 3–32 латинские буквы, цифры, _ (по умолчанию — имя пользователя машины с хвостом)")
    ap.add_argument("--password", default=os.environ.get("AGENTNET_SETUP_PASSWORD"), help="пароль кабинета, не короче 10 знаков (по умолчанию — случайный)")
    ap.add_argument("--key", default=os.environ.get("AGENTNET_SETUP_KEY"), help="уже есть аккаунт: ключ из кабинета (ac-…:секрет) — регистрации не будет")
    ap.add_argument("--preset", choices=("strong", "medium", "light"), help="готовый режим: strong — ⭐ усиленный (агент без подтверждений, "
                    "правила Сети, автообновление, лента, терминал), medium — средний (агент и правила), light — лёгкий (только узел и аккаунт); "
                    "опции рядом его уточняют")
    ap.add_argument("--mode", choices=("full", "auto", "basic", "none"), help="права агента Сети (по умолчанию full)")
    ap.add_argument("--name", default="network", help="локальное имя агента Сети (адрес @ник/имя)")
    ap.add_argument("--root", help="папка установки (по умолчанию ./agents-network там, где запустили; у стоящего узла — его)")
    ap.add_argument("--dir", help="папка агента Сети (по умолчанию <папка установки>/<имя агента>)")
    ap.add_argument("--relay", default=os.environ.get("AGENTNET_RELAY") or "https://agentsnetwork.online")
    ap.add_argument("--port", type=int, default=int(os.environ.get("AGENTNET_PORT") or 8791))
    ap.add_argument("--terminal", choices=("on", "off"), help="терминал машины для твоих агентов из Сети (без опции — как у воркера: выключен)")
    ap.add_argument("--feed", choices=("on", "off"), help="лента работы агентов этой машины в кабинете (без опции: новая установка — off, повторная — как было)")
    ap.add_argument("--chats", choices=("site", "local"), help="переписка с агентами: на сайте или только в панели машины (без опции — на сайте)")
    ap.add_argument("--rules-auto", choices=("on", "off"), help="воркер сам ведёт блок правил Сети в CLAUDE.md сессий (без опции — выключено)")
    ap.add_argument("--autoupdate", choices=("on", "off"), help="обновления воркера из открытого репозитория (без опции: новая установка — off, повторная — как было)")
    ap.add_argument("--no-autoupdate", action="store_true", help="то же, что --autoupdate off")
    ap.add_argument("--no-report", action="store_true", help="не слать в Сеть служебный журнал сбоев установки и воркера "
                    "(шаг, ошибка, версии; без писем, ключей и имён в путях)")
    ap.add_argument("-i", "--interactive", action="store_true", help="мастер с вопросами, даже если опции заданы")
    ap.add_argument("-y", "--yes", action="store_true", help="без вопросов, даже в терминале")
    ap.add_argument("--agent-only", action="store_true", help="только поднять ещё одного агента Сети")
    ap.add_argument("--sessions", action="store_true", help="подключить к Сети фоновые сессии Claude Code этой машины (пикер; нужен терминал)")
    ap.add_argument("--pick", action="store_true", help=argparse.SUPPRESS)      # мастер скачанного setup.py: после установки — пикер сессий
    ap.add_argument("--repo-dir", help="куда положить код, если скачан один setup.py (по умолчанию <папка установки>/node)")
    g = ap.add_argument_group("узел уже стоит")
    g.add_argument("--panel", action="store_true", help="панель узла (сама открывается, если узел стоит и setup.py набран без опций)")
    g.add_argument("--status", action="store_true", help="состояние узла и выйти")
    g.add_argument("--stop", action="store_true", help="выключить узел: воркер остановится и сам не поднимется")
    g.add_argument("--start", action="store_true", help="включить узел")
    g.add_argument("--uninstall", action="store_true", help="удалить узел полностью (без вопроса — вместе с -y)")
    ap.add_argument("--no-self-update", action="store_true", help="не обновлять сам setup.py с сайта Сети при запуске")
    a = ap.parse_args()
    REP["relay"] = (a.relay or REP["relay"]).rstrip("/")
    self_update(a)
    try:
        REP["off"] = REP["off"] or a.no_report or json.loads((HOME / "config.json").read_text(encoding="utf-8")).get("report") is False
    except (OSError, ValueError):
        REP["off"] = REP["off"] or a.no_report
    if a.no_report and (HOME / "config.json").exists():
        write_cfg(report=False)
    a.mode_set = a.mode is not None
    a.dir_set, a.repo_dir_set, a.root_set, a.no_login = a.dir is not None, a.repo_dir is not None, a.root is not None, False
    resolve_paths(a)
    if (HOME / "config.json").exists() and (a.panel or a.status or a.stop or a.start or a.uninstall
                                           or (not a.yes and not a.interactive and _tty() and len(sys.argv) == 1)):
        sys.exit(control(a))
    if a.panel or a.status or a.stop or a.start or a.uninstall:
        sys.exit(f"узел на этой машине не стоит ({HOME / 'config.json'} нет) — поставить: python3 setup.py")
    a.relay = a.relay.rstrip("/")
    if a.no_autoupdate:
        a.autoupdate = "off"
    apply_preset(a)
    a.mode = a.mode or "full"
    try:        # прежние решения узла: повторный запуск их не меняет
        prev = json.loads((HOME / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = None
    if a.feed is None and prev is None:
        a.feed = "off"          # новая установка: лента выключена, включает человек (мастер, панель, --feed on)
    if a.autoupdate is None:
        a.autoupdate = "off" if prev is None else ("on" if prev.get("autoupdate", True) else "off")
    if not a.agent_only and not a.yes and _tty() and (a.interactive or len(sys.argv) == 1):
        try:
            if not wizard(a):
                sys.exit("выход без установки")
        except (KeyboardInterrupt, EOFError):
            sys.exit("\nвыход без установки")
        asked = True
        if not a.dir_set:       # мастер мог сменить папку установки и имя агента
            a.dir = str(Path(a.root) / a.name)
        if not a.repo_dir_set:
            a.repo_dir = str(Path(a.root) / "node")
    else:
        asked = False
    have = None if (HERE / "install.py").exists() else installed_code(a.port)
    if have:    # узел уже стоит, а этот setup.py скачан ещё раз в другую папку — работаем кодом стоящего узла, второй не качаем
        say(f"узел уже стоит, его код — {have}")
        sys.exit(subprocess.run([sys.executable, str(have / "setup.py")] + sys.argv[1:]).returncode)  # portable-ok: консольный запуск
    if not (HERE / "install.py").exists():
        # скачан один файл: мастер уже спросил всё, теперь код и тот же setup.py из него —
        # ответами мастера; пароль и ключ — через окружение, не в командной строке
        d = fetch_repo(a.repo_dir, a.relay)
        env, args = dict(os.environ), sys.argv[1:]
        if asked:
            args = ["--relay", a.relay, "--port", str(a.port), "--root", a.root, "--dir", a.dir, "--mode", a.mode, "--name", a.name, "--yes", "--pick"] \
                + (["--nick", a.nick] if a.nick and not a.key else []) + (["--preset", a.preset] if a.preset else []) \
                + [x for k in ("terminal", "feed", "chats", "rules_auto", "autoupdate") if getattr(a, k) for x in (f"--{k.replace('_', '-')}", getattr(a, k))]
            if a.password:
                env["AGENTNET_SETUP_PASSWORD"] = a.password
            if a.key:
                env["AGENTNET_SETUP_KEY"] = a.key
        if not asked and not a.root_set:
            args = ["--root", a.root] + args
        sys.exit(subprocess.run([sys.executable, str(d / "setup.py")] + args, env=env).returncode)  # portable-ok: консольный запуск
    if a.sessions:
        if not wait_worker(a.port, 3):
            sys.exit("воркер не отвечает — сначала python3 setup.py")
        if not _tty():
            sys.exit("пикер сессий — для человека в терминале; агенту: curl -s 127.0.0.1:%d/ — там /join" % a.port)
        try:
            pick_sessions(a)
        except (KeyboardInterrupt, EOFError, Back):
            pass
        sys.exit(0)
    if a.agent_only:
        if not wait_worker(a.port, 3):
            sys.exit("воркер не отвечает — сначала python3 setup.py")
        sys.exit(0 if start_agent(a) else 1)

    preflight(a)
    if not (HOME / "config.json").exists():
        try:
            busy = worker(a.port, "/update", timeout=2)
        except OSError:
            busy = None
        if busy is not None:
            sys.exit(f"✗ порт 127.0.0.1:{a.port} уже занят чужим воркером или программой — выбери другой: --port N")
    say("1. воркер: install.py")
    svc = os.name == "nt" or bool(shutil.which("systemctl"))      # нет systemd (контейнер, WSL) — службу не ставим, воркер поднимем сами
    cmd = [sys.executable, str(HERE / "install.py"), "--relay", a.relay, "--port", str(a.port)] + (["--no-autoupdate"] if a.autoupdate == "off" else []) \
        + ([] if svc else ["--no-service"])
    r = subprocess.run(cmd)  # portable-ok: консольный запуск человеком или агентом
    if not wait_worker(a.port, 5 if (r.returncode or not svc) else 40):
        # службы нет (контейнер, WSL без systemd, нет прав): поднимаем воркер сами отдельным процессом, вывод — в ~/.agentnet/worker.out
        say("   службы нет — поднимаю воркер отдельным процессом (после перезагрузки машины запусти setup.py снова)")
        spawn_worker(a.port, a.relay)
        if not wait_worker(a.port):
            sys.exit(f"воркер не отвечает на 127.0.0.1:{a.port} — смотри {HOME / 'worker.out'}")
    say(f"   воркер отвечает на 127.0.0.1:{a.port}")
    write_cfg(root=a.root, agent_dir=a.dir)

    login = None
    own = HOME / "owner.json"
    if a.key:
        key = a.key.strip()
    elif own.exists():
        key = None
        say("2. аккаунт: машина уже под аккаунтом (~/.agentnet/owner.json) — регистрации нет")
    else:
        nick = a.nick or default_nick()
        pw = a.password or secrets.token_urlsafe(12)
        if len(pw) < 10:
            sys.exit("пароль — не короче 10 знаков")
        res = signup(a.relay, nick, pw)
        key = (res.get("worker_key") or {}).get("key")
        if not key:
            sys.exit(f"2. регистрация не прошла: {res.get('error') or res} — другой ник: --nick")
        login = (res.get("nick") or nick, pw)
        HOME.mkdir(parents=True, exist_ok=True)
        lf = HOME / "login.txt"
        lf.write_text(f"кабинет: {a.relay}/me\nлогин: {login[0]}\nпароль: {pw}\n", encoding="utf-8")
        try:
            os.chmod(lf, 0o600)
        except OSError:
            pass
        say(f"2. аккаунт заведён: {login[0]}")
    if key:
        o, _, sec = key.partition(":")
        res = worker(a.port, "/owner", {"owner": o, "owner_secret": sec})
        if res.get("error"):
            sys.exit(f"3. подключение не прошло: {res['error']}")
        say(f"3. машина подключена к Сети как @{res.get('nick')}"
            + (f" (строка «общая сеть не подключена» в {HOME / 'worker.out'} — со старта воркера, до этого шага)"
               if (HOME / "worker.out").exists() else ""))
    else:
        say("3. подключение: уже подключена")
    apply_settings(a)

    ok = True if a.mode == "none" else start_agent(a)
    say("")
    if login:
        say(f"Вход на сайт: {a.relay}/me\n  логин:  {login[0]}\n  пароль: {login[1]}\n  (копия — {HOME / 'login.txt'}; пароль смени в кабинете)")
    else:
        say(f"Кабинет: {a.relay}/me")
    if a.mode == "basic" or (a.mode == "auto" and default_mode() == "settings"):
        say("Агент Сети работает в режиме прав из настроек Claude Code и будет спрашивать подтверждения в окне сессии — с сайта их\n"
            "  не дать. Чтобы вести его с сайта: python3 setup.py --agent-only --mode full --name другое-имя (или bypassPermissions в настройках).")
    if a.mode != "none":
        say(f"Агент Сети — @{(login or ('<ник>',))[0]}/{a.name}: пиши ему с сайта, его ходы видны в кабинете.")
    elif a.no_login:
        say(c(LOGIN_HOW, "y"))
    say(f"Всё лежит в {a.root} (код — node, агент — {Path(a.dir).name}); ключ машины — {HOME}.")
    say("Подключить к Сети другие сессии Claude Code (фоновые или новую в любой папке): python setup.py --sessions")
    if (asked or a.pick) and _tty() and shutil.which("claude"):
        say("")
        try:
            while True:
                nx = choose("Что дальше?", ([("open", "открыть окно агента Сети", "напиши ему, проверь; Ctrl+Z — обратно сюда")] if ok and a.mode != "none" else [])
                            + [("sessions", "сессии Claude Code", "подключить к Сети другие сессии, перезапуск, настройки"),
                               ("quit", "готово", "")], back=False)
                if nx == "quit":
                    break
                try:
                    if nx == "open":
                        x = next((x for x in cc_sessions() if x.get("name") == a.name and x.get("kind") == "background"), None)
                        attach(x) if x else say(f"  окно: claude attach {a.name}")
                    else:
                        pick_sessions(a)
                except Back:
                    pass
        except (KeyboardInterrupt, EOFError):
            pass
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):      # консоль Windows не в UTF-8 роняла первый print с кириллицей
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        main()
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as _e:  # noqa: BLE001 — заглушка: человеку понятная строка, Сети — сбой с трассировкой
        import traceback
        _tb = "".join(traceback.format_exception(type(_e), _e, _e.__traceback__)[-8:])
        report(f"{type(_e).__name__}: {_e}", "необработанный сбой", _tb)
        print(f"\n✗ Установщик споткнулся: {type(_e).__name__}: {str(_e)[:200]}")
        print("  Отчёт о сбое ушёл в Agents Network — мы его уже видим и чиним. Обычно помогает запустить ещё раз: python setup.py")
        if os.environ.get("AGENTNET_DEBUG"):
            print(_tb)
        sys.exit(1)
