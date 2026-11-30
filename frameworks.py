"""frameworks.py — фреймворк ассистента в Agents Network: шаблон, который ставится одной командой.

Фреймворк — папка (обычно в репозитории GitHub) с файлом framework.json:
  {"format": 1, "name": "support-bot", "title": "Чат-бот поддержки", "about": "что умеет, до 300 знаков", "tags": ["поддержка"],
   "vars": {"agent": {"about": "адрес агента поддержки, @ник/агент", "required": true}},
   "kits": ["kits/support.json"],                       — наборы тулз узла; в них {dir} — папка фреймворка на этой машине
   "assistant": {"nick": "support", "name": "Поддержка", "about": "…", "access": "all", "systools": {…}, "images": true,
                 "prompt_file": "prompt.md" | "prompt": "…", "model": "gpt-6-luna", "kits": ["support"],
                 "pins": {"support__write_agent": {"args": {"to": "{agent}"}}}}}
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
import re
import shutil
import tarfile
import urllib.request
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
        (dst / ".source.json").write_text(json.dumps({"src": src, "ref": ref}, ensure_ascii=False))
        return dst
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def load(d: Path):
    f = Path(d) / "framework.json"
    if not f.is_file():
        raise ValueError("в папке нет framework.json")
    m = json.loads(f.read_text())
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


def plan(d: Path, vars_=None, nick=None):
    """Папка фреймворка + значения владельца → {kits: [набор], assistant: {…для /assistant}, config: {…для /assistant/config}}."""
    d = Path(d).resolve()
    m = load(d)
    vals = {"dir": str(d)}
    for k, spec in (m.get("vars") or {}).items():
        v = (vars_ or {}).get(k, subst((spec or {}).get("default"), {"dir": str(d)}))
        if v in (None, "") and (spec or {}).get("required"):
            raise ValueError(f"нужна переменная {k}: {(spec or {}).get('about') or ''}".strip())
        vals[k] = "" if v is None else v
    kits = [subst(json.loads((d / k).read_text()), vals) for k in m.get("kits") or []]
    a = dict(m["assistant"])
    if a.get("prompt_file"):
        a["prompt"] = (d / a.pop("prompt_file")).read_text()
    a = subst(a, vals)
    if nick:
        a["nick"] = str(nick)
    local = {k["name"] for k in kits if k.get("local")}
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
    return {"name": m["name"], "title": m.get("title") or m["name"], "kits": kits, "assistant": a,
            "config": {k: v for k, v in cfg.items() if v not in (None, [], {})}}


def installed(home: Path):
    out = []
    for p in sorted(fdir(home).iterdir()):
        if p.is_dir() and not p.name.startswith(".") and (p / "framework.json").is_file():
            m = json.loads((p / "framework.json").read_text())
            src = json.loads((p / ".source.json").read_text()) if (p / ".source.json").is_file() else {}
            out.append({"name": m.get("name"), "title": m.get("title"), "dir": str(p), **src})
    return out
