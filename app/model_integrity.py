# -*- coding: utf-8 -*-
"""模型目录哈希清单校验（通用逻辑，不绑定某个具体模型）。

按 sha256 清单逐文件核对大小与哈希；``app/main.py --verify-model`` 与需要
自检模型资产的适配器都可按需调用这里，避免校验逻辑散落多份。
"""

import hashlib
import json
from pathlib import Path


def verify_directory(model_dir, manifest_path):
    """按哈希清单校验 ``model_dir``，返回 ``(ok, problems)``，不抛异常。

    清单格式：``{"files": {相对路径: {"size": int, "sha256": hex}}}``。
    目录中清单外/缺失/大小或 SHA-256 不一致/符号链接文件都会记入 problems。
    """
    model_dir = Path(model_dir)
    manifest_path = Path(manifest_path)
    if not manifest_path.is_file():
        return False, ["缺少模型哈希清单：%s" % manifest_path]
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected = data["files"]
    except (OSError, KeyError, ValueError, TypeError) as exc:
        return False, ["模型哈希清单无法读取：%s" % exc]
    if not isinstance(expected, dict):
        return False, ["模型哈希清单无法读取：files 必须是对象。"]

    problems = []
    actual = {}
    try:
        for path in sorted(model_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.is_symlink():
                problems.append("模型目录里有符号链接：%s"
                                % path.relative_to(model_dir).as_posix())
                continue
            actual[path.relative_to(model_dir).as_posix()] = path
    except OSError as exc:
        return False, ["读取模型目录失败：%s" % exc]

    for relative in sorted(set(expected) | set(actual)):
        item = expected.get(relative)
        path = actual.get(relative)
        if not isinstance(item, dict):
            problems.append("清单里没有这个文件：%s" % relative)
            continue
        if path is None:
            problems.append("缺少文件：%s" % relative)
            continue
        try:
            size = path.stat().st_size
            if size != item.get("size"):
                problems.append("大小不一致：%s" % relative)
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != item.get("sha256"):
                problems.append("SHA-256 不一致：%s" % relative)
        except OSError as exc:
            problems.append("读取失败：%s（%s）" % (relative, exc))
    return not problems, problems
