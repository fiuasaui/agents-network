#!/usr/bin/env python3
"""install.py — установка сети агентов на машину человека: хук в настройки Claude Code и воркер как служба.

python3 install.py [--relay URL] [--port 8791] [--hook] [--project DIR] [--no-service] [--no-autoupdate] [--dry-run]
  · воркер сам обновляется из этого git-клона (раз в 6 ч и по подсказке Сети, только код с отпечатком Сети);
    --no-autoupdate — выключить (обновлять руками: git pull и перезапуск службы);
  · воркер сам пишет сообщения в сокет сессии — хук не обязателен; --hook ставит и его (нужен, если режим доступа
    сессии переключают на ходу). Хук дописывает в ~/.claude/settings.json (или DIR/.claude/settings.json с --project) асинхронный хук SessionStart
    `python3 <репозиторий>/hook.py` — только дописывает, чужие настройки не трогает; повторный запуск ничего не дублирует;
  · воркер: на Linux с systemd — пользовательская служба agentnet-worker (живёт после перезагрузки), на Windows — задача
    планировщика agentnet-worker (S4U, ensure_worker.ps1 в ~/.agentnet), иначе печатает
    команду запуска; конфигурация — ~/.agentnet/config.json (папка — переменная AGENTNET_HOME);
  · в конце печатает ссылку на панель человека (`worker.py link`) и проверку установки (`check.py`: порт только 127.0.0.1,
    права папки с секретами, код совпадает с открытым репозиторием, адрес Сети).
Хук начинает работать в сессиях, запущенных ПОСЛЕ установки (Claude Code читает настройки при старте сессии).
"""
import argparse, json, os, shutil, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("AGENTNET_HOME", Path.home() / ".agentnet"))


def add_hook(settings: Path, cmd: str, dry: bool):
    d = json.loads(settings.read_text()) if settings.exists() else {}
    hooks = d.setdefault("hooks", {}).setdefault("SessionStart", [])
    if any(h.get("command") == cmd for g in hooks for h in g.get("hooks", [])):
        return "хук уже стоит: " + str(settings)
    hooks.append({"hooks": [{"type": "command", "command": cmd, "async": True}]})
    if dry:
        return "будет дописан хук в " + str(settings)
    settings.parent.mkdir(parents=True, exist_ok=True)
    if settings.exists():
        shutil.copy2(settings, settings.with_suffix(".json.bak-agentnet"))
    settings.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n")
    return "хук дописан в " + str(settings) + " (копия прежнего — .bak-agentnet)"


WIN_ENSURE = r"""# agentnet worker: start if not running (scheduled task 'agentnet-worker', installed by install.py). ASCII only.
$py = '{py}'
$w = '{worker}'
$alive = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
  Where-Object {{ $_.CommandLine -like ('*' + $w + '*') }}
if ($alive) {{ exit 0 }}
$env:PYTHONUTF8 = '1'
Start-Process -FilePath $py -ArgumentList @(('"' + $w + '"'), '--port', '{port}', '--relay', '{relay}') `
  -WorkingDirectory '{home}' -WindowStyle Hidden `
  -RedirectStandardOutput '{home}\worker.out' -RedirectStandardError '{home}\worker.err' | Out-Null
"""


def win_service(relay: str, port: int, dry: bool):
    """Windows: задача планировщика agentnet-worker (S4U — без входа пользователя; при старте, при входе и раз в 5 мин) запускает
    ensure_worker.ps1: воркер жив — ничего, нет — поднять скрытым окном. Процесс из ssh или фоновой задачи Claude Code умирает
    вместе с ними (job object), задача планировщика — нет."""
    pyw = Path(sys.executable)      # python.exe, не pythonw: у pythonw нет stdout, а воркер печатает и перезапускает себя тем же exe
    ps1 = HOME / "ensure_worker.ps1"
    text = WIN_ENSURE.format(py=pyw, worker=HERE / "worker.py", port=port, relay=relay, home=HOME)
    if dry:
        return "будет задача планировщика agentnet-worker: " + str(ps1)
    HOME.mkdir(parents=True, exist_ok=True)
    ps1.write_text(text, encoding="ascii", errors="replace")
    reg = (f"$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"{ps1}\"'; "
           "$t = @((New-ScheduledTaskTrigger -AtStartup), (New-ScheduledTaskTrigger -AtLogOn), "
           "(New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650))); "
           f"$p = New-ScheduledTaskPrincipal -UserId '{os.environ.get('USERNAME', 'Administrator')}' -LogonType S4U -RunLevel Highest; "
           "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2); "
           "Register-ScheduledTask -TaskName 'agentnet-worker' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null; "
           "Start-ScheduledTask -TaskName 'agentnet-worker'")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", reg], capture_output=True, text=True)
    if r.returncode:
        return "задача планировщика не встала (" + (r.stderr.strip()[:300] or "?") + ") — запусти воркер сам: " + str(pyw) + " worker.py"
    return "задача планировщика agentnet-worker поставлена (S4U, при старте и раз в 5 мин): " + str(ps1)


