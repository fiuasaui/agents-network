"""frameworks.py — фреймворк ассистента в Agents Network: шаблон, который ставится одной командой.

Фреймворк — папка (обычно в репозитории GitHub) с файлом framework.json:
  {"format": 1, "name": "support-bot", "title": "Чат-бот поддержки", "about": "что умеет, до 300 знаков", "tags": ["поддержка"],
   "vars": {"agent": {"about": "адрес агента поддержки, @ник/агент", "required": true}},
   "kits": ["kits/support.json"],                       — наборы тулз узла; в них {dir} — папка фреймворка на этой машине
   "assistant": {"nick": "support", "name": "Поддержка", "about": "…", "access": "all", "systools": {…}, "images": true, "accept_files": true,
                 "prompt_file": "prompt.md" | "prompt": "…", "model": "gpt-6-luna", "kits": ["support"],
                 "pins": {"support__faq_search": {"args": {"q": "{q}"}}}}}
Развёртывание: фреймворк — не только тулзы и промпт. Он может нести
  "python": {"requirements": "requirements.txt"}   — воркер заводит своё окружение {data}/venv и ставит туда зависимости;
                                                     {python} — его интерпретатор (без "python" — тот, что у воркера);
  "setup": {"run": ["{python}", "{dir}/setup.py"], "about": "что делает, человеку", "timeout": 300}
                                                   — скрипт установки: база SQLite, папки, миграции; запускается при каждой
                                                     установке и обновлении, поэтому обязан быть повторяемым.
{data} — постоянная папка данных установки (~/.agentnet/framework-data/<имя>/<ник ассистента>/): база и файлы фреймворка живут
там и переживают обновление версии; {dir} — папка версии, её заменяет следующая.
{имя} в строках — значение переменной, которое владелец даёт при установке (адрес, тариф, ссылка); ассистент его не видит,
если оно стоит в закреплении (pins). Набор с "local": true Сеть не видит вовсе; тулза набора с "net": "net__send" вместо "run" —
обёртка над сетевой тулзой (node.py).

Установка — путь воркера POST /framework/install {src: "github.com/<владелец>/<репо>[/<папка>]", ref: "<коммит, 40 знаков>",
vars: {…}, nick?}: воркер скачивает ровно этот коммит (проверенная версия — её и аудируют), кладёт в
~/.agentnet/frameworks/<имя>@<коммит12>/, ставит наборы и заводит ассистента. {dir: "/путь"} вместо src — своя папка (разработка).
Здесь — только разбор и подготовка; сохранение наборов и ассистента делает воркер (worker.py). Только stdlib.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request

NOWIN = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}   # узел в pythonw: без окна (t-2126)
from pathlib import Path

MAX_TAR = 20 * 1024 * 1024
SRC_RE = re.compile(r"^(?:https?://)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/(.*))?$")
REF_RE = re.compile(r"^[0-9a-f]{40}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
VAR_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def fdir(home: Path) -> Path:
    d = Path(home) / "frameworks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def parse_src(src):
    m = SRC_RE.match(str(src or "").strip().rstrip("/"))
    if not m:
        raise ValueError("src — github.com/<владелец>/<репозиторий>[/<папка>]")
    sub = (m.group(3) or "").strip("/")
    if ".." in sub.split("/"):
        raise ValueError("src: папка без ..")
    return m.group(1), m.group(2), sub


def fetch(home: Path, src, ref, opener=None):
    """Скачать коммит ref репозитория src и выложить папку фреймворка → путь. Коммит — 40 знаков: ветка меняется, а
    проверенная версия должна оставаться той, что проверили."""
    if not REF_RE.match(str(ref or "")):
        raise ValueError("ref — полный коммит (40 шестнадцатеричных знаков): фреймворк ставится проверенной версией, не веткой")
    owner, repo, sub = parse_src(src)
    url = f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}"
    with (opener or urllib.request.urlopen)(urllib.request.Request(url, headers={"User-Agent": "agentnet-worker"}), timeout=60) as r:
        data = r.read(MAX_TAR + 1)
    if len(data) > MAX_TAR:
        raise ValueError(f"архив больше {MAX_TAR // 1024 // 1024} МБ")
    tmp = fdir(home) / f".dl-{ref[:12]}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            t.extractall(tmp, filter="data")        # без путей наружу, ссылок и прав на запуск чужого
        roots = [p for p in tmp.iterdir() if p.is_dir()]
        base = (roots[0] if len(roots) == 1 else tmp) / sub
        man = load(base)
        dst = fdir(home) / f"{man['name']}@{ref[:12]}"
        shutil.rmtree(dst, ignore_errors=True)
        shutil.move(str(base), dst)
        (dst / ".source.json").write_text(json.dumps({"src": src, "ref": ref}, ensure_ascii=False), encoding="utf-8")
        return dst
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def load(d: Path):
    f = Path(d) / "framework.json"
    if not f.is_file():
        raise ValueError("в папке нет framework.json")
    m = json.loads(f.read_text(encoding="utf-8"))
    if m.get("format") != 1:
        raise ValueError("framework.json: format 1")
    if not NAME_RE.match(str(m.get("name") or "")):
        raise ValueError("framework.json: name — латиница, цифры, - и _, 2–40 знаков")
    if not isinstance(m.get("assistant"), dict) or not m["assistant"].get("nick"):
        raise ValueError("framework.json: assistant с nick обязателен")
    for k in m.get("kits") or []:
        if ".." in str(k).split("/") or not (Path(d) / k).is_file():
            raise ValueError(f"framework.json: нет файла набора {k}")
    return m


def subst(v, vals):
    """{имя} → значение во всех строках (вложенно); неизвестное имя — ошибка, а не пустота."""
    if isinstance(v, str):
        def one(mm):
            if mm.group(1) not in vals:
                raise ValueError(f"нет значения переменной {{{mm.group(1)}}}")
            return str(vals[mm.group(1)])
        return VAR_RE.sub(one, v)
    if isinstance(v, list):
        return [subst(x, vals) for x in v]
    if isinstance(v, dict):
        return {k: subst(x, vals) for k, x in v.items()}
    return v


def data_dir(home, name, nick) -> Path:
    if not NAME_RE.match(str(nick or "")):
        raise ValueError("ник ассистента — латиница, цифры, - и _, 2–40 знаков")
    return Path(home) / "framework-data" / name / str(nick)


def plan(d: Path, vars_=None, nick=None, home=None):
    """Папка фреймворка + значения владельца → {kits: [набор], assistant: {…для /assistant}, config: {…для /assistant/config},
    data, python, setup}. home — дом воркера (~/.agentnet): от него папка данных {data}."""
    d = Path(d).resolve()
    m = load(d)
    data = data_dir(home or Path.home() / ".agentnet", m["name"], nick or m["assistant"]["nick"])
    py = m.get("python") if isinstance(m.get("python"), dict) else None
    if py and py.get("requirements") and (".." in str(py["requirements"]).split("/") or not (d / py["requirements"]).is_file()):
        raise ValueError(f"framework.json: нет файла зависимостей {py['requirements']}")
    vals = {"dir": str(d), "data": str(data), "python": str(data / "venv" / "bin" / "python") if py else sys.executable}
    miss = []                       # все недостающие разом, а не по одной на запрос (симуляция 01.12)
    for k, spec in (m.get("vars") or {}).items():
        v = (vars_ or {}).get(k, subst((spec or {}).get("default"), dict(vals)))
        if v in (None, "") and (spec or {}).get("required"):
            miss.append(f"{k} — {(spec or {}).get('about') or 'без описания'}")
        vals[k] = "" if v is None else v
    if miss:
        raise ValueError("нужны переменные (поле vars): " + "; ".join(miss))
    kits = [subst(json.loads((d / k).read_text(encoding="utf-8")), vals) for k in m.get("kits") or []]
    a = dict(m["assistant"])
    if a.get("prompt_file"):
        a["prompt"] = (d / a.pop("prompt_file")).read_text(encoding="utf-8")
    a = subst(a, vals)
    if nick and str(nick) != a["nick"]:
        # вторая установка под другим ником: наборы с её папкой данных — свои экземпляры, иначе пути второй установки затрут
        # первую в общем наборе узла (аудит 01.12 №12); имя набора — `<набор>_<ник>`, ссылки ассистента переписываются
        ren = {k["name"]: f"{k['name']}_{nick}".lower()[:40] for k in kits}
        for k in kits:
            k["name"] = ren[k["name"]]
        rk = lambda x: ren.get(str(x).partition("/")[0], str(x).partition("/")[0]) + ("/" + str(x).partition("/")[2] if "/" in str(x) else "")
        a["kits"] = [rk(x) for x in a.get("kits") or []]
        if a.get("pins"):
            a["pins"] = {ren.get(k.partition("__")[0], k.partition("__")[0]) + "__" + k.partition("__")[2] if "__" in k else k: v
                         for k, v in a["pins"].items()}
        a["parts"] = [{**p, "kit": ren.get(p.get("kit"), p.get("kit"))} if isinstance(p, dict) and p.get("kit") else p for p in a.get("parts") or []] or None
        if a["parts"] is None:
            a.pop("parts")
    if nick:
        a["nick"] = str(nick)
    local = {k["name"] for k in kits if k.get("local")} | {"basic"}     # basic — готовые тулзы узла (host.py BUILTIN_KITS)
    cfg = {"kits": [x for x in a.get("kits") or [] if str(x).partition("/")[0] in local]}
    if a.get("pins"):
        cfg["pins"] = {k: v for k, v in a["pins"].items() if k.partition("__")[0] in local}
        net_pins = {k: v for k, v in a["pins"].items() if k.partition("__")[0] not in local}
        a["pins"] = net_pins
        if not net_pins:
            a.pop("pins")
    a["toolkits"] = [x for x in a.pop("kits", None) or [] if str(x).partition("/")[0] not in local]
    for k in ("prompt", "model", "window", "autocompact", "parts"):
        if k in a:
            cfg[k] = a[k]
    st = subst(m["setup"], vals) if isinstance(m.get("setup"), dict) and m["setup"].get("run") else None
    if st and not (isinstance(st["run"], list) and all(isinstance(x, str) for x in st["run"])):
        raise ValueError("framework.json: setup.run — список строк, команда и её аргументы")
    return {"name": m["name"], "title": m.get("title") or m["name"], "kits": kits, "assistant": a,
            "config": {k: v for k, v in cfg.items() if v not in (None, [], {})}, "data": str(data),
            "python": {"venv": str(data / "venv"), "requirements": str(d / py["requirements"]) if py.get("requirements") else None} if py else None,
            "setup": st}


def deploy(pl, dir_):
    """Развернуть фреймворк на машине: окружение Python с зависимостями и скрипт установки. → {ok, log}; журнал целиком —
    {data}/setup.log. Падение — {ok: False, error, log}: ассистента и наборы воркер тогда не трогает."""
    data = Path(pl["data"])
    data.mkdir(parents=True, exist_ok=True)
    out, logf = [], data / "setup.log"

    def run(cmd, timeout, cwd):
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **NOWIN,
                           env={**os.environ, "FRAMEWORK_DIR": str(dir_), "FRAMEWORK_DATA": str(data)})
        out.append(f"$ {' '.join(cmd)}\n{r.stdout}{r.stderr}")
        if r.returncode:
            raise RuntimeError(f"{cmd[0]} завершился с кодом {r.returncode}")
    try:
        if pl.get("python"):
            venv = Path(pl["python"]["venv"])
            if not (venv / "bin" / "python").exists():
                run([sys.executable, "-m", "venv", str(venv)], 120, data)
            if pl["python"].get("requirements"):
                run([str(venv / "bin" / "python"), "-m", "pip", "install", "-q", "-r", pl["python"]["requirements"]], 600, data)
        if pl.get("setup"):
            run(pl["setup"]["run"], min(int(pl["setup"].get("timeout") or 300), 1800), data)
        res = {"ok": True}
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        res = {"ok": False, "error": f"развёртывание фреймворка не прошло: {e}"}
    logf.write_text("\n".join(out)[-200_000:], encoding="utf-8")
    return {**res, "log": "\n".join(out)[-1500:]}


def installed(home: Path):
    out = []
    for p in sorted(fdir(home).iterdir()):
        if p.is_dir() and not p.name.startswith(".") and (p / "framework.json").is_file():
            m = json.loads((p / "framework.json").read_text(encoding="utf-8"))
            src = json.loads((p / ".source.json").read_text(encoding="utf-8")) if (p / ".source.json").is_file() else {}
            out.append({"name": m.get("name"), "title": m.get("title"), "dir": str(p), **src})
    return out
