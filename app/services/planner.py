"""Retrieval plan: how to open stored copies and reassemble a sheet.

For a manifest that is fully available, every tile has one or more enabled
library copies containing it.  We choose a small set of physical copies to
open (greedy set cover, deterministic tie-break by library code then copy
code), emit one "open copy / extract tiles" step per chosen copy, and a final
"assemble" step that places the extracted tiles back in manifest order.

Tiles are identified by tile code *and* edition: a sheet can only be
reassembled from the exact edition its manifest specifies.

Nothing here mutates the database.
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


def _source_key(src: dict) -> tuple[str, str]:
    return (src["library"], src["copy"])


def build_plan(conn: sqlite3.Connection, manifest_id: int) -> dict:
    manifest = conn.execute(
        """
        SELECT m.id, m.version, m.title, s.code AS sheet_code, s.name AS sheet_name,
               s.scale, ms.state, ms.available_tiles, ms.missing_tiles
        FROM manifests m
        JOIN sheets s ON s.id = m.sheet_id
        LEFT JOIN manifest_status ms ON ms.manifest_id = m.id
        WHERE m.id = ?
        """,
        (manifest_id,),
    ).fetchone()
    if manifest is None:
        raise LookupError("图幅版本不存在")

    tiles = conn.execute(
        """
        SELECT mt.seq, t.id AS tile_id, t.tile_code, t.edition, t.grid_row, t.grid_col,
               ts.available, ts.enabled_libraries, ts.disabled_libraries
        FROM manifest_tiles mt
        JOIN tiles t ON t.id = mt.tile_id
        LEFT JOIN tile_status ts ON ts.tile_id = mt.tile_id
        WHERE mt.manifest_id = ?
        ORDER BY mt.seq
        """,
        (manifest_id,),
    ).fetchall()

    plan = {
        "manifest_id": manifest_id,
        "sheet": manifest["sheet_code"],
        "sheet_name": manifest["sheet_name"],
        "scale": manifest["scale"],
        "version": manifest["version"],
        "title": manifest["title"],
        "state": manifest["state"],
        "available_tiles": manifest["available_tiles"],
        "missing_tiles": manifest["missing_tiles"],
        "total_tiles": len(tiles),
        "generated_at": utc_now(),
        "feasible": False,
        "blocked": [],
        "steps": [],
        "tiles": [],
        "copy_opens": 0,
    }

    # Map every tile to its selectable sources.
    tile_rows: list[dict] = []
    options: dict[int, list[dict]] = {}
    for row in tiles:
        sources = _load_sources(row["enabled_libraries"])
        disabled = _load_sources(row["disabled_libraries"])
        entry = {
            "seq": row["seq"],
            "tile_code": row["tile_code"],
            "edition": row["edition"],
            "row": row["grid_row"],
            "col": row["grid_col"],
            "source": None,
        }
        tile_rows.append(entry)
        if not row["available"] or not sources:
            plan["blocked"].append(
                {
                    "tile_code": row["tile_code"],
                    "edition": row["edition"],
                    "reason": "library_disabled" if disabled else "no_copy",
                    "disabled_sources": disabled,
                }
            )
            continue
        options[entry["seq"]] = sources

    if not plan["blocked"] and tile_rows:
        # Greedy set cover over distinct copies.  Each candidate copy is keyed
        # by (library, copy) and can supply a set of tile seqs.  Ties are
        # broken deterministically so repeated views show the same plan.
        remaining = {seq: sources for seq, sources in options.items()}
        chosen_copies: list[dict] = []
        while remaining:
            candidates: dict[tuple[str, str], dict] = {}
            for seq, sources in remaining.items():
                for src in sources:
                    key = _source_key(src)
                    cand = candidates.setdefault(
                        key, {"source": src, "seqs": set(), "first_seq": seq}
                    )
                    cand["seqs"].add(seq)
            # Prefer the copy that covers the most still-unassigned tiles;
            # then the smallest first seq (earlier in the sheet); then key.
            best = sorted(
                candidates.values(),
                key=lambda c: (-len(c["seqs"]), c["first_seq"], c["source"]["library"], c["source"]["copy"]),
            )[0]
            chosen_copies.append(best)
            for seq in best["seqs"]:
                remaining.pop(seq, None)

        chosen_copies.sort(key=lambda c: c["first_seq"])
        seq_to_step: dict[int, int] = {}
        for idx, group in enumerate(chosen_copies, start=1):
            group_tiles = sorted(group["seqs"])
            for seq in group_tiles:
                seq_to_step[seq] = idx
            plan["steps"].append(
                {
                    "type": "extract",
                    "step": idx,
                    "library": group["source"]["library"],
                    "library_name": group["source"]["library_name"],
                    "copy": group["source"]["copy"],
                    "path": group["source"]["path"],
                    "medium": group["source"]["medium"],
                    "tiles": [
                        {
                            "seq": seq,
                            "tile_code": tile_rows[seq - 1]["tile_code"],
                            "edition": tile_rows[seq - 1]["edition"],
                        }
                        for seq in group_tiles
                    ],
                }
            )

        for entry in tile_rows:
            if entry["seq"] in seq_to_step:
                step = chosen_copies[seq_to_step[entry["seq"]] - 1]
                entry["source"] = step["source"]

        plan["steps"].append(
            {
                "type": "assemble",
                "step": len(chosen_copies) + 1,
                "sheet": manifest["sheet_code"],
                "version": manifest["version"],
                "tiles": [
                    {
                        "seq": t["seq"],
                        "tile_code": t["tile_code"],
                        "edition": t["edition"],
                        "row": t["row"],
                        "col": t["col"],
                        "source_copy": (
                            f"{chosen_copies[seq_to_step[t['seq']] - 1]['source']['library']}"
                            f"/{chosen_copies[seq_to_step[t['seq']] - 1]['source']['copy']}"
                        ),
                    }
                    for t in tile_rows
                ],
                "note": "按 seq 顺序将瓦片拼回图幅；每片必须是清单指定版次，"
                "不得以其他版次代替。",
            }
        )
        plan["copy_opens"] = len(chosen_copies)
        plan["feasible"] = True

    plan["tiles"] = tile_rows
    return plan
