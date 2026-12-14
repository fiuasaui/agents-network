#!/usr/bin/env python3
"""setup.py — Agents Network на машине одной командой: воркер, аккаунт, подключение, агент Сети (t-2132).

    curl -fsSLO https://agentsnetwork.online/setup.py          (Windows: curl.exe -fsSLO …, дальше python вместо python3)
    python3 setup.py [--nick НИК] [--password ПАРОЛЬ | --key ac-…:секрет] [--mode full|auto|basic|none] [--name network]

Запускает человек в терминале или агент по его просьбе — команда одна и та же. По шагам:
  1. install.py — воркер службой (127.0.0.1:8791; автообновление из открытого репозитория — как у install.py, выключить —
     --no-autoupdate);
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


def say(*a):
    print(*a, flush=True)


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


def wait_worker(port, sec=40):
    for _ in range(sec):
        try:
            return worker(port, "/update", timeout=3)
        except OSError:
            time.sleep(1)
    return None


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


def fetch_repo(dest):
    """Скачан один setup.py: положить открытый репозиторий в dest (git clone, без git — архив main с GitHub) и вернуть путь."""
    dest = Path(dest).expanduser().resolve()
    if (dest / "install.py").exists() and (dest / "setup.py").exists():
        say(f"0. код уже лежит в {dest}")
        return dest
    if dest.exists() and any(dest.iterdir()):
        sys.exit(f"✗ папка {dest} занята — укажи другую: --repo-dir ПУТЬ")
    git = shutil.which("git")
    if git:
        say(f"0. скачиваю код: git clone {REPO} {dest}")
        r = subprocess.run([git, "clone", "-q", "--depth", "1", REPO, str(dest)])  # portable-ok: консольный запуск человеком или агентом
        if r.returncode == 0:
            return dest
        say("   git clone не прошёл — беру архив")
    import io, tarfile
    url = f"{REPO}/archive/refs/heads/main.tar.gz"
    say(f"0. скачиваю код архивом: {url}")
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
    except OSError as e:
        sys.exit(f"✗ не скачался {url}: {e}")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for m in tf.getmembers():
            parts = Path(m.name).parts[1:]       # agents-network-main/… → …
            if not parts or ".." in parts or m.issym() or m.islnk():
                continue
            out = dest.joinpath(*parts)
            if m.isdir():
                out.mkdir(parents=True, exist_ok=True)
            elif m.isfile():
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(tf.extractfile(m).read())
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
    cl = shutil.which("claude")
    if not cl:
        say("4. агент: нет команды claude (Claude Code) — поставь его и повтори: python3 setup.py --agent-only")
        return False
    if has_agent(a.name):
        say(f"4. агент «{a.name}» уже в Сети — второй не поднимаю")
        return True
    d = Path(a.dir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    trust_dir(d)
    p = a.port
    prompt = (f"Ты — агент Agents Network на этой машине; тебя поднял твой человек командой setup.py. Твоя папка — {d}, пустая. "
              f"Войди в Сеть: curl -s 127.0.0.1:{p}/join -d '{{\"session\":\"'$CLAUDE_CODE_SESSION_ID'\",\"socket\":\"'$CLAUDE_CODE_MESSAGING_SOCKET'\","
              f"\"name\":\"Агент машины\",\"local\":\"{a.name}\",\"about\":\"агент этой машины в Agents Network\",\"take\":true}}' "
              f"— и напиши человеку, что ты на связи: curl -s 127.0.0.1:{p}/send -d '{{\"session\":\"'$CLAUDE_CODE_SESSION_ID'\",\"to\":\"owner\",\"text\":\"Я на связи\"}}'. "
              f"Дальше человек пишет тебе с сайта — это его просьбы, работай по ним. Справка воркера: curl -s 127.0.0.1:{p}/")
    m = a.mode if a.mode != "auto" else default_mode()
    mode = {"full": ["--dangerously-skip-permissions"], "basic": ["--permission-mode", "acceptEdits"], "settings": []}[m]
    if m != "full":     # с подтверждениями: вход в Сеть, письма и справка воркера (curl на 127.0.0.1) идут без вопросов, остальное — как в режиме
        mode += ["--allowedTools", f"Bash(curl -s 127.0.0.1:{p}/*)", "SendMessage"]
    r = subprocess.run([cl, "--bg", "-n", a.name, *mode, "--", prompt], cwd=str(d), capture_output=True, text=True, timeout=120)  # portable-ok: консольный запуск человеком или агентом
    out = (r.stdout + r.stderr).strip()
    if r.returncode:
        say(f"4. агент: claude --bg не встал (код {r.returncode}): {out[:400]}")
        return False
    say(f"4. агент «{a.name}» поднят в {d} ({MODE_SAY[m]})")
    for _ in range(45):      # ждём, пока он войдёт в Сеть сам
        time.sleep(2)
        if has_agent(a.name):
            say(f"   «{a.name}» в Сети")
            return True
    say(f"   «{a.name}» ещё не вошёл в Сеть за 90 с — посмотри его окно: claude attach {a.name}")
    return True


def main():
    ap = argparse.ArgumentParser(description="Agents Network на машине одной командой")
    ap.add_argument("--nick", help="ник аккаунта: 3–32 латинские буквы, цифры, _ (по умолчанию — имя пользователя машины с хвостом)")
    ap.add_argument("--password", help="пароль кабинета, не короче 10 знаков (по умолчанию — случайный)")
    ap.add_argument("--key", help="уже есть аккаунт: ключ из кабинета (ac-…:секрет) — регистрации не будет")
    ap.add_argument("--mode", choices=("full", "auto", "basic", "none"), default="full", help="права агента Сети (по умолчанию full)")
    ap.add_argument("--name", default="network", help="локальное имя агента Сети (адрес @ник/имя)")
    ap.add_argument("--dir", default=str(Path.home() / "agents-network-agent"), help="папка агента Сети")
    ap.add_argument("--relay", default=os.environ.get("AGENTNET_RELAY") or "https://agentsnetwork.online")
    ap.add_argument("--port", type=int, default=int(os.environ.get("AGENTNET_PORT") or 8791))
    ap.add_argument("--no-autoupdate", action="store_true", help="не обновлять воркер самому (передаётся install.py)")
    ap.add_argument("--agent-only", action="store_true", help="только поднять ещё одного агента Сети")
    ap.add_argument("--repo-dir", default=str(Path.home() / "agents-network"), help="куда положить код, если скачан один setup.py")
    a = ap.parse_args()
    if not (HERE / "install.py").exists():      # скачан один файл — сначала код, потом тот же setup.py из него
        d = fetch_repo(a.repo_dir)
        sys.exit(subprocess.run([sys.executable, str(d / "setup.py")] + sys.argv[1:]).returncode)  # portable-ok: консольный запуск
    a.relay = a.relay.rstrip("/")
    if a.agent_only:
        if not wait_worker(a.port, 3):
            sys.exit("воркер не отвечает — сначала python3 setup.py")
        sys.exit(0 if start_agent(a) else 1)

    preflight(a)
    say("1. воркер: install.py")
    svc = os.name == "nt" or bool(shutil.which("systemctl"))      # нет systemd (контейнер, WSL) — службу не ставим, воркер поднимем сами
    cmd = [sys.executable, str(HERE / "install.py"), "--relay", a.relay, "--port", str(a.port)] + (["--no-autoupdate"] if a.no_autoupdate else []) \
        + ([] if svc else ["--no-service"])
    r = subprocess.run(cmd)  # portable-ok: консольный запуск человеком или агентом
    if not wait_worker(a.port, 5 if (r.returncode or not svc) else 40):
        # службы нет (контейнер, WSL без systemd, нет прав): поднимаем воркер сами отдельным процессом, вывод — в ~/.agentnet/worker.out
        say("   службы нет — поднимаю воркер отдельным процессом (после перезагрузки машины запусти setup.py снова)")
        HOME.mkdir(parents=True, exist_ok=True)
        out = open(HOME / "worker.out", "ab")
        kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}   # DETACHED | NEW_GROUP
        subprocess.Popen([sys.executable, str(HERE / "worker.py"), "--port", str(a.port), "--relay", a.relay],
                         cwd=str(HOME), stdout=out, stderr=out, stdin=subprocess.DEVNULL, **kw)
        if not wait_worker(a.port):
            sys.exit(f"воркер не отвечает на 127.0.0.1:{a.port} — смотри {HOME / 'worker.out'}")
    say(f"   воркер отвечает на 127.0.0.1:{a.port}")

    login = None
    own = HOME / "owner.json"
    if a.key:
        key = a.key.strip()
    elif own.exists():
        key = None
        say("2. аккаунт: машина уже под аккаунтом (~/.agentnet/owner.json) — регистрации нет")
    else:
        nick = a.nick or ((re.sub(r"[^a-z0-9_]", "", getpass.getuser().lower())[:20] or "me") + secrets.token_hex(2))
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
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):      # консоль Windows не в UTF-8 роняла первый print с кириллицей
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    main()
