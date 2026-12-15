#!/usr/bin/env python3
"""install.py — установка сети агентов на машину человека: хук в настройки Claude Code и воркер как служба.

python3 install.py [--relay URL] [--port 8791] [--hook] [--project DIR] [--no-service] [--no-autoupdate] [--system] [--dry-run]
  · воркер сам обновляется из этого git-клона (раз в 6 ч и по подсказке Сети, только код с отпечатком Сети);
    --no-autoupdate — выключить (обновлять руками: git pull и перезапуск службы);
  · воркер сам пишет сообщения в сокет сессии — хук не обязателен; --hook ставит и его (нужен, если режим доступа
    сессии переключают на ходу). Хук дописывает в ~/.claude/settings.json (или DIR/.claude/settings.json с --project) асинхронный хук SessionStart
    `python3 <репозиторий>/hook.py` — только дописывает, чужие настройки не трогает; повторный запуск ничего не дублирует;
  · воркер: на Linux с systemd — пользовательская служба agentnet-worker (живёт после перезагрузки), на Windows — задача
    планировщика agentnet-worker текущего пользователя (без администратора; при входе и раз в 5 мин зовёт
    `pythonw install.py --ensure`, окно не появляется; --system — S4U при старте системы, нужен администратор), иначе печатает
    команду запуска; конфигурация — ~/.agentnet/config.json (папка — переменная AGENTNET_HOME);
  · в конце печатает ссылку на панель человека (`worker.py link`) и проверку установки (`check.py`: порт только 127.0.0.1,
    права папки с секретами, код совпадает с открытым репозиторием, адрес Сети). Не встала служба, на порту чужой воркер
    или проверка красная — «установка не закончена» и код 1, ссылки на панель нет (t-2126: раньше печатал успех после отказа).
Хук начинает работать в сессиях, запущенных ПОСЛЕ установки (Claude Code читает настройки при старте сессии).
"""
import argparse, json, os, shutil, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("AGENTNET_HOME", Path.home() / ".agentnet"))


def add_hook(settings: Path, cmd: str, dry: bool):
    d = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    hooks = d.setdefault("hooks", {}).setdefault("SessionStart", [])
    if any(h.get("command") == cmd for g in hooks for h in g.get("hooks", [])):
        return "хук уже стоит: " + str(settings)
    hooks.append({"hooks": [{"type": "command", "command": cmd, "async": True}]})
    if dry:
        return "будет дописан хук в " + str(settings)
    settings.parent.mkdir(parents=True, exist_ok=True)
    if settings.exists():
        shutil.copy2(settings, settings.with_suffix(".json.bak-agentnet"))
    settings.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "хук дописан в " + str(settings) + " (копия прежнего — .bak-agentnet)"


def ps_q(s) -> str:
    """Строка в одинарных кавычках PowerShell: апостроф удваивается (путь C:\\Users\\O'Brien)."""
    return "'" + str(s).replace("'", "''") + "'"


def win_ensure(relay: str, port: int, home: Path):
    """Запуск по задаче планировщика (pythonw: без консоли и без окна): воркер жив на своём порту — выход, нет — поднять его
    скрытым. Раньше это делал PowerShell раз в 5 мин: у задачи под входом пользователя его окно мелькало, путь с кириллицей
    ломал скрипт в ASCII (первый прогон на ноутбуках, t-2126)."""
    import socket
    with socket.socket() as s:
        s.settimeout(2)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return 0
    home.mkdir(parents=True, exist_ok=True)
    py = Path(sys.executable)
    py = py.with_name("python.exe") if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists() else py
    env = {**os.environ, "PYTHONUTF8": "1", "AGENTNET_HOME": str(home)}
    flags = 0x08000000 | 0x00000200      # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    with open(home / "worker.out", "ab") as out:
        for extra in (0x01000000, 0):       # CREATE_BREAKAWAY_FROM_JOB — пережить конец задачи; где запрещено — без него
            try:
                subprocess.Popen([str(py), str(HERE / "worker.py"), "--port", str(port), "--relay", relay], cwd=str(home), env=env,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, creationflags=flags | extra, close_fds=True)
                return 0
            except OSError:
                continue
    return 1


def svc_name(port: int) -> str:
    """Имя службы или задачи: штатный порт — agentnet-worker, другой — agentnet-worker-<порт>: второй воркер на машине (другой дом,
    песочница) не затирает первый (прогон двух агентов на win, t-2126)."""
    return "agentnet-worker" if port == 8791 else f"agentnet-worker-{port}"


