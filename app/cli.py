"""Command-line import tool.

Usage (inside the web container or locally)::

    flask --app app:create_app import-manifest demo/manifests/h48_2024a.json
    flask --app app:create_app import-library demo/libraries/BK-01.json
    flask --app app:create_app init-db
    flask --app app:create_app recheck
    flask --app app:create_app seed-demo

Each file import is one transaction; on failure nothing is committed and the
exit code is non-zero.
"""
from __future__ import annotations

import json
import os

import click
from flask import current_app

from . import db
from .services import imports
from .services import status as status_service


def _read_json(path: str) -> dict:
    if not os.path.isfile(path):
        raise click.ClickException(f"文件不存在：{path}")
    with open(path, "r", encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except json.JSONDecodeError as exc:
            raise click.ClickException(f"JSON 解析失败 {path}: {exc}") from exc


def _run_import(conn, func, payload, label):
    try:
        with db.transaction(conn):
            result = func(conn, payload)
    except imports.ImportError_ as exc:
        status_service.log_failure(
            conn, trigger=f"cli:{label}", scope="scoped", message=str(exc)
        )
        click.echo(f"✗ {label}: {exc}", err=True)
        raise click.exceptions.Exit(1)
    except Exception as exc:  # noqa: BLE001
        status_service.log_failure(
            conn, trigger=f"cli:{label}", scope="scoped", message=str(exc)
        )
        click.echo(f"✗ {label}: 事务已回滚（{exc}）", err=True)
        raise click.exceptions.Exit(1)
    click.echo(f"✓ {result.message}")
    click.echo(
        f"  复核 {result.details.get('tile_count', 0)} 片瓦片、"
        f"{result.details.get('manifest_count', 0)} 个图幅版本（rev {result.details.get('rev')}）"
    )


def register(app):
    @app.cli.command("init-db")
    def init_db_cmd():
        """Create tables if absent."""
        with db.transaction(db.get_db()):
            db.init_db(db.get_db())
        click.echo(f"✓ 数据库已初始化：{app.config['DATABASE_PATH']}")

    @app.cli.command("import-manifest")
    @click.argument("path", type=click.Path())
    def import_manifest_cmd(path):
        """Import a sheet manifest JSON file."""
        payload = _read_json(path)
        _run_import(db.get_db(), imports.import_manifest, payload, path)

    @app.cli.command("import-library")
    @click.argument("path", type=click.Path())
    def import_library_cmd(path):
        """Import a backup-library inventory JSON file."""
        payload = _read_json(path)
        _run_import(db.get_db(), imports.import_library, payload, path)

    @app.cli.command("recheck")
    def recheck_cmd():
        """Full recomputation of all availability results."""
        conn = db.get_db()
        try:
            with db.transaction(conn):
                result = status_service.recompute(conn, trigger="manual", scope="full")
        except Exception as exc:  # noqa: BLE001
            click.echo(f"✗ 全量复核失败，原有结果保持不变：{exc}", err=True)
            raise click.exceptions.Exit(1)
        click.echo(
            f"✓ 全量复核 {result['tile_count']} 片瓦片、"
            f"{result['manifest_count']} 个版本（rev {result['rev']}）"
        )

    @app.cli.command("export-json")
    @click.argument("manifest_id", type=int)
    def export_json_cmd(manifest_id):
        """Print a manifest (for round-trip / backup)."""
        from .services import planner

        conn = db.get_db()
        try:
            plan = planner.build_plan(conn, manifest_id)
        except LookupError as exc:
            raise click.ClickException(str(exc))
        click.echo(json.dumps(plan, ensure_ascii=False, indent=2))
