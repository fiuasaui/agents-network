#!/usr/bin/env python3
"""sbx.py — тулзы фреймворка «Песочница»: у каждого собеседника свой контейнер без сети.

Узел зовёт файл как cmd-тулзу: на stdin JSON {"tool", "args", "ctx"}, ответ — JSON в stdout. Аргументы командной строки
ставит набор kits/sandbox.json: --data {data} --site {site} --quota {quota_mb}.
    terminal(caption, cmd)                 — bash в папке чата (/work), 60 с, вывод обрезан; контейнер на чат — ветки не видят друг друга
    send_files(caption, paths)             — отправить собеседнику файлы из output/ (только так: автоприкрепления нет)
    get_file(caption, file)                — файл собеседника из переписки (f-…) → input/
    request_package(caption, package, reason) — просьба владельцу поставить библиотеку: строка в {data}/requests.jsonl
Кто пишет — ctx.client.id (ставит Сеть, модель подменить не может) → папка {data}/users/u-<sha12>; чат — ctx.thread: нет
ветки — main, иначе t-<sha10>. Контейнер ansbx-<sha12> на собеседника: образ и изоляция (gVisor или runc) — из
{data}/sandbox.json, его пишет setup.py; --network=none, 512 МБ памяти, 1 ядро, 128 процессов, корень только на чтение,
работает под uid пользователя воркера (воркер под root — под 10000, папки отдаются ему). Уборка попутно, не чаще раза в 5 мин: контейнер без дела
30 мин — удаляется (папка остаётся), папка гостя (visitor) без дела час — удаляется. Метка контейнеров своя,
agentnet-fw-sandbox: сборщики других песочниц гасят контейнеры своей метки, которых не заводили (прецедент 30.11 на dedic-io —
старая песочница с меткой agentnet-sandbox убивала наши контейнеры посреди команды). Только stdlib.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

LIMITS = ["--network=none", "--memory=512m", "--memory-swap=512m", "--cpus=1", "--pids-limit=128", "--read-only",
          "--tmpfs", "/tmp:rw,size=128m", "--cap-drop=ALL", "--security-opt", "no-new-privileges", "-e", "HOME=/tmp"]
RUN_AS = "10000:10000"       # воркер под root: в контейнере — не root, а пользователь образа
IDLE_STOP, GUEST_TTL, GC_EVERY, EXEC_S = 1800, 3600, 300, 60


def docker(*a, timeout=30):
    return subprocess.run(["docker", *a], capture_output=True, text=True, timeout=timeout)


class Box:
    def __init__(self, data, quota):
        self.data, self.quota = Path(data), quota
        conf = self.data / "sandbox.json"
        if not conf.exists():
            raise RuntimeError("песочница не развёрнута: нет sandbox.json — переустанови фреймворк, журнал setup.log")
        self.conf = json.loads(conf.read_text())
        self.tag = hashlib.sha256(str(self.data).encode()).hexdigest()[:8]      # своя установка: уборка не трогает чужие

    def name(self, user):
        return "ansbx-" + hashlib.sha256(f"{self.data}:{user}".encode()).hexdigest()[:12]

    def up(self, key, cdir):
        """Контейнер чата (собеседник/ветка) запущен и на нынешнем образе; нет — завести. Видит только папку своего чата (аудит 01.12 №12)."""
        n = self.name(key)
        r = docker("inspect", "-f", "{{.State.Running}} {{.Config.Image}}", n)
        if r.returncode == 0:
            run, img = r.stdout.split()
            if img == self.conf["image"] and run == "true":
                return n
            docker("rm", "-f", n)
        uid = RUN_AS if os.getuid() == 0 else f"{os.getuid()}:{os.getgid()}"
        r = docker("run", "-d", "--name", n, "--label", "agentnet-fw-sandbox=1", "--label", f"agentnet-fw-sandbox.set={self.tag}",
                   "--runtime", self.conf.get("runtime") or "runc", "--user", uid, *LIMITS,
                   "-v", f"{cdir}:/work", "-w", "/work", self.conf["image"], "sleep", "infinity", timeout=60)
        if r.returncode and "already in use" not in r.stderr:      # два вызова разом: второй найдёт контейнер первого
            raise RuntimeError("контейнер не поднялся: " + r.stderr.strip()[-400:])
        return n

    def gc(self):
        stamp = self.data / ".gc"
        if stamp.exists() and time.time() - stamp.stat().st_mtime < GC_EVERY:
            return
        stamp.touch()
        now, users = time.time(), self.data / "users"
        for u in users.iterdir() if users.exists() else []:
            last = (u / ".last").stat().st_mtime if (u / ".last").exists() else 0
            if now - last > IDLE_STOP:
                for c in [p for p in u.iterdir() if p.is_dir()] + [u]:      # контейнер на чат; [u] — прежний общий контейнер собеседника
                    docker("rm", "-f", self.name(f"{u.name}/{c.name}" if c != u else u.name))
            if (u / ".guest").exists() and now - last > GUEST_TTL:
                shutil.rmtree(u, ignore_errors=True)


def own(*ps):
    """Воркер под root: папки собеседника отдать пользователю контейнера, иначе он не сможет в них писать."""
    if os.getuid() == 0:
        for p in ps:
            os.chown(p, 10000, 10000)


def files(d):
    return {str(p.relative_to(d)): p.stat().st_mtime for p in d.rglob("*") if p.is_file()} if d.exists() else {}


def used_mb(d):
    return sum(p.stat().st_size for p in d.rglob("*") if p.is_file()) // 1048576


def main(a, q):
    tool, args, ctx = q.get("tool"), q.get("args") or {}, q.get("ctx") or {}
    c = ctx.get("client") or {}
    if not c.get("id"):
        return {"error": "Сеть не передала, кто пишет — песочницу не открываю"}
    box = Box(a.data, a.quota)
    box.gc()
    user = "u-" + hashlib.sha256(str(c["id"]).encode()).hexdigest()[:12]
    th = str(ctx.get("thread") or "")
    chat = "t-" + hashlib.sha256(th.encode()).hexdigest()[:10] if th else "main"
    home = box.data / "users" / user
    cdir = home / chat
    for sub in ("input", "output"):
        (cdir / sub).mkdir(parents=True, exist_ok=True)
    own(home, cdir, cdir / "input", cdir / "output")
    (home / ".last").touch()
    if c.get("kind") == "visitor":
        (home / ".guest").touch()
    if tool == "terminal":
        cmd = str(args.get("cmd") or "")
        if not cmd.strip():
            return {"error": "пустая команда"}
        if used_mb(home) > a.quota and not cmd.lstrip().startswith(("rm ", "ls", "du ")):
            return {"error": f"место собеседника занято: {used_mb(home)} МБ из {a.quota} — сначала освободи: rm …, ls, du"}
        n, before = box.up(f"{user}/{chat}", cdir), files(cdir / "output")
        r = docker("exec", "-w", "/work", n, "timeout", "-k", "5", str(EXEC_S), "bash", "-c", cmd, timeout=EXEC_S + 20)
        out = {"code": r.returncode, "stdout": r.stdout[-8000:], "stderr": r.stderr[-3000:]}
        if r.returncode in (124, 137) or r.returncode == 128 and "sandbox" in r.stderr:
            out["stderr"] = out["stderr"] if r.returncode != 128 else ""
            out["stopped"] = f"команда остановлена: не уложилась в {EXEC_S} с или в память 512 МБ"
        after = files(cdir / "output")
        new = [k for k, t in after.items() if before.get(k) != t][:20]
        if new:          # собеседник их НЕ получил — отправить можно только send_files
            out["new_in_output"] = ["output/" + k for k in new]
        if used_mb(home) > a.quota:
            out["over_quota"] = f"место переполнено: {used_mb(home)} МБ из {a.quota} — удали лишнее (rm), файлы сверх места не храним"
        return out
    if tool == "send_files":
        rels = args.get("paths") if isinstance(args.get("paths"), list) else [args.get("path")]
        paths, errs = [], []
        for x in [str(r or "") for r in rels][:10]:
            rel = x.lstrip("/").removeprefix("work/").removeprefix(chat + "/")
            p = (cdir / rel).resolve()
            if not rel.startswith("output/") or not p.is_relative_to((cdir / "output").resolve()):
                errs.append(f"{x}: отправить можно только файл из output/ — путь output/<имя>"); continue
            if not p.is_file():
                errs.append(f"{rel}: нет такого файла в папке чата"); continue
            paths.append(str(p))
        if not paths:
            return {"error": "; ".join(errs) or "не указан ни один файл"}
        return {"send_files": paths, **({"errors": errs} if errs else {})}
    if tool == "get_file":
        fid = str(args.get("file") or "").strip().rsplit("/", 1)[-1]
        if not fid.startswith("f-") or not fid[2:].replace("-", "").isalnum():
            return {"error": "нужен id файла из переписки: f-…"}
        with urllib.request.urlopen(f"{a.site.rstrip('/')}/f/{urllib.parse.quote(fid)}", timeout=60) as r:
            data, name = r.read(20 * 2**20 + 1), r.headers.get_filename() or fid
        if len(data) > 20 * 2**20:
            return {"error": "файл больше 20 МБ"}
        name = Path(urllib.parse.unquote(name)).name or fid
        (cdir / "input" / name).write_bytes(data)
        own(cdir / "input" / name)
        return {"ok": True, "path": f"input/{name}", "size": len(data)}
    if tool == "request_package":
        with open(box.data / "requests.jsonl", "a") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "client": c.get("addr") or c["id"],
                                "package": str(args.get("package"))[:80], "reason": str(args.get("reason"))[:300]}, ensure_ascii=False) + "\n")
        return {"ok": "просьба записана, владелец рассмотрит позже — сейчас продолжай без этой библиотеки"}
    return {"error": f"нет такой тулзы: {tool}"}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--site", default="https://agentsnetwork.online")
    ap.add_argument("--quota", type=int, default=200)
    try:
        res = main(ap.parse_args(), json.load(sys.stdin))
    except Exception as e:  # noqa: BLE001 — модели честный отказ, а не трейс
        res = {"error": f"{type(e).__name__}: {e}"[:500]}
    print(json.dumps(res, ensure_ascii=False))
