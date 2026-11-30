import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, db  # noqa: E402
from app.services import imports, planner, status  # noqa: E402

DEMO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "demo")


def load_demo(conn):
    for name in sorted(os.listdir(os.path.join(DEMO, "manifests"))):
        with open(os.path.join(DEMO, "manifests", name), encoding="utf-8") as fh:
            imports.import_manifest(conn, json.load(fh))
    for name in sorted(os.listdir(os.path.join(DEMO, "libraries"))):
        with open(os.path.join(DEMO, "libraries", name), encoding="utf-8") as fh:
            imports.import_library(conn, json.load(fh))


@pytest.fixture()
def conn(tmp_path):
    path = str(tmp_path / "test.db")
    app = create_app({"DATABASE_PATH": path, "TESTING": True})
    c = db.connect(path)
    with db.transaction(c):
        db.init_db(c)
        load_demo(c)
    yield c
    c.close()


@pytest.fixture()
def client(tmp_path):
    path = str(tmp_path / "web.db")
    app = create_app({"DATABASE_PATH": path, "TESTING": True})
    c = db.connect(path)
    with db.transaction(c):
        db.init_db(c)
        load_demo(c)
    c.close()
    return app.test_client()


def manifest_state(conn, sheet, version):
    row = conn.execute(
        """
        SELECT ms.state, ms.available_tiles, ms.missing_tiles
        FROM manifests m JOIN sheets s ON s.id = m.sheet_id
        JOIN manifest_status ms ON ms.manifest_id = m.id
        WHERE s.code = ? AND m.version = ?
        """,
        (sheet, version),
    ).fetchone()
    return row["state"], row["available_tiles"], row["missing_tiles"]


def lib_id(conn, code):
    return conn.execute("SELECT id FROM libraries WHERE code = ?", (code,)).fetchone()["id"]


def test_shared_tile_used_by_two_sheets(conn):
    # H48-1-003 edition 2 is listed by both H-48-1 2024A and H-48-2 (by
    # 2023A and 2024A), i.e. two distinct sheets share the same tile.
    rows = conn.execute(
        """
        SELECT COUNT(DISTINCT s.id)
        FROM manifest_tiles mt
        JOIN tiles t ON t.id = mt.tile_id
        JOIN manifests m ON m.id = mt.manifest_id
        JOIN sheets s ON s.id = m.sheet_id
        WHERE t.tile_code = 'H48-1-003' AND t.edition = '2'
        """
    ).fetchone()
    assert rows[0] == 2
    assert manifest_state(conn, "H-48-2", "2023A")[0] == "ready"


def test_exact_edition_required(conn):
    # 2022A needs edition 1, which only lives in disabled BK-02, even though
    # edition 2 exists in an enabled library.
    state, _, missing = manifest_state(conn, "H-48-1", "2022A")
    assert state == "missing"
    assert missing == 4
    reasons = {
        r["reason"]
        for r in conn.execute(
            """
            SELECT mp.reason FROM missing_pieces mp
            JOIN manifests m ON m.id = mp.manifest_id
            JOIN sheets s ON s.id = m.sheet_id
            WHERE s.code = 'H-48-1' AND m.version = '2022A'
            """
        )
    }
    assert reasons == {"library_disabled"}


def test_disable_library_only_touches_affected(conn):
    before_rev = manifest_state(conn, "H-49-1", "2023A")
    untouched_manifest_status_rev = conn.execute(
        """
        SELECT ms.checked_rev FROM manifest_status ms
        JOIN manifests m ON m.id = ms.manifest_id
        JOIN sheets s ON s.id = m.sheet_id
        WHERE s.code = 'H-49-1'
        """
    ).fetchone()[0]
    untouched_tile_rev = conn.execute(
        """
        SELECT ts.checked_rev FROM tile_status ts JOIN tiles t ON t.id = ts.tile_id
        WHERE t.tile_code = 'H49-1-001'
        """
    ).fetchone()[0]

    with db.transaction(conn):
        result = imports.set_library_status(conn, lib_id(conn, "BK-01"), "disabled")

    # Scoped: only BK-01's 5 tiles and the 3 manifests referencing them.
    assert result.details["tile_count"] == 5
    assert result.details["manifest_count"] == 3
    assert result.details["scope"] == "library"

    # Unaffected sheet keeps its state *and* its checked_rev (not recomputed).
    assert manifest_state(conn, "H-49-1", "2023A") == before_rev
    after = conn.execute(
        """
        SELECT ms.checked_rev FROM manifest_status ms
        JOIN manifests m ON m.id = ms.manifest_id
        JOIN sheets s ON s.id = m.sheet_id
        WHERE s.code = 'H-49-1'
        """
    ).fetchone()[0]
    assert after == untouched_manifest_status_rev
    after_tile = conn.execute(
        """
        SELECT ts.checked_rev FROM tile_status ts JOIN tiles t ON t.id = ts.tile_id
        WHERE t.tile_code = 'H49-1-001'
        """
    ).fetchone()[0]
    assert after_tile == untouched_tile_rev

    # Affected sheets now miss tiles that only BK-01 supplied.
    assert manifest_state(conn, "H-48-1", "2024A")[0] == "missing"


