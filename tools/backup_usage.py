"""离线备份插件配置、白名单和 SQLite 数据。始终写入新目录，不改原文件。"""
from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

PLUGIN = "astrbot_plugin_ai_usage"


def backup(data: Path, destination: Path):
    config = data / "config" / f"{PLUGIN}_config.json"
    private = data / "plugin_data" / PLUGIN
    database = private / "usage.db"
    files = [config]
    whitelist = private / "work_whitelist.json"
    if whitelist.is_file():
        files.append(whitelist)

    contents = [(file.relative_to(data), file.read_bytes()) for file in files]
    for _, content in contents:
        json.loads(content.decode("utf-8-sig"))
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, content in contents:
        target = destination / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(0o600)
    if database.is_file():
        target = destination / database.relative_to(data)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as src, \
                closing(sqlite3.connect(str(target))) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeError("备份数据库校验失败")
        target.chmod(0o600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="AstrBot 的 data 目录")
    parser.add_argument("destination", type=Path, help="尚未创建的备份目录")
    args = parser.parse_args()
    backup(args.data, args.destination)
    print("备份完成，请妥善保管备份目录。")