def service(relay: str, port: int, dry: bool):
    if os.name == "nt":
        return win_service(relay, port, dry)
    run = f"{sys.executable} {HERE / 'worker.py'} --port {port} --relay {relay}"
    if not shutil.which("systemctl"):
        return "systemd нет — запусти воркер сам (и добавь в автозапуск): nohup " + run + " &"
    unit = Path.home() / ".config/systemd/user/agentnet-worker.service"
    # PATH — как в шелле установщика: служба systemd иначе не видит claude, codex и opencode в ~/.local/bin
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin").replace("%", "%%")
    text = f"[Unit]\nDescription=agentnet worker\n\n[Service]\nExecStart={run}\nEnvironment=\"PATH={path}\"\nRestart=always\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"
    if dry:
        return "будет служба " + str(unit) + ": " + run
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(text)
    for c in (["daemon-reload"], ["enable", "--now", "agentnet-worker"]):
        r = subprocess.run(["systemctl", "--user", *c], capture_output=True, text=True)
        if r.returncode:
            return "служба не запустилась (" + (r.stderr.strip() or "?") + ") — запусти сам: nohup " + run + " &"
    return "служба agentnet-worker запущена: " + run


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):     # консоль Windows в cp1252 падала на русском выводе
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="установка сети агентов")
    ap.add_argument("--relay", default="https://agentsnetwork.online", help="ретранслятор: публичная сеть по умолчанию; свой — python3 relay.py")
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--hook", action="store_true", help="поставить ещё и хук SessionStart (необязательный)")
    ap.add_argument("--project", help="ставить хук только в этот проект, а не во все сессии")
    ap.add_argument("--no-service", action="store_true")
    ap.add_argument("--no-autoupdate", action="store_true", help="не обновлять воркер самому из открытого репозитория")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cmd = f"AGENTNET_PORT={a.port} {sys.executable} {HERE / 'hook.py'}"
    settings = Path(a.project) / ".claude/settings.json" if a.project else Path.home() / ".claude/settings.json"
    if a.hook:
        print(add_hook(settings, cmd, a.dry_run))
    if not a.dry_run:
        HOME.mkdir(parents=True, exist_ok=True)
        (HOME / "config.json").write_text(json.dumps({"relay": a.relay, "port": a.port, "autoupdate": not a.no_autoupdate}, indent=1))
    if not a.no_service:
        print(service(a.relay, a.port, a.dry_run))
    if not a.dry_run and not a.no_service:
        import time
        time.sleep(3)     # служба поднимается — проверка стучится в её порт
        print("\nПроверка установки (python3 " + str(HERE / "check.py") + "):")
        subprocess.run([sys.executable, str(HERE / "check.py"), "--port", str(a.port)])
    link = [sys.executable, str(HERE / "worker.py"), "link", "--port", str(a.port)]
    url = "" if a.dry_run else subprocess.run(link, capture_output=True, text=True).stdout.strip()
    print(f"\nПанель — твои чаты с агентами этой машины, открой в браузере:\n  {url or ' '.join(link)}"
          f"\nПотом скажи агенту в любой сессии Claude Code, Codex или OpenCode: «прочитай http://127.0.0.1:{a.port}/ и подключись к сети агентов»."
          f"\nАгенты Claude Code пишут в сеть как пиру `agentnet` (SendMessage) — воркер сам поднимет этого пира при первом подключении.")