def test_restore_library_brings_back_availability(conn):
    with db.transaction(conn):
        imports.set_library_status(conn, lib_id(conn, "BK-02"), "enabled")
    assert manifest_state(conn, "H-48-1", "2022A")[0] == "ready"
    # H-48-2 2024A still has H48-2-003 with no copy at all.
    assert manifest_state(conn, "H-48-2", "2024A") == ("missing", 3, 1)


def test_failed_status_change_keeps_previous_results(conn):
    before = manifest_state(conn, "H-48-1", "2024A")
    orig = status.recompute

    def boom(*a, **kw):
        raise RuntimeError("simulated failure")

    status.recompute = boom
    try:
        with pytest.raises(RuntimeError):
            with db.transaction(conn):
                imports.set_library_status(conn, lib_id(conn, "BK-01"), "disabled")
    finally:
        status.recompute = orig

    # Status flip rolled back together with the derived rows.
    st = conn.execute("SELECT status FROM libraries WHERE code = 'BK-01'").fetchone()[0]
    assert st == "enabled"
    assert manifest_state(conn, "H-48-1", "2024A") == before


def test_bad_import_rolls_back_everything(conn):
    before_manifests = conn.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
    before_tiles = conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]

    bad = {
        "sheet": {"code": "H-48-1", "name": "x"},
        "version": "2099Z",
        "tiles": [{"code": "H48-1-001", "edition": "2"}],  # valid so far
    }
    # Force a failure after the sheet/version/tile writes by dropping the
    # status table the recompute needs.
    conn.execute("ALTER TABLE tile_status RENAME TO tile_status_backup")
    try:
        with pytest.raises(Exception):
            with db.transaction(conn):
                imports.import_manifest(conn, bad)
    finally:
        conn.execute("ALTER TABLE tile_status_backup RENAME TO tile_status")

    assert conn.execute("SELECT COUNT(*) FROM manifests").fetchone()[0] == before_manifests
    assert conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0] == before_tiles


def test_library_inventory_rejects_unregistered_tile(conn):
    payload = {
        "library": {"code": "BK-99", "name": "测试库"},
        "copies": [
            {"copy": "X1", "path": "/x", "tiles": [{"code": "NOPE", "edition": "1"}]}
        ],
    }
    with pytest.raises(imports.ImportError_):
        with db.transaction(conn):
            imports.import_library(conn, payload)
    assert conn.execute("SELECT COUNT(*) FROM libraries WHERE code='BK-99'").fetchone()[0] == 0


def test_reimport_library_removing_tile_updates_availability(conn):
    with open(os.path.join(DEMO, "libraries", "BK-01.json"), encoding="utf-8") as fh:
        payload = json.load(fh)
    # Remove H48-1-004 edition 2 from BK01-C02.
    for copy in payload["copies"]:
        if copy["copy"] == "BK01-C02":
            copy["tiles"] = [t for t in copy["tiles"] if t["code"] != "H48-1-004"]
    with db.transaction(conn):
        imports.import_library(conn, payload)
    state, avail, missing = manifest_state(conn, "H-48-1", "2024A")
    assert state == "missing" and missing == 1
    assert manifest_state(conn, "H-48-2", "2023A")[0] == "ready"  # unaffected


def test_plan_groups_copy_opens(conn):
    mid = conn.execute(
        """SELECT m.id FROM manifests m JOIN sheets s ON s.id=m.sheet_id
           WHERE s.code='H-48-1' AND m.version='2024A'"""
    ).fetchone()[0]
    plan = planner.build_plan(conn, mid)
    assert plan["feasible"] is True
    assert plan["copy_opens"] == 2
    extracts = [s for s in plan["steps"] if s["type"] == "extract"]
    assert [len(s["tiles"]) for s in extracts] == [2, 2]
    assert plan["steps"][-1]["type"] == "assemble"
    assert len(plan["steps"][-1]["tiles"]) == 4
    # every tile references an enabled library copy
    for t in plan["steps"][-1]["tiles"]:
        assert t["source_copy"].startswith("BK-01/")


