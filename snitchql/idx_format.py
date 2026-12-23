"""SnitchQL — DBISAM .idx format decoder (compressed leaf entries).

Clean-room reverse of the DBISAM v4 .idx on-disk format, produced by
decompiling dbsys.exe (engine statically linked) with Ghidra via the REA
toolchain on 2026-12-22, then verified entry-by-entry against real tables
(TillHist: 465,688 rows; PLUCODE leaf block 905 decoded 256/256 with every
(key, recno) matching the .dat ground truth; 341 PLU leaf blocks
self-verified across the file).

THE key fact (this is what the 2026-08 "proprietary wall" analysis missed):
the recno stored in every leaf entry is the RECORD ID kept at .dat row
offset +5 (uint32 LE) — NOT the physical row position and NOT the AUTO
column. They diverge after any delete/insert.

Format summary (full writeup: ~/Documents/Hermes/dbsys-reverse-engineering/FINDINGS.md):

  * Blocks start at 512-byte-aligned file offsets and are VARIABLE length
    (compSize from the block header); a 4096-byte I/O page holds up to 8.
  * Block header = 13 bytes:
      [type:1][numKeys:2][leftPtr:4][rightPtr:4][compSize:2]
  * Leaf blocks (type 0x02 in the verified file) hold compressed entries:
      key buffer (keysize) = [keypart bytes][recid:4 BIG-ENDIAN = recno|0x80000000]
      n = keysize - dup - trail
      n >= 4 : [dup][trail][suffix: n-4][recid:4][recno:4 LE]
      n <  4 : [dup][trail][recid-tail: n][recno:4 LE]     (duplicate keys)
    dup/trail count leading/trailing bytes shared with the PREVIOUS entry's
    key (chains across blocks in key order).
  * Uncompressed (comp=0) leaf entries are the in-memory layout:
      [key: keysize][recno:4][keycount:4][dup:1][trail:1]  (stride keysize+10)
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

BLOCK_UNIT = 512          # .idx block addressing granularity
BLOCK_HEADER = 13          # type(1) numKeys(2) left(4) right(4) compSize(2)
MAX_BLOCK = 4096           # blocks never span beyond the I/O page size
RECNO_AT = 5               # .dat row offset of the record ID (uint32 LE)
DELETED_AT = 0             # .dat row offset of the deleted flag


# --------------------------------------------------------------------------
# Index definitions (768-byte TIndexDefinition records at file offset 512)
# --------------------------------------------------------------------------

@dataclass
class IndexDef:
    number: int            # 1-based
    name: str
    keysize: int
    unique: bool
    comp: int              # 0=none 1=dup 2=trail 3=both
    field_nums: List[int]  # 1-based .dat field numbers


def read_index_defs(idx_path) -> List[IndexDef]:
    """Parse the index definition table from a real .idx (base offset 512)."""
    data = Path(idx_path).read_bytes()
    defs: List[IndexDef] = []
    off = 512
    for i in range(8):
        if off + 260 > len(data):
            break
        namelen = data[off]
        if namelen > 60:
            namelen = 60
        name = data[off + 1:off + 1 + namelen].rstrip(b"\x00").decode("cp1252", "replace")
        keysize = struct.unpack_from("<H", data, off + 61)[0]
        unique = bool(data[off + 128])
        comp = data[off + 129]
        field_count = data[off + 130]
        flds = []
        for j in range(field_count):
            fn = struct.unpack_from("<H", data, off + 259 + 2 * j)[0]
            flds.append(fn)
        if keysize == 0:
            break
        defs.append(IndexDef(number=i + 1, name=name, keysize=keysize,
                             unique=unique, comp=comp, field_nums=flds))
        off += 768
    return defs


# --------------------------------------------------------------------------
# Blocks
# --------------------------------------------------------------------------

@dataclass
class Block:
    number: int            # 512-block number
    page_type: int
    num_keys: int
    left: int
    right: int
    comp_size: int
    raw: bytes
    start: int             # file offset


def read_block(data: bytes, block_no: int) -> Optional[Block]:
    """Read the block starting at the given 512-aligned block number."""
    start = block_no * BLOCK_UNIT
    if start + BLOCK_HEADER > len(data):
        return None
    raw = data[start:start + MAX_BLOCK]
    page_type = raw[0]
    num_keys = struct.unpack_from("<H", raw, 1)[0]
    left, right = struct.unpack_from("<II", raw, 3)
    comp_size = struct.unpack_from("<H", raw, 11)[0]
    if comp_size < BLOCK_HEADER or comp_size > MAX_BLOCK:
        return None
    return Block(block_no, page_type, num_keys, left, right,
                 comp_size, raw[:comp_size], start)


def iter_blocks(data: bytes) -> Iterator[Block]:
    """Yield every structurally-valid block (headers sit at 512-multiples)."""
    for bn in range(len(data) // BLOCK_UNIT):
        b = read_block(data, bn)
        if b is not None:
            yield b


# --------------------------------------------------------------------------
# Leaf entry decode (the verified rules)
# --------------------------------------------------------------------------

def decode_leaf_entries(blk: Block, keysize: int,
                        first_key: bytes = b"\x00" * 64,
                        strict: bool = False
                        ) -> Iterator[Tuple[bytes, int]]:
    """Yield (key_bytes, recno) from one compressed leaf block (comp=1/2/3).

    Rule (verified against TillHist.dat ground truth):
      n = keysize - dup - trail
      n >= 4: [dup][trail][suffix: n-4][recid:4 BE sign-norm][recno:4 LE]
      n <  4: [dup][trail][recid-tail: n][recno:4 LE]   (duplicate key)
    first_key: previous block's last key (compression chains across blocks);
    a blank key is fine whenever the block's first entry has dup=0 — recno
    always decodes regardless, only the key's shared bytes need the chain.

    strict=True stops at the first structurally-bad entry instead of
    silently truncating the tail.
    """
    prev = bytearray(first_key[:keysize].ljust(keysize, b"\x00"))
    raw = blk.raw
    off = BLOCK_HEADER
    for _ in range(blk.num_keys):
        if off + 2 > len(raw):
            if strict:
                return
            break
        dup = raw[off]
        trail = raw[off + 1]
        off += 2
        ndiff = keysize - dup - trail
        if ndiff < 0:
            if strict:
                return
            break
        if ndiff >= 4:
            suffix_len = ndiff - 4
            if off + suffix_len + 8 > len(raw):
                if strict:
                    return
                break
            suffix = raw[off:off + suffix_len]
            off += suffix_len
            recid = raw[off:off + 4]
            off += 4
            recno = struct.unpack_from("<I", raw, off)[0]
            off += 4
            key = bytearray(prev)
            key[dup:dup + suffix_len] = suffix
            key[dup + suffix_len:keysize - 4] = prev[dup + suffix_len:keysize - 4]
            key[keysize - 4:keysize] = recid
        else:
            if off + ndiff + 4 > len(raw):
                if strict:
                    return
                break
            tail = raw[off:off + ndiff]
            off += ndiff
            recno = struct.unpack_from("<I", raw, off)[0]
            off += 4
            key = bytearray(prev)
            key[keysize - ndiff:keysize] = tail
        prev = key
        yield bytes(key), recno


def decode_uncompressed_entries(blk: Block, keysize: int
                                ) -> Iterator[Tuple[bytes, int]]:
    """Yield (key_bytes, recno) from a comp=0 leaf block (fixed stride).

    Uncompressed on-disk entries keep the in-memory layout:
      [key: keysize][recno:4][keycount:4][dup:1][trail:1]  (keysize+10)
    """
    raw = blk.raw
    stride = keysize + 10
    off = BLOCK_HEADER
    for _ in range(blk.num_keys):
        if off + stride > len(raw):
            break
        key = raw[off:off + keysize]
        recno = struct.unpack_from("<I", raw, off + keysize)[0]
        off += stride
        yield key, recno


def key_recno(key: bytes) -> int:
    """Record ID carried in the key's last 4 bytes (BE, sign-normalized)."""
    return int.from_bytes(key[-4:], "big") ^ 0x80000000


