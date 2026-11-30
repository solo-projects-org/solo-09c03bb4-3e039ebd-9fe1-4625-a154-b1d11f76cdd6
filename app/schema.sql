PRAGMA foreign_keys = ON;

-- 图幅 ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sheets (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    scale       TEXT,
    created_at  TEXT NOT NULL
);

-- 图幅的某个登记版本（清单的归属） --------------------------------------
CREATE TABLE IF NOT EXISTS manifests (
    id          INTEGER PRIMARY KEY,
    sheet_id    INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    version     TEXT NOT NULL,
    title       TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (sheet_id, version)
);

-- 图幅当前生效的版本 ------------------------------------------------------
CREATE TABLE IF NOT EXISTS sheet_current (
    sheet_id    INTEGER PRIMARY KEY REFERENCES sheets(id) ON DELETE CASCADE,
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE
);

-- 瓦片。以“瓦片号 + 版次”标识，同版瓦片可被多个图幅的清单共同引用。 ---
CREATE TABLE IF NOT EXISTS tiles (
    id          INTEGER PRIMARY KEY,
    tile_code   TEXT NOT NULL,
    edition     TEXT NOT NULL,
    grid_row    INTEGER,
    grid_col    INTEGER,
    description TEXT,
    UNIQUE (tile_code, edition)
);

-- 清单中登记的瓦片及拼回顺序 --------------------------------------------
CREATE TABLE IF NOT EXISTS manifest_tiles (
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    tile_id     INTEGER NOT NULL REFERENCES tiles(id) ON DELETE RESTRICT,
    seq         INTEGER NOT NULL,
    PRIMARY KEY (manifest_id, tile_id),
    UNIQUE (manifest_id, seq)
);

-- 备份库 ----------------------------------------------------------------
CREATE TABLE IF NOT EXISTS libraries (
    id                  INTEGER PRIMARY KEY,
    code                TEXT NOT NULL UNIQUE,
    name                TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'enabled'
                        CHECK (status IN ('enabled', 'disabled')),
    location            TEXT,
    created_at          TEXT NOT NULL,
    inventory_updated_at TEXT,
    status_changed_at   TEXT
);

-- 备份库中的实存副本（一个副本文件可以装有多片瓦片） --------------------
CREATE TABLE IF NOT EXISTS copies (
    id          INTEGER PRIMARY KEY,
    library_id  INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    copy_code   TEXT NOT NULL,
    path        TEXT NOT NULL,
    medium      TEXT,
    checksum    TEXT,
    note        TEXT,
    UNIQUE (library_id, copy_code)
);

CREATE TABLE IF NOT EXISTS copy_tiles (
    copy_id     INTEGER NOT NULL REFERENCES copies(id) ON DELETE CASCADE,
    tile_id     INTEGER NOT NULL REFERENCES tiles(id) ON DELETE RESTRICT,
    seq         INTEGER NOT NULL,
    PRIMARY KEY (copy_id, tile_id)
);

-- 复核结果：瓦片级 ------------------------------------------------------
CREATE TABLE IF NOT EXISTS tile_status (
    tile_id             INTEGER PRIMARY KEY REFERENCES tiles(id) ON DELETE CASCADE,
    available           INTEGER NOT NULL CHECK (available IN (0, 1)),
    enabled_libraries   TEXT NOT NULL DEFAULT '',
    disabled_libraries  TEXT NOT NULL DEFAULT '',
    checked_rev         INTEGER NOT NULL DEFAULT 0
);

-- 复核结果：清单/版次级 ------------------------------------------------
CREATE TABLE IF NOT EXISTS manifest_status (
    manifest_id     INTEGER PRIMARY KEY REFERENCES manifests(id) ON DELETE CASCADE,
    state           TEXT NOT NULL CHECK (state IN ('ready', 'missing')),
    available_tiles INTEGER NOT NULL,
    missing_tiles   INTEGER NOT NULL,
    checked_rev     INTEGER NOT NULL DEFAULT 0,
    checked_at      TEXT
);

-- 缺件明细 --------------------------------------------------------------
CREATE TABLE IF NOT EXISTS missing_pieces (
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    tile_id     INTEGER NOT NULL REFERENCES tiles(id) ON DELETE CASCADE,
    reason      TEXT NOT NULL CHECK (reason IN ('no_copy', 'library_disabled')),
    detail      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (manifest_id, tile_id)
);

-- 每次复核的范围与结果（用于核查“只复核受影响的部分”） ------------------
CREATE TABLE IF NOT EXISTS recompute_log (
    id              INTEGER PRIMARY KEY,
    trigger         TEXT NOT NULL,
    library_id      INTEGER REFERENCES libraries(id) ON DELETE SET NULL,
    scope           TEXT NOT NULL CHECK (scope IN ('full', 'library', 'scoped')),
    tile_count      INTEGER NOT NULL DEFAULT 0,
    manifest_count  INTEGER NOT NULL DEFAULT 0,
    rev             INTEGER,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    ok              INTEGER NOT NULL DEFAULT 0,
    message         TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_manifest_tiles_tile ON manifest_tiles(tile_id);
CREATE INDEX IF NOT EXISTS idx_copies_library ON copies(library_id);
CREATE INDEX IF NOT EXISTS idx_copy_tiles_tile ON copy_tiles(tile_id);
CREATE INDEX IF NOT EXISTS idx_missing_manifest ON missing_pieces(manifest_id);