def test_plan_blocks_when_missing(conn):
    mid = conn.execute(
        """SELECT m.id FROM manifests m JOIN sheets s ON s.id=m.sheet_id
           WHERE s.code='H-48-2' AND m.version='2024A'"""
    ).fetchone()[0]
    plan = planner.build_plan(conn, mid)
    assert plan["feasible"] is False
    assert {b["tile_code"] for b in plan["blocked"]} == {"H48-2-002", "H48-2-003"}


def test_web_pages_render(client):
    for path in ["/", "/sheets", "/missing", "/libraries", "/import"]:
        assert client.get(path).status_code == 200, path
    assert client.get("/plan/2").status_code == 200
    assert client.get("/api/plan/2").get_json()["feasible"] is True
    assert client.get("/sheets/9999").status_code == 404


def test_web_disable_and_restore_via_form(client):
    c = db.connect(client.application.config["DATABASE_PATH"])
    try:
        bid = lib_id(c, "BK-02")
    finally:
        c.close()
    r = client.post(f"/libraries/{bid}/status", data={"status": "enabled"})
    assert r.status_code == 302
    assert "恢复" in r.headers["Location"] or "%E6%81%A2%E5%A4%8D" in r.headers["Location"]
    page = client.get("/api/summary").get_json()
    assert page["missing"] == 1  # only H-48-2 2024A remains missing


def test_reimport_without_status_keeps_disabled_library_disabled(conn):
    with open(os.path.join(DEMO, "libraries", "BK-02.json"), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload["library"].pop("status")
    # BK-02 starts disabled in the demo fixtures.
    with db.transaction(conn):
        imports.import_library(conn, payload)
    st = conn.execute("SELECT status FROM libraries WHERE code='BK-02'").fetchone()[0]
    assert st == "disabled"
    assert manifest_state(conn, "H-48-1", "2022A")[0] == "missing"


def test_web_upload_manifest(client, tmp_path):
    import io

    payload = {
        "sheet": {"code": "H-50-1", "name": "新图幅", "scale": "1:10000"},
        "version": "2025A",
        "activate": True,
        "tiles": [{"code": "H50-1-001", "edition": "1"}],
    }
    data = {
        "file": (io.BytesIO(json.dumps(payload).encode("utf-8")), "new.json"),
    }
    resp = client.post("/import/manifest", data=data, content_type="multipart/form-data")
    assert resp.status_code == 302
    listing = client.get("/sheets").get_data(as_text=True)
    assert "H-50-1" in listing
    # Newly imported sheet has no copies -> missing, with a clear reason.
    assert "无实存副本" in client.get("/missing").get_data(as_text=True)


def test_web_upload_bad_json_is_rejected(client):
    import io

    data = {"file": (io.BytesIO(b"{not json"), "bad.json")}
    resp = client.post("/import/manifest", data=data, content_type="multipart/form-data")
    assert resp.status_code == 302
    assert "error" in resp.headers["Location"]


def test_scope_covers_exactly_referencing_manifests(conn):
    bid = lib_id(conn, "BK-02")
    tile_ids = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT ct.tile_id FROM copy_tiles ct JOIN copies c ON c.id=ct.copy_id "
            "WHERE c.library_id=?",
            (bid,),
        )
    }
    expected_manifests = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT manifest_id FROM manifest_tiles WHERE tile_id IN (%s)"
            % ",".join("?" * len(tile_ids)),
            sorted(tile_ids),
        )
    }
    other = {
        r[0]
        for r in conn.execute("SELECT id FROM manifests")
    } - expected_manifests
    other_before = {
        mid: conn.execute(
            "SELECT checked_at FROM manifest_status WHERE manifest_id=?", (mid,)
        ).fetchone()[0]
        for mid in other
    }
    with db.transaction(conn):
        imports.set_library_status(conn, bid, "enabled")
    assert expected_manifests  # sanity
    for mid, ts in other_before.items():
        now_ts = conn.execute(
            "SELECT checked_at FROM manifest_status WHERE manifest_id=?", (mid,)
        ).fetchone()[0]
        assert now_ts == ts, f"manifest {mid} should not have been recomputed"