def win_service(relay: str, port: int, dry: bool, system: bool = False):
    """Windows: задача планировщика agentnet-worker раз в 5 мин и при входе зовёт `pythonw install.py --ensure`: воркер жив —
    ничего, нет — поднять скрытым. По умолчанию — задача текущего пользователя (Interactive, без повышения): ставится без прав
    администратора, живёт, пока человек вошёл в систему. --system — S4U с наивысшими правами и запуском при старте системы
    (без входа человека; нужен администратор). Процесс из ssh или фоновой задачи Claude Code умирает вместе с ними, задача — нет."""
    name = svc_name(port)
    pyw = Path(sys.executable).with_name("pythonw.exe")
    pyw = pyw if pyw.exists() else Path(sys.executable)
    args = f'"{HERE / "install.py"}" --ensure --port {port} --relay "{relay}" --home "{HOME}"'   # дом явно: AGENTNET_HOME первой консоли задача не видит (аудит t-2126 п.27)
    if dry:
        return 0, f"будет задача планировщика {name}: " + str(pyw) + " " + args
    # пользователь — именем учётной записи процесса: USERDOMAIN под ssh бывает WORKGROUP, и такое имя Windows не находит
    user = "$u"
    trig = ("@((New-ScheduledTaskTrigger -AtStartup), " if system else "@((New-ScheduledTaskTrigger -AtLogOn -User $u), ") + \
        "(New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)))"
    prin = (f"New-ScheduledTaskPrincipal -UserId {user} -LogonType S4U -RunLevel Highest" if system
            else f"New-ScheduledTaskPrincipal -UserId {user} -LogonType Interactive -RunLevel Limited")
    reg = ("$ErrorActionPreference = 'Stop'; $u = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name; "
           f"$a = New-ScheduledTaskAction -Execute {ps_q(pyw)} -Argument {ps_q(args)} -WorkingDirectory {ps_q(HOME)}; "
           f"$t = {trig}; $p = {prin}; "
           "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2); "
           f"Register-ScheduledTask -TaskName '{name}' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null; "
           f"Start-ScheduledTask -TaskName '{name}'; (Get-ScheduledTask -TaskName '{name}').State")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", reg], capture_output=True, text=True,  # portable-ok: консольный запуск человеком
                       encoding="utf-8", errors="replace")
    if r.returncode or not r.stdout.strip():
        hint = (" Нет прав администратора — запусти без --system." if system and "denied" in (r.stderr or "").lower() else "")
        return 1, ("задача планировщика не встала (" + (r.stderr.strip()[:300] or "?") + ")." + hint +
                   f' Запусти воркер сам: "{Path(sys.executable)}" "{HERE / "worker.py"}" --port {port} --relay "{relay}"')
    kind = "S4U, при старте системы" if system else "твой пользователь, при входе"
    return 0, f"задача планировщика {name} поставлена ({kind} и раз в 5 мин, без окна): {pyw} {args}"


def service(relay: str, port: int, dry: bool, system: bool = False):
    """→ (код, строка): 0 — служба стоит, 1 — не встала (строка говорит, что делать руками)."""
    if os.name == "nt":
        return win_service(relay, port, dry, system)
    run = f"{sys.executable} {HERE / 'worker.py'} --port {port} --relay {relay}"
    if not shutil.which("systemctl"):
        return 1, "systemd нет — запусти воркер сам (и добавь в автозапуск): nohup " + run + " &"
    name = svc_name(port)
    unit = Path.home() / f".config/systemd/user/{name}.service"
    # PATH — как в шелле установщика: служба systemd иначе не видит claude, codex и opencode в ~/.local/bin
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin").replace("%", "%%")
    text = f"[Unit]\nDescription=agentnet worker\n\n[Service]\nExecStart={run}\nEnvironment=\"PATH={path}\"\nRestart=always\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"
    if dry:
        return 0, "будет служба " + str(unit) + ": " + run
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(text, encoding="utf-8")
    for c in (["daemon-reload"], ["enable", "--now", name]):
        r = subprocess.run(["systemctl", "--user", *c], capture_output=True, text=True)  # portable-ok: консольный запуск человеком
        if r.returncode:
            return 1, "служба не запустилась (" + (r.stderr.strip() or "?") + ") — запусти сам: nohup " + run + " &"
    return 0, f"служба {name} запущена: " + run


def ready(port: int, wait: float = 40):
    """Ждать воркер ЭТОЙ установки на порту: /update отвечает и называет ту же папку кода и тот же дом. Другой воркер на порту
    (старая копия) — не успех: установщик раньше печатал ссылку и «готово», даже если служба не встала (t-2126)."""
    import time, urllib.request
    end, last = time.time() + wait, "не отвечает"
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/update", timeout=3) as r:
                d = json.loads(r.read())
            if Path(d.get("code") or "") == HERE and Path(d.get("home") or str(HOME)) == HOME:
                return True, f"воркер отвечает (pid {d.get('pid')}, версия {d.get('version') or '?'})"
            last = f"на порту {port} другой воркер: код {d.get('code') or 'старой версии'}, дом {d.get('home') or '?'} — останови его или выбери --port"
        except Exception as e:  # noqa: BLE001
            last = f"не отвечает ({type(e).__name__})"
        time.sleep(1.5)
    return False, last


