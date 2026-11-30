"""Import of sheet manifests and backup-library inventories.

Every import runs in a single SQLite transaction: the new/changed rows and
the recomputed availability status are committed together.  If validation or
any statement fails the whole transaction rolls back, so the previous
manifests, inventories and availability results stay as they were.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ..util import utc_now
from . import status as status_service


class ImportError_(Exception):
    """Raised for malformed or inconsistent import payloads."""


@dataclass
class ImportResult:
    changed: bool
    message: str
    details: dict


def _require(condition, message: str) -> None:
    if not condition:
        raise ImportError_(message)


def _text(value, field: str, *, required: bool = True, max_len: int = 200) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ImportError_(f"缺少字段 {field}")
        return None
    if not isinstance(value, str):
        raise ImportError_(f"字段 {field} 必须是字符串")
    value = value.strip()
    if len(value) > max_len:
        raise ImportError_(f"字段 {field} 超过 {max_len} 字符")
    return value


def _int_or_none(value, field: str) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ImportError_(f"字段 {field} 必须是整数")


def _get_or_create_tile(conn, tile_code: str, edition: str, row=None, col=None, desc=None) -> int:
    existing = conn.execute(
        "SELECT id FROM tiles WHERE tile_code = ? AND edition = ?",
        (tile_code, edition),
    ).fetchone()
    if existing:
        # Grid coordinates are metadata; refresh them but never remove a tile
        # that other manifests still reference.
        conn.execute(
            """
            UPDATE tiles SET grid_row = COALESCE(?, grid_row),
                             grid_col = COALESCE(?, grid_col),
                             description = COALESCE(?, description)
            WHERE id = ?
            """,
            (row, col, desc, existing["id"]),
        )
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO tiles(tile_code, edition, grid_row, grid_col, description) "
        "VALUES (?, ?, ?, ?, ?)",
        (tile_code, edition, row, col, desc),
    )
    return cur.lastrowid


def import_manifest(conn: sqlite3.Connection, payload: dict) -> ImportResult:
    """Import one sheet-version manifest.

    Expected payload::

        {
          "sheet": {"code": "H-48-1", "name": "...", "scale": "1:50000"},
          "version": "2024A",
          "title": "...",
          "activate": true,
          "tiles": [{"code": "T001", "edition": "1", "row": 1, "col": 1}, ...]
        }
    """
    if not isinstance(payload, dict):
        raise ImportError_("清单必须是 JSON 对象")
    sheet = payload.get("sheet")
    _require(isinstance(sheet, dict), "缺少 sheet 对象")
    sheet_code = _text(sheet.get("code"), "sheet.code")
    sheet_name = _text(sheet.get("name"), "sheet.name")
    scale = _text(sheet.get("scale"), "sheet.scale", required=False, max_len=50)
    version = _text(payload.get("version"), "version", max_len=50)
    title = _text(payload.get("title"), "title", required=False, max_len=300)

    tiles = payload.get("tiles")
    _require(isinstance(tiles, list) and tiles, "tiles 必须是非空数组")

    seen: set[tuple[str, str]] = set()
    parsed_tiles = []
    for idx, item in enumerate(tiles):
        _require(isinstance(item, dict), f"tiles[{idx}] 必须是对象")
        code = _text(item.get("code"), f"tiles[{idx}].code")
        edition = _text(item.get("edition"), f"tiles[{idx}].edition", max_len=50)
        key = (code, edition)
        _require(key not in seen, f"清单中重复的瓦片 {code}（版次 {edition}）")
        seen.add(key)
        parsed_tiles.append(
            {
                "code": code,
                "edition": edition,
                "row": _int_or_none(item.get("row"), f"tiles[{idx}].row"),
                "col": _int_or_none(item.get("col"), f"tiles[{idx}].col"),
                "desc": _text(item.get("description"), f"tiles[{idx}].description", required=False),
            }
        )

    sheet_row = conn.execute("SELECT id FROM sheets WHERE code = ?", (sheet_code,)).fetchone()
    if sheet_row:
        sheet_id = sheet_row["id"]
        conn.execute(
            "UPDATE sheets SET name = ?, scale = COALESCE(?, scale) WHERE id = ?",
            (sheet_name, scale, sheet_id),
        )
    else:
        cur = conn.execute(
            "INSERT INTO sheets(code, name, scale, created_at) VALUES (?, ?, ?, ?)",
            (sheet_code, sheet_name, scale, utc_now()),
        )
        sheet_id = cur.lastrowid

    manifest_row = conn.execute(
        "SELECT id FROM manifests WHERE sheet_id = ? AND version = ?",
        (sheet_id, version),
    ).fetchone()
    if manifest_row:
        manifest_id = manifest_row["id"]
        conn.execute(
            "UPDATE manifests SET title = COALESCE(?, title) WHERE id = ?",
            (title, manifest_id),
        )
    else:
        cur = conn.execute(
            "INSERT INTO manifests(sheet_id, version, title, created_at) VALUES (?, ?, ?, ?)",
            (sheet_id, version, title, utc_now()),
        )
        manifest_id = cur.lastrowid

    tile_ids = []
    for seq, tile in enumerate(parsed_tiles, start=1):
        tile_id = _get_or_create_tile(
            conn, tile["code"], tile["edition"], tile["row"], tile["col"], tile["desc"]
        )
        tile_ids.append(tile_id)

    conn.execute("DELETE FROM manifest_tiles WHERE manifest_id = ?", (manifest_id,))
    for seq, tile_id in enumerate(tile_ids, start=1):
        conn.execute(
            "INSERT INTO manifest_tiles(manifest_id, tile_id, seq) VALUES (?, ?, ?)",
            (manifest_id, tile_id, seq),
        )

    activate = payload.get("activate", True)
    _require(isinstance(activate, bool), "activate 必须是布尔值")
    if activate:
        conn.execute(
            """
            INSERT INTO sheet_current(sheet_id, manifest_id) VALUES (?, ?)
            ON CONFLICT(sheet_id) DO UPDATE SET manifest_id = excluded.manifest_id
            """,
            (sheet_id, manifest_id),
        )

    result = status_service.recompute(
        conn,
        trigger=f"manifest:{sheet_code}:{version}",
        scope="scoped",
        manifest_ids=[manifest_id],
    )
    return ImportResult(
        changed=True,
        message=f"清单 {sheet_code} 版本 {version} 已导入并复核",
        details={"sheet": sheet_code, "version": version, **result},
    )


def import_library(conn: sqlite3.Connection, payload: dict) -> ImportResult:
    """Import one backup-library inventory.

    Expected payload::

        {
          "library": {"code": "BK-A", "name": "...", "location": "...",
                      "status": "enabled"},
          "copies": [
            {"copy": "C-01", "path": "/backup/BK-A/C-01.tar",
             "medium": "LTO", "checksum": "...",
             "tiles": [{"code": "T001", "edition": "1"}]}
          ]
        }

    Tiles that are not registered by any manifest are rejected, because the
    inventory must describe something the archive can actually ask for.
    """
    if not isinstance(payload, dict):
        raise ImportError_("备份库清单必须是 JSON 对象")
    lib = payload.get("library")
    _require(isinstance(lib, dict), "缺少 library 对象")
    lib_code = _text(lib.get("code"), "library.code")
    lib_name = _text(lib.get("name"), "library.name")
    location = _text(lib.get("location"), "library.location", required=False, max_len=500)

    existing_lib = conn.execute(
        "SELECT id, status FROM libraries WHERE code = ?", (lib_code,)
    ).fetchone()
    # Omitting `status` must not silently re-enable a disabled library; keep
    # the current state, and default to enabled only for a brand-new library.
    lib_status = lib.get("status")
    if lib_status is None:
        lib_status = existing_lib["status"] if existing_lib else "enabled"
    _require(lib_status in ("enabled", "disabled"), "library.status 只能是 enabled 或 disabled")

    copies = payload.get("copies", [])
    _require(isinstance(copies, list), "copies 必须是数组")

    parsed_copies = []
    copy_codes: set[str] = set()
    for ci, copy in enumerate(copies):
        _require(isinstance(copy, dict), f"copies[{ci}] 必须是对象")
        copy_code = _text(copy.get("copy"), f"copies[{ci}].copy", max_len=100)
        _require(copy_code not in copy_codes, f"copies 中重复的副本号 {copy_code}")
        copy_codes.add(copy_code)
        path = _text(copy.get("path"), f"copies[{ci}].path", max_len=1000)
        medium = _text(copy.get("medium"), f"copies[{ci}].medium", required=False, max_len=50)
        checksum = _text(copy.get("checksum"), f"copies[{ci}].checksum", required=False, max_len=200)
        note = _text(copy.get("note"), f"copies[{ci}].note", required=False, max_len=500)
        tile_refs = copy.get("tiles")
        _require(isinstance(tile_refs, list) and tile_refs, f"copies[{ci}].tiles 必须是非空数组")
        parsed_tiles = []
        seen_tiles = set()
        for ti, ref in enumerate(tile_refs):
            _require(isinstance(ref, dict), f"copies[{ci}].tiles[{ti}] 必须是对象")
            code = _text(ref.get("code"), f"copies[{ci}].tiles[{ti}].code")
            edition = _text(
                ref.get("edition"), f"copies[{ci}].tiles[{ti}].edition", max_len=50
            )
            key = (code, edition)
            _require(key not in seen_tiles, f"副本 {copy_code} 中重复的瓦片 {code}（{edition}）")
            seen_tiles.add(key)
            parsed_tiles.append((code, edition))
        parsed_copies.append(
            {
                "copy": copy_code,
                "path": path,
                "medium": medium,
                "checksum": checksum,
                "note": note,
                "tiles": parsed_tiles,
            }
        )

    # Validate every referenced tile exists, doing all checks before any write
    # so the error message is complete.
    tile_ids_by_ref: dict[tuple[str, str], int] = {}
    for code, edition in {
        ref for pc in parsed_copies for ref in pc["tiles"]
    }:
        row = conn.execute(
            "SELECT id FROM tiles WHERE tile_code = ? AND edition = ?", (code, edition)
        ).fetchone()
        _require(
            row is not None,
            f"瓦片 {code}（版次 {edition}）未被任何图幅清单登记，不能写入备份库",
        )
        tile_ids_by_ref[(code, edition)] = row["id"]

    now = utc_now()
    lib_row = existing_lib
    if lib_row:
        library_id = lib_row["id"]
        status_changed = lib_row["status"] != lib_status
        conn.execute(
            """
            UPDATE libraries
            SET name = ?, location = COALESCE(?, location), status = ?,
                inventory_updated_at = ?,
                status_changed_at = CASE WHEN ? THEN ? ELSE status_changed_at END
            WHERE id = ?
            """,
            (lib_name, location, lib_status, now, 1 if status_changed else 0, now, library_id),
        )
    else:
        cur = conn.execute(
            """
            INSERT INTO libraries(code, name, location, status, created_at,
                                  inventory_updated_at, status_changed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (lib_code, lib_name, location, lib_status, now, now, now),
        )
        library_id = cur.lastrowid

    # Inventory is the authoritative list of physical copies for this library:
    # replace it, so removed copies disappear from availability too.  Tiles
    # that were only held by removed copies must be rechecked as well, hence
    # the union of old and new tile ids.
    old_touched: set[int] = set()
    if lib_row:
        old_touched = {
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
    conn.execute("DELETE FROM copies WHERE library_id = ?", (library_id,))
    touched_tiles: set[int] = set()
    for pc in parsed_copies:
        cur = conn.execute(
            """
            INSERT INTO copies(library_id, copy_code, path, medium, checksum, note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (library_id, pc["copy"], pc["path"], pc["medium"], pc["checksum"], pc["note"]),
        )
        copy_id = cur.lastrowid
        for seq, ref in enumerate(pc["tiles"], start=1):
            tile_id = tile_ids_by_ref[ref]
            touched_tiles.add(tile_id)
            conn.execute(
                "INSERT INTO copy_tiles(copy_id, tile_id, seq) VALUES (?, ?, ?)",
                (copy_id, tile_id, seq),
            )

    result = status_service.recompute(
        conn,
        trigger=f"library:{lib_code}",
        scope="scoped",
        tile_ids=touched_tiles | old_touched,
    )
    return ImportResult(
        changed=True,
        message=f"备份库 {lib_code} 清单已导入（{len(parsed_copies)} 个副本）",
        details={
            "library": lib_code,
            "status": lib_status,
            "copies": len(parsed_copies),
            "tiles": len(touched_tiles | old_touched),
            **result,
        },
    )


def set_library_status(conn: sqlite3.Connection, library_id: int, new_status: str) -> ImportResult:
    """Enable / disable a backup library and recheck only affected items.

    The status flip and the recomputation share one transaction.  If the
    recomputation raises, the status flip is rolled back and the previous
    availability result remains valid.
    """
    if new_status not in ("enabled", "disabled"):
        raise ImportError_("状态只能是 enabled 或 disabled")
    row = conn.execute(
        "SELECT id, code, status FROM libraries WHERE id = ?", (library_id,)
    ).fetchone()
    if row is None:
        raise ImportError_("备份库不存在")

    if row["status"] == new_status:
        return ImportResult(
            changed=False,
            message=f"备份库 {row['code']} 已是 {new_status}，无需变更",
            details={"library": row["code"], "status": new_status, "changed": False},
        )

    now = utc_now()
    conn.execute(
        "UPDATE libraries SET status = ?, status_changed_at = ? WHERE id = ?",
        (new_status, now, library_id),
    )
    result = status_service.recompute(
        conn,
        trigger=f"library-status:{row['code']}:{new_status}",
        scope="library",
        library_id=library_id,
    )
    return ImportResult(
        changed=True,
        message=f"备份库 {row['code']} 已{'恢复' if new_status == 'enabled' else '停用'}，"
        f"复核对 {result['tile_count']} 片瓦片、{result['manifest_count']} 个图幅版本的影响",
        details={
            "library": row["code"],
            "status": new_status,
            "changed": True,
            "scope": "library",
            **result,
        },
    )
