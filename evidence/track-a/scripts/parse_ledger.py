#!/usr/bin/env python3
"""Parse Core ledger (DKLG) snapshot from a QMP pmemsave dump."""
import argparse, json, struct, sys
from pathlib import Path

MAXP = 16
REC_OFF = 48 + 256
REC_SIZE = 48


def parse(path: Path):
    b = path.read_bytes()
    if len(b) < REC_OFF + MAXP * REC_SIZE:
        raise ValueError("ledger dump too small")
    magic, ver, list_found, listed, loaded, failed, kvs, kvg, kvf, kvp, rb, bk = struct.unpack_from("<12I", b, 0)
    log = b[48:48 + 256].split(b"\0", 1)[0].decode("latin1", "replace")
    records = []
    for i in range(MAXP):
        off = REC_OFF + i * REC_SIZE
        name = b[off:off + 16].split(b"\0", 1)[0].decode("latin1", "replace")
        load_va, = struct.unpack_from("<Q", b, off + 16)
        code_size, crc = struct.unpack_from("<II", b, off + 24)
        init_rc, = struct.unpack_from("<i", b, off + 32)
        status = b[off + 36]
        patches, = struct.unpack_from("<I", b, off + 40)
        if not name and load_va == 0 and status == 0:
            continue
        records.append(dict(index=i, name=name, load_va=hex(load_va), code_size=code_size,
                            crc32=hex(crc), init_rc=init_rc, status=status,
                            patches_applied=patches))
    out = dict(magic=hex(magic), core_ver=ver, list_found=list_found, listed_count=listed,
               loaded_count=loaded, failed_count=failed, kv_active_slot=kvs,
               kv_generation=kvg, kv_flush_count=kvf, rollback_used=rb, backup_used=bk,
               log=log, records=records)
    # ABI v4+ heap summary follows records: 4 u64 then 2 u32
    heap_off = REC_OFF + MAXP * REC_SIZE
    if len(b) >= heap_off + 8 * 4 + 4 * 2:
        slab_va, slab_pa, slab_sz, used = struct.unpack_from("<4Q", b, heap_off)
        ab, reused = struct.unpack_from("<2I", b, heap_off + 32)
        out["heap"] = dict(slab_va=hex(slab_va), slab_pa=hex(slab_pa), slab_size=slab_sz,
                           used_bytes=used, active_blocks=ab, reused_count=reused)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger", type=Path)
    a = ap.parse_args()
    print(json.dumps(parse(a.ledger), indent=2))