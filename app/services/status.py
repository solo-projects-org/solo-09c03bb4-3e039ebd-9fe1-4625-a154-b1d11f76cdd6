"""Tile / manifest availability recomputation.

All functions here expect to run inside an existing SQLite write
transaction owned by the caller (see :func:`app.db.transaction`).  That is
what makes "library status and result update together" work: if anything
fails, the whole status flip *and* the derived rows roll back, leaving the
previous result untouched.
"""
from __future__ import annotations

import json
import sqlite3

from ..util import utc_now


def _load_sources(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def collect_sources(conn: sqlite3.Connection, tile_id: int) -> list[dict]:
    """Physical copies containing *tile_id*, with their library status."""
    rows = conn.execute(
        """
        SELECT l.code AS library, l.name AS library_name, l.status AS status,
               c.copy_code AS copy, c.path AS path, c.medium AS medium
        FROM copy_tiles ct
        JOIN copies c       ON c.id = ct.copy_id
        JOIN libraries l    ON l.id = c.library_id
        WHERE ct.tile_id = ?
        ORDER BY l.code, c.copy_code
        """,
        (tile_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _source_payload(source: dict) -> dict:
    return {
        "library": source["library"],
        "library_name": source["library_name"],
        "copy": source["copy"],
        "path": source["path"],
        "medium": source["medium"],
    }


def recompute_tile(conn: sqlite3.Connection, tile_id: int, rev: int) -> bool:
    sources = collect_sources(conn, tile_id)
    enabled = [_source_payload(s) for s in sources if s["status"] == "enabled"]
    disabled = [_source_payload(s) for s in sources if s["status"] == "disabled"]
    available = 1 if enabled else 0
    conn.execute(
        """
        INSERT INTO tile_status
            (tile_id, available, enabled_libraries, disabled_libraries, checked_rev)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(tile_id) DO UPDATE SET
            available = excluded.available,
            enabled_libraries = excluded.enabled_libraries,
            disabled_libraries = excluded.disabled_libraries,
            checked_rev = excluded.checked_rev
        """,
        (
            tile_id,
            available,
            json.dumps(enabled, ensure_ascii=False),
            json.dumps(disabled, ensure_ascii=False),
            rev,
        ),
    )
    return bool(available)


def _missing_detail(disabled: list[dict]) -> str:
    if not disabled:
        return "各备份库均无实存副本"
    parts = []
    seen = set()
    for src in disabled:
        key = src["library"]
        if key in seen:
            continue
        seen.add(key)
        copies = sorted({s["copy"] for s in disabled if s["library"] == key})
        parts.append(f"{src['library']}（{', '.join(copies)}）")
    return "仅存于停用库：" + "；".join(parts)


def recompute_manifest(conn: sqlite3.Connection, manifest_id: int, rev: int) -> dict:
    rows = conn.execute(
        """
        SELECT mt.seq, mt.tile_id, t.tile_code, t.edition,
               ts.available, ts.enabled_libraries, ts.disabled_libraries
        FROM manifest_tiles mt
        JOIN tiles t ON t.id = mt.tile_id
        LEFT JOIN tile_status ts ON ts.tile_id = mt.tile_id
        WHERE mt.manifest_id = ?
        ORDER BY mt.seq
        """,
        (manifest_id,),
    ).fetchall()

    # Defensive: a tile of a just-imported manifest may not have a status row
    # yet (e.g. it was never touched by a previous import).  Compute it inside
    # this same transaction so the manifest result is never based on NULLs.
    for row in rows:
        if row["available"] is None:
            recompute_tile(conn, row["tile_id"], rev)

    rows = conn.execute(
        """
        SELECT mt.seq, mt.tile_id, t.tile_code, t.edition,
               ts.available, ts.enabled_libraries, ts.disabled_libraries
        FROM manifest_tiles mt
        JOIN tiles t ON t.id = mt.tile_id
        LEFT JOIN tile_status ts ON ts.tile_id = mt.tile_id
        WHERE mt.manifest_id = ?
        ORDER BY mt.seq
        """,
        (manifest_id,),
    ).fetchall()

    missing = 0
    conn.execute("DELETE FROM missing_pieces WHERE manifest_id = ?", (manifest_id,))
    for row in rows:
        if row["available"]:
            continue
        missing += 1
        disabled = _load_sources(row["disabled_libraries"])
        reason = "library_disabled" if disabled else "no_copy"
        conn.execute(
            """
            INSERT INTO missing_pieces(manifest_id, tile_id, reason, detail)
            VALUES (?, ?, ?, ?)
            """,
            (manifest_id, row["tile_id"], reason, _missing_detail(disabled)),
        )

    total = len(rows)
    state = "ready" if total > 0 and missing == 0 else "missing"
    conn.execute(
        """
        INSERT INTO manifest_status
            (manifest_id, state, available_tiles, missing_tiles, checked_rev, checked_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(manifest_id) DO UPDATE SET
            state = excluded.state,
            available_tiles = excluded.available_tiles,
            missing_tiles = excluded.missing_tiles,
            checked_rev = excluded.checked_rev,
            checked_at = excluded.checked_at
        """,
        (manifest_id, state, total - missing, missing, rev, utc_now()),
    )
    return {"state": state, "available": total - missing, "missing": missing, "total": total}


def recompute(
    conn: sqlite3.Connection,
    *,
    trigger: str,
    scope: str,
    library_id: int | None = None,
    tile_ids=None,
    manifest_ids=None,
) -> dict:
    """Recompute availability for a well-defined slice of the archive.

    scope:
      * ``full``    – every tile and every manifest (manual full recheck).
      * ``library`` – only tiles held by the given library and the manifests
                      that reference them.  This is the scoped recheck used
                      when a backup library is disabled or restored.
      * ``scoped``  – explicit tile/manifest ids, used by imports.  Manifests
                      referencing the affected tiles are added automatically.
    """
    if scope not in ("full", "library", "scoped"):
        raise ValueError(f"unknown scope: {scope}")
    if scope == "library" and library_id is None:
        raise ValueError("library scope requires library_id")

    started = utc_now()
    cur = conn.execute(
        """
        INSERT INTO recompute_log
            (trigger, library_id, scope, started_at)
        VALUES (?, ?, ?, ?)
        """,
        (trigger, library_id, scope, started),
    )
    rev = cur.lastrowid

    tile_set: set[int] = set()
    manifest_set: set[int] = set()

    if scope == "full":
        tile_set = {r[0] for r in conn.execute("SELECT id FROM tiles")}
        manifest_set = {r[0] for r in conn.execute("SELECT id FROM manifests")}
    else:
        if scope == "library":
            tile_set = {
                r[0]
                for r in conn.execute(
                    """
                    SELECT DISTINCT ct.tile_id
                    FROM copy_tiles ct
                    JOIN copies c ON c.id = ct.copy_id
                    WHERE c.library_id = ?
                    """,
                    (library_id,),
                )
            }
        else:
            tile_set = {int(t) for t in (tile_ids or ())}

        manifest_set = {int(m) for m in (manifest_ids or ())}

        if tile_set:
            marks = ",".join("?" for _ in tile_set)
            manifest_set |= {
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT manifest_id FROM manifest_tiles "
                    f"WHERE tile_id IN ({marks})",
                    sorted(tile_set),
                )
            }

        # A newly created / changed manifest may reference tiles that have no
        # status row at all.  Those tiles must be computed before the manifest.
        if manifest_set:
            marks = ",".join("?" for _ in manifest_set)
            tile_set |= {
                r[0]
                for r in conn.execute(
                    f"""
                    SELECT DISTINCT mt.tile_id
                    FROM manifest_tiles mt
                    LEFT JOIN tile_status ts ON ts.tile_id = mt.tile_id
                    WHERE mt.manifest_id IN ({marks}) AND ts.tile_id IS NULL
                    """,
                    sorted(manifest_set),
                )
            }

    for tile_id in sorted(tile_set):
        recompute_tile(conn, tile_id, rev)
    for manifest_id in sorted(manifest_set):
        recompute_manifest(conn, manifest_id, rev)

    finished = utc_now()
    conn.execute(
        """
        UPDATE recompute_log
        SET tile_count = ?, manifest_count = ?, finished_at = ?, ok = 1
        WHERE id = ?
        """,
        (len(tile_set), len(manifest_set), finished, rev),
    )
    return {
        "rev": rev,
        "scope": scope,
        "trigger": trigger,
        "tile_count": len(tile_set),
        "manifest_count": len(manifest_set),
        "started_at": started,
        "finished_at": finished,
    }


def log_failure(
    conn: sqlite3.Connection,
    *,
    trigger: str,
    scope: str,
    message: str,
    library_id: int | None = None,
) -> None:
    """Best-effort failure record written *after* a rollback."""
    now = utc_now()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO recompute_log
                (trigger, library_id, scope, started_at, finished_at, ok, message)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            (trigger, library_id, scope, now, now, message[:2000]),
        )
        conn.commit()
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
