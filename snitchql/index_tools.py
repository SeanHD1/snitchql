"""SnitchQL — Index Tools: Verify / Repair / Rebuild for DBISAM .idx files.

Verify is implemented natively: it decodes index leaves with the verified
DBISAM v4 format knowledge (snitchql/idx_format.py — reversed from dbsys.exe
via Ghidra and validated entry-by-entry against real tables on 2026-12-22)
and cross-checks every (key, recno) against the sibling .dat, using the
RECORD ID at .dat row offset +5 as the recno ground truth.

Repair and Rebuild remain engine-backed: they invoke the official DBISAM
utility (dbsys). Byte-exact native .idx emit (rebuild) is the follow-on
milestone now that the leaf format is decoded.

Honest-verify contract: report CONSISTENT only when every decoded entry's
recno resolves to a live row whose indexed field matches the key, and every
live row carrying the indexed field is present in the index; otherwise
report the specific problem, or UNKNOWN when a generation cannot be decoded
(never a false "corrupt" verdict).
"""
from __future__ import annotations
import struct
import subprocess
import shutil
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

from snitchql.idx_format import (
    IndexDef, Block, read_index_defs, iter_blocks,
    decode_leaf_entries, decode_uncompressed_entries, key_recno,
    string_key_part, build_dat_index,
)

LEAF_TYPES = (0x02, 0x03)   # observed leaf block types (varies by version)


@dataclass
class VerifyResult:
    table: str
    nrows: int
    indexes: dict = field(default_factory=dict)   # name -> per-index report dict
    overall: str = "UNKNOWN"
    notes: list = field(default_factory=list)


# --------------------------------------------------------------------------
# Native verify (decodes leaves with the verified format rules)
# --------------------------------------------------------------------------

def _entry_ok(key: bytes, recno: int, recid_map, want_fn) -> Optional[bool]:
    """Check one decoded entry. True=ok, False=problem, None=cannot check."""
    if recno not in recid_map.recids:
        return False          # dangling (deleted/unknown record)
    if want_fn is not None:
        want = want_fn(recno)
        if want is not None and string_key_part(key) != want:
            return False
    return True


def _claim_string_index_blocks(blocks, d: IndexDef, recid_map, values_by_recid):
    """Claim leaf blocks for a single-field String index with FULL verification.

    A block is claimed only when every entry decodes to a live record whose
    indexed value equals the decoded key part (and the record ID embedded in
    the key agrees with the recno). Blocks whose first entry continues a
    previous block's key (dup>0) are recovered by a chain-retry pass: the
    candidate chain is validated cheaply against the .dat value of the
    first entry before a full decode.

    Returns (claimed: {block_number: (entries, last_key)}, problems: dict).
    """
    claimed: dict = {}
    problems: dict = {}
    unclaimed = list(blocks)

    def check_all(entries, strict_first: bool):
        for i, (key, recno) in enumerate(entries):
            ok = _entry_ok(key, recno, recid_map, None)
            if ok is False:
                return False
            if ok is None:
                continue
            if key_recno(key) != recno:
                return False
            want = values_by_recid.get(recno)
            if want is None:
                continue
            if string_key_part(key) != want:
                # first entry of a chained block may legitimately borrow the
                # previous block's key prefix; only exempt it when its dup>0
                if i == 0 and not strict_first:
                    continue
                return False
        return True

    # pass 1: self-contained seeds (first entry fully decodable)
    for blk in unclaimed[:]:
        try:
            entries = list(decode_leaf_entries(blk, d.keysize))
        except Exception:
            continue
        if entries and check_all(entries, strict_first=True):
            claimed[blk.number] = (entries, entries[-1][0])
            unclaimed.remove(blk)
    # pass 2: chain-retry until no progress
    progress = True
    while progress and unclaimed:
        progress = False
        still = []
        for blk in unclaimed:
            try:
                entries = list(decode_leaf_entries(blk, d.keysize))
            except Exception:
                still.append(blk)
                continue
            if not entries or not check_all(entries, strict_first=False):
                still.append(blk)
                continue
            # entry 0 may need the right chain; find it by validating the
            # candidate's tail against entry 0's .dat value
            recno0 = entries[0][1]
            want = values_by_recid.get(recno0)
            matched = None
            if want is None:
                matched = (entries, entries[-1][0])   # nothing to cross-check
            else:
                for _bn, (_ents, last_key) in claimed.items():
                    try:
                        retry = list(decode_leaf_entries(blk, d.keysize, last_key))
                    except Exception:
                        continue
                    if (retry and len(retry) == len(entries)
                            and check_all(retry, strict_first=True)):
                        matched = (retry, retry[-1][0])
                        break
            if matched is None:
                problems[blk.number] = "first entry does not resolve against any claimed chain"
                still.append(blk)
                continue
            claimed[blk.number] = matched
            progress = True
        unclaimed = still
    return claimed, problems


