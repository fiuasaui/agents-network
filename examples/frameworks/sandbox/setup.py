#!/usr/bin/env python3
"""setup.py — развёртывание фреймворка «Песочница» на узле.

Воркер зовёт его при каждой установке и обновлении (окружение FRAMEWORK_DIR, FRAMEWORK_DATA). Что делает:
  1. проверяет, что docker есть и доступен пользователю воркера;
  2. собирает образ image/Dockerfile под тегом agentnet-sandbox:<отпечаток Dockerfile> — если такого ещё нет;
  3. выбирает изоляцию: gVisor (runsc), если он есть у docker, иначе обычный runc — с предупреждением в журнале;
  4. пишет {data}/sandbox.json — образ и изоляция для sbx.py; заводит {data}/users.
Повторяемо: тот же Dockerfile — сборки нет. Свой Dockerfile (библиотека для своих клиентов) — новый тег, новая сборка;
контейнеры собеседников на старом образе sbx.py пересоздаёт сам. Только stdlib.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(os.environ.get("FRAMEWORK_DIR") or Path(__file__).resolve().parent)
DATA = Path(os.environ.get("FRAMEWORK_DATA") or ".")


def sh(*cmd, timeout=60):
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)


def main():
    try:
        v = sh("docker", "version", "--format", "{{.Server.Version}}")
    except FileNotFoundError:
        sys.exit("docker не найден: песочнице нужен Docker на этой машине (https://docs.docker.com/engine/install/)")
    if v.returncode:
        sys.exit("docker есть, но сервер недоступен этому пользователю: " + (v.stderr.strip()[-300:] or "?")
                 + "\nдобавь пользователя воркера в группу docker или запусти docker")
    df = (HERE / "image" / "Dockerfile").read_bytes()
    tag = "agentnet-sandbox:" + hashlib.sha256(df).hexdigest()[:12]
    if sh("docker", "image", "inspect", tag).returncode:
        print(f"собираю образ {tag} (первый раз — несколько минут)", flush=True)
        b = subprocess.run(["docker", "build", "-q", "-t", tag, str(HERE / "image")], capture_output=True, text=True, timeout=1500)
        if b.returncode:
            sys.exit("сборка образа упала:\n" + (b.stdout + b.stderr)[-3000:])
    else:
        print(f"образ {tag} уже есть")
    rts = sh("docker", "info", "--format", "{{json .Runtimes}}").stdout
    runtime = "runsc" if '"runsc"' in rts else "runc"
    if runtime == "runc":
        print("⚠ gVisor (runsc) у docker не найден — песочница работает на обычной изоляции контейнера (runc). Для чужих "
              "собеседников лучше поставить gVisor: https://gvisor.dev/docs/user_guide/install/ и переустановить фреймворк")
    (DATA / "users").mkdir(parents=True, exist_ok=True)
    conf = {"image": tag, "runtime": runtime, "docker": v.stdout.strip()}
    tmp = DATA / "sandbox.json.tmp"
    tmp.write_text(json.dumps(conf, ensure_ascii=False, indent=1))
    os.replace(tmp, DATA / "sandbox.json")
    print(f"песочница готова: образ {tag} · изоляция {runtime} · docker {conf['docker']} · папки собеседников {DATA / 'users'}")


if __name__ == "__main__":
    main()
