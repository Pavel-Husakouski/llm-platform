#!/usr/bin/env python3
"""Пересчитывает аннотацию checksum/config в deploy/edge/nginx.yaml по содержимому nginx.conf.

nginx.conf смонтирован в под edge как subPath: ConfigMap-изменение в живой под не проецируется,
а nginx конфиг сам не перечитывает. Чтобы Argo CD перекатил под при правке конфига, в pod-template
Deployment лежит аннотация checksum/config (хэш nginx.conf). Этот скрипт держит её актуальной.

Порядок: правишь deploy/edge/nginx.yaml -> make edge-config -> commit+push. Argo CD увидит
изменившуюся аннотацию, создаст новый ReplicaSet и перезапустит под (strategy Recreate).

Требуется PyYAML (python3 -c 'import yaml'). Хэш считается от строки, которую PyYAML достаёт из
data.nginx.conf — ровно то, что kubelet кладёт в под.
"""

import hashlib
import re
import sys

import yaml

PATH = "deploy/edge/nginx.yaml"


def main() -> int:
    with open(PATH, encoding="utf-8") as f:
        text = f.read()

    conf = None
    for doc in yaml.safe_load_all(text):
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            conf = doc["data"]["nginx.conf"]
            break
    if conf is None:
        print("не найден ConfigMap с data.nginx.conf", file=sys.stderr)
        return 1

    digest = hashlib.sha256(conf.encode("utf-8")).hexdigest()

    new_text, count = re.subn(
        r"(?m)^(\s*checksum/config:)[^\n]*$",
        lambda m: f"{m.group(1)} {digest}",
        text,
    )
    if count == 0:
        print("не найдена аннотация checksum/config в pod-template", file=sys.stderr)
        return 1
    if new_text == text:
        print(f"checksum/config уже актуален: {digest}")
        return 0

    with open(PATH, "w", encoding="utf-8") as f:
        f.write(new_text)
    print(f"checksum/config обновлён: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