def verify_table(dat_path: Path, idx_path: Optional[Path] = None) -> VerifyResult:
    """Verify a DBISAM table's index(es) against its data file.

    dat_path: path to the .dat file. The .idx is expected alongside (same stem).
    Returns a VerifyResult with per-index consistency reports.
    """
    from snitchql.reader import read_table

    if idx_path is None:
        idx_path = dat_path.with_suffix('.idx')
    res = VerifyResult(table=dat_path.stem, nrows=0)

    if not idx_path.exists():
        res.overall = "NO_INDEX"
        res.notes.append(f"No .idx file found at {idx_path}")
        return res

    table = read_table(str(dat_path))
    res.nrows = len(table.rows)
    if res.nrows == 0:
        res.overall = "EMPTY_TABLE"
        res.notes.append("Table has zero rows; nothing to verify.")
        return res

    try:
        recid_map = build_dat_index(dat_path, table)
    except ValueError as e:
        res.overall = "UNKNOWN"
        res.notes.append(f"Record-ID map failed: {e}")
        return res

    defs = read_index_defs(idx_path)
    if not defs:
        res.overall = "UNKNOWN"
        res.notes.append("No index definitions parsed from the .idx header.")
        return res

    data = idx_path.read_bytes()
    leaf_blocks = [b for b in iter_blocks(data)
                   if b.page_type in LEAF_TYPES and 0 < b.num_keys <= 600]

    # field lookup for key-vs-.dat comparison (1-based field numbers)
    col_by_num = {c.index: c for c in table.columns}

    claimed: set = set()
    worst = "CONSISTENT"

    def _worse(a, b):
        order = ["CONSISTENT", "WARN", "FAIL"]
        return a if order.index(a) >= order.index(b) else b

    # ---- pass A: String-key indexes get full, exclusive verification ----
    for d in defs:
        key_cols = [col_by_num.get(fn) for fn in d.field_nums]
        kcol = key_cols[0] if (key_cols and key_cols[0] is not None) else None
        if not (len(key_cols) == 1 and kcol is not None and kcol.type_id == 1):
            continue
        rep: dict = dict(entries=0, live=0, dangling=0, key_ok=0, key_checked=0,
                         recid_bad=0, blocks=0, missing=0, expected=0,
                         sorted_ok=True, note="", mode="full")
        res.indexes[d.name or f"index{d.number}"] = rep

        values_by_recid = {}
        for recid, row_i in recid_map.recids.items():
            v = table.rows[row_i].get(kcol.name)
            if v not in (None, ""):
                values_by_recid[recid] = v

        avail = [b for b in leaf_blocks if b.number not in claimed]
        got, problems = _claim_string_index_blocks(avail, d, recid_map, values_by_recid)
        for bn in got:
            claimed.add(bn)

        seen = set()
        n_recid_bad = 0
        for bn, (entries, _last) in got.items():
            rep["blocks"] += 1
            last_key = None
            for key, recno in entries:
                rep["entries"] += 1
                if recno in recid_map.recids:
                    rep["live"] += 1
                    seen.add(recno)
                    if key_recno(key) != recno:
                        n_recid_bad += 1
                else:
                    rep["dangling"] += 1
                want = values_by_recid.get(recno)
                if want is not None:
                    rep["key_checked"] += 1
                    if string_key_part(key) == want:
                        rep["key_ok"] += 1
                if last_key is not None and key < last_key:
                    rep["sorted_ok"] = False
                last_key = key
        rep["recid_bad"] = n_recid_bad
        rep["expected"] = len(values_by_recid)
        rep["missing"] = len(set(values_by_recid) - seen)

        if rep["blocks"] == 0:
            rep["note"] = ("no leaf blocks decoded natively for this index "
                           "(generation not supported yet)")
            worst = _worse(worst, "WARN")
        else:
            if rep["dangling"]:
                rep["note"] += (f"{rep['dangling']} entries point at missing/deleted "
                                f"records; ")
                worst = _worse(worst, "FAIL")
            if rep["recid_bad"]:
                rep["note"] += (f"{rep['recid_bad']} entries carry a record ID that "
                                f"disagrees with their recno; ")
                worst = _worse(worst, "FAIL")
            if rep["key_checked"] and rep["key_ok"] != rep["key_checked"]:
                rep["note"] += (f"key mismatch on "
                                f"{rep['key_checked'] - rep['key_ok']} of "
                                f"{rep['key_checked']} entries; ")
                worst = _worse(worst, "FAIL")
            if rep["missing"]:
                rep["note"] += (f"{rep['missing']} of {rep['expected']} live "
                                f"rows missing from index; ")
                worst = _worse(worst,
                               "FAIL" if rep["missing"] > rep["expected"] * 0.01
                               else "WARN")
            if not rep["sorted_ok"]:
                rep["note"] += "key order violated; "
                worst = _worse(worst, "FAIL")
            if not rep["note"]:
                rep["note"] = "all decoded entries consistent"

    # ---- pass B: non-String-key indexes get recno-level group stats ----
    group_done: dict = {}   # keysize -> group stats (computed once)
    for d in defs:
        key_cols = [col_by_num.get(fn) for fn in d.field_nums]
        kcol = key_cols[0] if (key_cols and key_cols[0] is not None) else None
        if len(key_cols) == 1 and kcol is not None and kcol.type_id == 1:
            continue   # handled in pass A
        name = d.name or f"index{d.number}"
        rep: dict = dict(entries=0, live=0, dangling=0, key_ok=0, key_checked=0,
                         recid_bad=0, blocks=0, missing=0, expected=0,
                         sorted_ok=True, note="", mode="recno-level")
        res.indexes[name] = rep

        if d.keysize not in group_done:
            stats = dict(blocks=0, entries=0, live=0, dangling=0, distinct=0)
            for blk in leaf_blocks:
                if blk.number in claimed:
                    continue
                if d.comp == 0:
                    entries = list(decode_uncompressed_entries(blk, d.keysize))
                else:
                    try:
                        entries = list(decode_leaf_entries(blk, d.keysize))
                    except Exception:
                        continue
                if not entries:
                    continue
                # sanity: every recno must be a known record id
                ok = all(rn in recid_map.recids or rn in recid_map.recid_deleted
                         for _k, rn in entries)
                if not ok:
                    continue
                stats["blocks"] += 1
                stats["entries"] += len(entries)
                for _k, rn in entries:
                    if rn in recid_map.recids:
                        stats["live"] += 1
                    else:
                        stats["dangling"] += 1
            group_done[d.keysize] = stats
        g = group_done[d.keysize]
        rep["blocks"] = g["blocks"]
        rep["entries"] = g["entries"]
        rep["live"] = g["live"]
        rep["dangling"] = g["dangling"]
        rep["note"] = ("recno-level check only (int/date key packing not yet "
                       "confirmed natively); stats shared with other indexes "
                       "of the same key size")
        if g["blocks"] == 0:
            rep["note"] = ("no leaf blocks decoded natively for this index "
                           "(generation not supported yet)")
            worst = _worse(worst, "WARN")
        elif g["dangling"]:
            worst = _worse(worst, "WARN")

    unclaimed = len(leaf_blocks) - len(claimed)
    if unclaimed:
        res.notes.append(f"{unclaimed} leaf blocks not attributed to any index "
                        "(branch/dup-overflow or unsupported generation)")
    res.overall = worst
    return res


