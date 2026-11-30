"""Flask application factory for the survey-depth tile archive."""
from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request

from . import db
from .services import imports
from .services import planner
from .services import status as status_service


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.update(
        DATABASE_PATH=os.environ.get(
            "DATABASE_PATH",
            os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "archive.db"),
        ),
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,
    )
    if config:
        app.config.update(config)

    # Flask 3.x: ensure CJK text is emitted as UTF-8, not \u escapes.
    app.json.ensure_ascii = False

    app.teardown_appcontext(db.close_db)

    @app.template_filter("fromjson")
    def _fromjson(value):
        if not value:
            return []
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    @app.get("/")
    def index():
        conn = db.get_db()
        sheets = conn.execute(
            """
            SELECT s.id, s.code, s.name, s.scale,
                   (SELECT COUNT(*) FROM manifests m WHERE m.sheet_id = s.id) AS versions,
                   sc.manifest_id AS current_manifest_id,
                   m.version AS current_version
            FROM sheets s
            LEFT JOIN sheet_current sc ON sc.sheet_id = s.id
            LEFT JOIN manifests m ON m.id = sc.manifest_id
            ORDER BY s.code
            """
        ).fetchall()
        libraries = conn.execute(
            """
            SELECT l.id, l.code, l.name, l.status, l.location,
                   l.inventory_updated_at, l.status_changed_at,
                   (SELECT COUNT(*) FROM copies c WHERE c.library_id = l.id) AS copies,
                   (SELECT COUNT(DISTINCT ct.tile_id)
                      FROM copies c JOIN copy_tiles ct ON ct.copy_id = c.id
                     WHERE c.library_id = l.id) AS tiles
            FROM libraries l
            ORDER BY l.code
            """
        ).fetchall()
        summary = {
            "sheets": len(sheets),
            "libraries": len(libraries),
            "enabled_libraries": sum(1 for l in libraries if l["status"] == "enabled"),
            "ready": conn.execute(
                "SELECT COUNT(*) FROM manifest_status WHERE state = 'ready'"
            ).fetchone()[0],
            "missing": conn.execute(
                "SELECT COUNT(*) FROM manifest_status WHERE state = 'missing'"
            ).fetchone()[0],
            "missing_pieces": conn.execute(
                "SELECT COUNT(*) FROM missing_pieces"
            ).fetchone()[0],
        }
        last = conn.execute(
            "SELECT * FROM recompute_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return render_template(
            "index.html",
            sheets=sheets,
            libraries=libraries,
            summary=summary,
            last_recompute=last,
        )

    @app.get("/import")
    def import_page():
        conn = db.get_db()
        recent = conn.execute(
            "SELECT * FROM recompute_log ORDER BY id DESC LIMIT 12"
        ).fetchall()
        return render_template("import.html", recent=recent)

    def _handle_upload(kind: str):
        conn = db.get_db()
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            return _redirect_back(f"/import?error={_quote('请选择要导入的 JSON 文件')}")
        try:
            payload = json.loads(uploaded.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _redirect_back(f"/import?error={_quote('JSON 解析失败：' + str(exc))}")
        importer = imports.import_manifest if kind == "manifest" else imports.import_library
        try:
            with db.transaction(conn):
                result = importer(conn, payload)
        except imports.ImportError_ as exc:
            status_service.log_failure(
                conn, trigger=f"import:{kind}", scope="scoped", message=str(exc)
            )
            return _redirect_back(f"/import?error={_quote(str(exc) + '（未写入任何数据）')}")
        except Exception as exc:  # noqa: BLE001
            status_service.log_failure(
                conn, trigger=f"import:{kind}", scope="scoped", message=str(exc)
            )
            return _redirect_back(
                f"/import?error={_quote('导入失败，已回滚，原有结果保持不变：' + str(exc))}"
            )
        return _redirect_back(f"/import?message={_quote(result.message)}")

    @app.post("/import/manifest")
    def import_manifest_upload():
        return _handle_upload("manifest")

    @app.post("/import/library")
    def import_library_upload():
        return _handle_upload("library")

    @app.get("/sheets")
    def sheets_list():
        conn = db.get_db()
        rows = conn.execute(
            """
            SELECT s.id, s.code, s.name, s.scale,
                   m.id AS manifest_id, m.version, m.title,
                   ms.state, ms.available_tiles, ms.missing_tiles,
                   (SELECT COUNT(*) FROM manifest_tiles mt WHERE mt.manifest_id = m.id) AS total_tiles,
                   sc.manifest_id AS current_manifest_id
            FROM sheets s
            JOIN manifests m ON m.sheet_id = s.id
            LEFT JOIN manifest_status ms ON ms.manifest_id = m.id
            LEFT JOIN sheet_current sc ON sc.sheet_id = s.id
            ORDER BY s.code, m.created_at DESC, m.version
            """
        ).fetchall()
        return render_template("sheets.html", rows=rows)

    @app.get("/sheets/<int:manifest_id>")
    def sheet_detail(manifest_id):
        conn = db.get_db()
        manifest = conn.execute(
            """
            SELECT m.id, m.version, m.title, s.code AS sheet_code, s.name AS sheet_name,
                   s.scale, ms.state, ms.available_tiles, ms.missing_tiles, ms.checked_at,
                   sc.manifest_id AS current_manifest_id
            FROM manifests m
            JOIN sheets s ON s.id = m.sheet_id
            LEFT JOIN manifest_status ms ON ms.manifest_id = m.id
            LEFT JOIN sheet_current sc ON sc.sheet_id = s.id
            WHERE m.id = ?
            """,
            (manifest_id,),
        ).fetchone()
        if manifest is None:
            return render_template("not_found.html", message="图幅版本不存在"), 404
        tiles = conn.execute(
            """
            SELECT mt.seq, t.tile_code, t.edition, t.grid_row, t.grid_col,
                   ts.available, ts.enabled_libraries, ts.disabled_libraries,
                   mp.reason, mp.detail
            FROM manifest_tiles mt
            JOIN tiles t ON t.id = mt.tile_id
            LEFT JOIN tile_status ts ON ts.tile_id = mt.tile_id
            LEFT JOIN missing_pieces mp
                   ON mp.manifest_id = mt.manifest_id AND mp.tile_id = mt.tile_id
            WHERE mt.manifest_id = ?
            ORDER BY mt.seq
            """,
            (manifest_id,),
        ).fetchall()
        plan = planner.build_plan(conn, manifest_id)
        return render_template("sheet_detail.html", manifest=manifest, tiles=tiles, plan=plan)

    @app.get("/missing")
    def missing():
        conn = db.get_db()
        rows = conn.execute(
            """
            SELECT s.code AS sheet_code, s.name AS sheet_name, m.id AS manifest_id,
                   m.version, t.tile_code, t.edition, mp.reason, mp.detail,
                   ts.disabled_libraries
            FROM missing_pieces mp
            JOIN manifests m ON m.id = mp.manifest_id
            JOIN sheets s ON s.id = m.sheet_id
            JOIN tiles t ON t.id = mp.tile_id
            LEFT JOIN tile_status ts ON ts.tile_id = mp.tile_id
            ORDER BY s.code, m.version, t.tile_code
            """
        ).fetchall()
        return render_template("missing.html", rows=rows)

    @app.get("/libraries")
    def libraries_list():
        conn = db.get_db()
        libs = conn.execute(
            """
            SELECT l.*,
                   (SELECT COUNT(*) FROM copies c WHERE c.library_id = l.id) AS copies,
                   (SELECT COUNT(DISTINCT ct.tile_id)
                      FROM copies c JOIN copy_tiles ct ON ct.copy_id = c.id
                     WHERE c.library_id = l.id) AS tiles
            FROM libraries l ORDER BY l.code
            """
        ).fetchall()
        return render_template("libraries.html", libraries=libs)

    @app.post("/libraries/<int:library_id>/status")
    def library_status(library_id):
        conn = db.get_db()
        new_status = (request.form.get("status") or "").strip()
        try:
            with db.transaction(conn):
                result = imports.set_library_status(conn, library_id, new_status)
        except imports.ImportError_ as exc:
            status_service.log_failure(
                conn,
                trigger=f"library-status:{library_id}",
                scope="library",
                library_id=library_id,
                message=str(exc),
            )
            return _redirect_back(f"/libraries?error={_quote(str(exc))}")
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator
            status_service.log_failure(
                conn,
                trigger=f"library-status:{library_id}",
                scope="library",
                library_id=library_id,
                message=str(exc),
            )
            return _redirect_back(
                f"/libraries?error={_quote('状态更新失败，原有结果保持不变：' + str(exc))}"
            )
        return _redirect_back(
            f"/libraries?message={_quote(result.message)}"
        )

    @app.get("/plan/<int:manifest_id>")
    def plan(manifest_id):
        conn = db.get_db()
        try:
            result = planner.build_plan(conn, manifest_id)
        except LookupError as exc:
            return render_template("not_found.html", message=str(exc)), 404
        return render_template("plan.html", plan=result)

    @app.get("/api/plan/<int:manifest_id>")
    def api_plan(manifest_id):
        conn = db.get_db()
        try:
            result = planner.build_plan(conn, manifest_id)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        return jsonify(result)

    @app.get("/api/summary")
    def api_summary():
        conn = db.get_db()
        return jsonify(
            {
                "ready": conn.execute(
                    "SELECT COUNT(*) FROM manifest_status WHERE state = 'ready'"
                ).fetchone()[0],
                "missing": conn.execute(
                    "SELECT COUNT(*) FROM manifest_status WHERE state = 'missing'"
                ).fetchone()[0],
                "missing_pieces": conn.execute(
                    "SELECT COUNT(*) FROM missing_pieces"
                ).fetchone()[0],
                "libraries": [
                    dict(r)
                    for r in conn.execute(
                        "SELECT code, name, status FROM libraries ORDER BY code"
                    )
                ],
            }
        )

    @app.post("/recheck")
    def recheck():
        conn = db.get_db()
        try:
            with db.transaction(conn):
                result = status_service.recompute(
                    conn, trigger="manual", scope="full"
                )
        except Exception as exc:  # noqa: BLE001
            status_service.log_failure(
                conn, trigger="manual", scope="full", message=str(exc)
            )
            return _redirect_back(f"/?error={_quote('全量复核失败：' + str(exc))}")
        return _redirect_back(
            "/?message="
            + _quote(
                f"全量复核完成：{result['tile_count']} 片瓦片、"
                f"{result['manifest_count']} 个版本"
            )
        )

    @app.get("/api/recompute-log")
    def recompute_log():
        conn = db.get_db()
        rows = conn.execute(
            "SELECT * FROM recompute_log ORDER BY id DESC LIMIT 50"
        ).fetchall()
        return jsonify([dict(r) for r in rows])

    from . import cli

    cli.register(app)

    return app


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value)


def _redirect_back(url: str):
    from flask import redirect

    return redirect(url)