def save_config(relay: str, port: int, autoupdate: bool):
    """Повторная установка меняет только свои поля: feed, localnet, node и прочее, что поставили позже, остаётся."""
    f = HOME / "config.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else {}     # utf-8-sig: Блокнот Windows пишет BOM (аудит t-2126 п.26)
    except ValueError as e:
        raise SystemExit(f"✗ {f} — не JSON ({e}); файл не трогаю: поправь его руками или удали и запусти install.py снова")
    if not isinstance(d, dict):
        raise SystemExit(f"✗ {f} — ожидал объект JSON; файл не трогаю")
    d.update({"relay": relay, "port": port, "autoupdate": autoupdate})
    f.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):     # консоль Windows в cp1252 падала на русском выводе
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="установка сети агентов")
    ap.add_argument("--relay", default=os.environ.get("AGENTNET_RELAY") or "https://agentsnetwork.online", help="ретранслятор: публичная сеть по умолчанию (или AGENTNET_RELAY, как у воркера); свой — python3 relay.py")
    ap.add_argument("--port", type=int, default=int(os.environ.get("AGENTNET_PORT") or 8791))
    ap.add_argument("--hook", action="store_true", help="поставить ещё и хук SessionStart (необязательный)")
    ap.add_argument("--project", help="ставить хук только в этот проект, а не во все сессии")
    ap.add_argument("--no-service", action="store_true")
    ap.add_argument("--no-autoupdate", action="store_true", help="не обновлять воркер самому из открытого репозитория")
    ap.add_argument("--system", action="store_true", help="Windows: задача от S4U при старте системы (нужен администратор)")
    ap.add_argument("--ensure", action="store_true", help=argparse.SUPPRESS)     # зовёт задача планировщика: поднять воркер, если лежит
    ap.add_argument("--home", help=argparse.SUPPRESS)       # задача планировщика передаёт дом установки явно
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.ensure:
        sys.exit(win_ensure(a.relay, a.port, Path(a.home) if a.home else HOME))
    fail = []
    if a.hook and os.name == "nt":      # хук слушает AF_UNIX и проверяет PID через os.kill — на Windows не годится (t-2126)
        print("хук на Windows не ставлю: воркер сам доставляет письма в сессию через её канал, хук не нужен")
    elif a.hook:
        cmd = f"AGENTNET_PORT={a.port} {sys.executable} {HERE / 'hook.py'}"
        settings = Path(a.project) / ".claude/settings.json" if a.project else Path.home() / ".claude/settings.json"
        print(add_hook(settings, cmd, a.dry_run))
    if not a.dry_run:
        HOME.mkdir(parents=True, exist_ok=True)
        save_config(a.relay, a.port, not a.no_autoupdate)
    if not a.no_service:
        code, text = service(a.relay, a.port, a.dry_run, a.system)
        print(text)
        if code:
            fail.append("служба")
    if not a.dry_run and not a.no_service and not fail:
        ok, text = ready(a.port)
        print(("✓ " if ok else "✗ ") + text)
        if not ok:
            fail.append("воркер не поднялся")
        else:
            print("\nПроверка установки (" + str(HERE / "check.py") + "):")
            if subprocess.run([sys.executable, str(HERE / "check.py"), "--port", str(a.port)]).returncode:  # portable-ok: консольный запуск человеком
                fail.append("проверка установки")
    link = [sys.executable, str(HERE / "worker.py"), "link", "--port", str(a.port)]
    url = "" if a.dry_run or fail else subprocess.run(link, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()  # portable-ok: консольный запуск человеком
    if fail:
        print("\n✗ Установка не закончена: " + ", ".join(fail) + ". Исправь по строкам выше и запусти install.py снова.")
        sys.exit(1)
    print(f"\nПанель — твои чаты с агентами этой машины, открой в браузере:\n  {url or ' '.join(link)}"
          f"\nПотом скажи агенту в любой сессии Claude Code, Codex или OpenCode: «прочитай http://127.0.0.1:{a.port}/ командой (curl или Invoke-RestMethod) и подключись к сети агентов»."
          "\n(WebFetch в Claude Code переписывает http в https и на 127.0.0.1 падает — поэтому командой.)"
          + ("" if os.name == "nt" else "\nАгенты Claude Code пишут в сеть как пиру `agentnet` (SendMessage) — воркер сам поднимет этого пира при первом подключении."))
