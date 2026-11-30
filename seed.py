#!/usr/bin/env python3
"""Bootstrap the database and load the demonstration archive.

Run inside the container (or locally with DATABASE_PATH set):

    python seed.py [--reset]

It is safe to run repeatedly: manifests/libraries are upserted and the
resulting availability is recomputed in the same transaction.  Unlike the
CLI's one-file imports, this command intentionally runs every file in a
single transaction so a demo load is all-or-nothing.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys

from app import create_app, db
from app.services import imports


def load_json_fixtures(conn, directory: str, importer, pattern: str, label: str) -> int:
    paths = sorted(glob.glob(os.path.join(directory, pattern)))
    if not paths:
        print(f"! 未找到 {label} 文件：{directory}/{pattern}", file=sys.stderr)
        return 0
    # Libraries must be imported after manifests (they reference tiles), so the
    # caller orders the calls; here we import in filename order.
    for path in paths:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        importer(conn, payload)
        print(f"  · {label}: {os.path.basename(path)}")
    return len(paths)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--reset", action="store_true", help="delete the existing database first"
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="load demo fixtures even if the database already has data",
    )
    parser.add_argument(
        "--demo-dir",
        default=os.environ.get("DEMO_DIR", "/app/demo"),
        help="directory containing manifests/ and libraries/",
    )
    args = parser.parse_args()

    app = create_app()
    database_path = app.config["DATABASE_PATH"]

    if args.reset:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(database_path + suffix)
            except FileNotFoundError:
                pass

    os.makedirs(os.path.dirname(database_path) or ".", exist_ok=True)
    conn = db.connect(database_path)
    try:
        with db.transaction(conn):
            db.init_db(conn)
        print(f"✓ 数据库就绪：{database_path}")

        manifest_dir = os.path.join(args.demo_dir, "manifests")
        library_dir = os.path.join(args.demo_dir, "libraries")
        # Only load the demo fixtures into a brand-new database (or after
        # --reset).  Otherwise every container restart would overwrite an
        # operator's live manifests and library inventories.
        has_data = conn.execute("SELECT COUNT(*) FROM sheets").fetchone()[0] > 0
        if has_data and not args.demo:
            print("· 数据库已有数据，跳过演示数据（如需重载请加 --reset 或 --demo）")
            return 0
        if os.path.isdir(manifest_dir) and os.path.isdir(library_dir):
            try:
                with db.transaction(conn):
                    n_m = load_json_fixtures(
                        conn, manifest_dir, imports.import_manifest, "*.json", "清单"
                    )
                    n_l = load_json_fixtures(
                        conn, library_dir, imports.import_library, "*.json", "备份库"
                    )
            except imports.ImportError_ as exc:
                print(f"✗ 演示数据加载失败，已回滚：{exc}", file=sys.stderr)
                return 1
            except Exception as exc:  # noqa: BLE001
                print(f"✗ 演示数据加载失败，已回滚：{exc}", file=sys.stderr)
                return 1
            print(f"✓ 演示数据：{n_m} 个清单、{n_l} 个备份库")
        else:
            print("· 未提供演示目录，跳过演示数据", file=sys.stderr)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