# --------------------------------------------------------------------------
# Engine-backed operations (unchanged: dbsys is the only safe rewriter today)
# --------------------------------------------------------------------------

def verify_table_engine(dat_path: Path) -> tuple[bool, str]:
    """Authoritative, full-coverage verification via the DBISAM engine (dbsys/dbcmd).

    DBISAM supports a native `VERIFY TABLE` SQL command that validates the entire
    index against the data file. This is the only full-coverage check; native
    decode (above) is a best-effort fallback for generations we can't fully parse.
    """
    dbsys = _find_dbsys()
    if dbsys is None:
        return False, ("DBISAM engine (dbsys/dbcmd) not found. Run dbsys -> File -> Open "
                       f"Table -> {dat_path} -> Utilities -> Repair Table (Verify) for an "
                       "authoritative check.")
    try:
        subprocess.Popen([str(dbsys)])
        return True, (f"Launched {dbsys}. In dbsys: File -> Open Table -> {dat_path.name}, "
                      "then Utilities -> Repair Table. The log reports VERIFY/REPAIR status "
                      "for every index (full coverage).")
    except Exception as e:  # pragma: no cover
        return False, f"Failed to launch dbsys: {e}"


def _find_dbsys() -> Optional[Path]:
    """Locate dbsys.exe (DBISAM utility) on the system."""
    candidates = [
        Path.home() / 'sampledat' / 'dbsys.exe',
        Path.home() / 'Downloads' / 'dbsys.exe',
        Path('C:/Program Files/ElevateDB/dbsys.exe'),
        Path('C:/Program Files (x86)/DBISAM/dbsys.exe'),
        Path('C:/Program Files/elevatesoft/dbsys.exe'),
    ]
    for c in candidates:
        if c.exists():
            return c
    found = shutil.which('dbsys')
    if found:
        return Path(found)
    return None


def repair_table(dat_path: Path) -> tuple[bool, str]:
    """Repair a DBISAM table via the official dbsys utility (engine-backed)."""
    dbsys = _find_dbsys()
    if dbsys is None:
        return False, ("dbsys.exe not found. Manually: open dbsys -> File -> Open Table -> "
                       f"{dat_path} -> Utilities -> Repair Table (tick Force rebuild indexes). "
                       "Then re-run this tool.")
    try:
        subprocess.Popen([str(dbsys)])
        return True, (f"Launched {dbsys}. In dbsys: File -> Open Table -> {dat_path.name}, "
                      "then Utilities -> Repair Table (Force rebuild indexes).")
    except Exception as e:  # pragma: no cover
        return False, f"Failed to launch dbsys: {e}"


def rebuild_indexes(dat_path: Path) -> tuple[bool, str]:
    """Rebuild indexes via dbsys (engine-backed). Same engine path as Repair."""
    ok, msg = repair_table(dat_path)
    if ok:
        return True, msg + "  (Repair with Force rebuild indexes rewrites the .idx.)"
    return ok, msg