def string_key_part(key: bytes) -> str:
    """Decode the text of a single-field string key: [tag][text][pad…][recid]."""
    part = key[:-4] if len(key) > 4 else key
    if part and part[0] == 0x01:
        part = part[1:]
    return part.rstrip(b"\x00").rstrip(b" ").decode("cp1252", "replace")


# --------------------------------------------------------------------------
# .dat record IDs (the ground-truth bridge)
# --------------------------------------------------------------------------

@dataclass
class DatIndex:
    """Record-ID map for a .dat: recid -> live row number (0-based in rows)."""
    recids: dict          # recid -> row index into the reader's rows list
    recid_deleted: dict   # recid -> deleted flag of the physical row
    nrows: int            # live rows


def build_dat_index(dat_path, table=None) -> DatIndex:
    """Map every record ID (row header +5) to its row in the reader's rows.

    Pairs a raw pass over the .dat (record IDs live in the row headers, not
    in the decoded field data) with the reader's live-row list: live
    physical rows, in order, correspond 1:1 with table.rows.
    """
    from snitchql.reader import read_table
    if table is None:
        table = read_table(str(dat_path), include_deleted=False)

    data = Path(dat_path).read_bytes()
    row_size = struct.unpack_from("<H", data, 0x2D)[0]
    total_fields = struct.unpack_from("<H", data, 0x2F)[0]
    data_offset = 0x200 + total_fields * 768
    header_rows = struct.unpack_from("<I", data, 0x29)[0]

    recids: dict = {}
    deleted: dict = {}
    live_seen = 0
    for i in range(header_rows):
        base = data_offset + i * row_size
        if base + RECNO_AT + 4 > len(data):
            break
        recid = struct.unpack_from("<I", data, base + RECNO_AT)[0]
        is_del = data[base + DELETED_AT] != 0
        deleted[recid] = is_del
        if not is_del:
            recids[recid] = live_seen
            live_seen += 1
    if live_seen != len(table.rows):
        raise ValueError(
            f".dat/reader mismatch: {live_seen} live physical rows vs "
            f"{len(table.rows)} reader rows")
    return DatIndex(recids=recids, recid_deleted=deleted, nrows=len(table.rows))
