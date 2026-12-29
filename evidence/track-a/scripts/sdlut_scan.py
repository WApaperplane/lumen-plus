#!/usr/bin/env python3
"""Parse Lumen heap metadata + slab dump to locate SDLUT g_st and active LUT layers."""
import argparse, hashlib, json, struct, sys
from pathlib import Path

LAYER_OFF = 67184
LAYER_SZ = 215704
RGB_OFF = 80
RGB_MAX = 33*33*33*6

def parse_meta(m: bytes):
    magic, ver, bcount, active, tallocs, tfrees, reused, r0 = struct.unpack_from("<8I", m, 0)
    smu_id, slab_pa, slab_va, slab_size, used, peak = struct.unpack_from("<6Q", m, 32)
    blocks = []
    for i in range(min(bcount, 512)):
        off, size, owner, state, rsv = struct.unpack_from("<QQIIQ", m, 208 + i*32)
        if state:
            blocks.append(dict(i=i, off=off, size=size, owner=owner, state=state))
    return dict(magic=hex(magic), ver=ver, bcount=bcount, active=active, tallocs=tallocs,
                tfrees=tfrees, reused=reused, smu_id=hex(smu_id), slab_pa=hex(slab_pa),
                slab_va=hex(slab_va), slab_size=slab_size, used=used, peak=peak, blocks=blocks)

def find_gst(slab: bytes):
    hits = []
    start = 0
    needle = b"\\LUTS\\\x00"
    while True:
        i = slab.find(needle, start)
        if i < 0: break
        off = i - 40
        if off >= 0 and off + 498592 <= len(slab):
            active, stopped, busy, gen, readers, changing, err, card = struct.unpack_from("<8I", slab, off)
            mounted, = struct.unpack_from("<Q", slab, off+32)
            dc, fc, cur_dir, cur_page, tlayer, style = struct.unpack_from("<6I", slab, off+56)
            if dc <= 32 and fc <= 1024 and cur_dir < max(dc,1) and cur_page < 100 and tlayer <= 1 and style <= 8:
                hits.append(off)
        start = i + 1
    return hits

def parse_gst(slab: bytes, off: int):
    active, stopped, busy, gen, readers, changing, err, card = struct.unpack_from("<8I", slab, off)
    mounted, = struct.unpack_from("<Q", slab, off+32)
    root = slab[off+40:off+56].split(b"\0",1)[0].decode("latin1")
    dc, fc, cur_dir, cur_page, tlayer, style = struct.unpack_from("<6I", slab, off+56)
    stock = list(slab[off+80:off+88]); live = list(slab[off+88:off+96])
    dirs = []
    for d in range(min(dc, 32)):
        b = off + 1648 + d*64
        name = slab[b:b+60].split(b"\0",1)[0].decode("latin1", "replace")
        first, count = struct.unpack_from("<HH", slab, b+60)
        dirs.append(dict(name=name, first=first, count=count))
    files = []
    for i in range(min(fc, 1024)):
        b = off + 3696 + i*62
        di, = struct.unpack_from("<H", slab, b)
        name = slab[b+2:b+62].split(b"\0",1)[0].decode("latin1", "replace")
        files.append(dict(dir_idx=di, name=name))
    layers = []
    for li in range(2):
        b = off + LAYER_OFF + li*LAYER_SZ
        valid, base_style, grid_n = struct.unpack_from("<BBH", slab, b)
        rgb_bytes, crc, fidx = struct.unpack_from("<III", slab, b+4)
        title = slab[b+16:b+80].decode("utf-16le", "replace").split("\0",1)[0]
        rgb = slab[b+RGB_OFF:b+RGB_OFF+min(rgb_bytes, RGB_MAX)]
        layers.append(dict(valid=valid, base_style=base_style, grid_n=grid_n, rgb_bytes=rgb_bytes,
                           crc32=hex(crc), file_idx=fidx,
                           file_name=(files[fidx]["name"] if 0 <= fidx < len(files) else None),
                           title=title, rgb_sha256=hashlib.sha256(rgb).hexdigest(),
                           rgb_first24=rgb[:24].hex(), rgb_nonzero=sum(1 for x in rgb if x)))
    return dict(active=active, stopped=stopped, busy=busy, generation=gen, readers=readers,
                changing=changing, error_code=err, card_slot=card, mounted=hex(mounted),
                root_prefix=root, dir_count=dc, file_count=fc, cur_dir=cur_dir, cur_page=cur_page,
                target_layer=tlayer, style_override=style, stock_sel=stock, live_sel=live,
                dirs=dirs, files=files, layers=layers)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta", type=Path, required=True)
    ap.add_argument("--slab", type=Path, required=True)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--gst-offset", type=lambda s: int(s,0))
    args = ap.parse_args()
    meta = parse_meta(args.meta.read_bytes())
    slab = args.slab.read_bytes()
    hits = [args.gst_offset] if args.gst_offset is not None else find_gst(slab)
    res = dict(meta=meta, gst_offsets=[hex(x) for x in hits], states=[])
    for off in hits:
        st = parse_gst(slab, off)
        st["slab_offset"] = hex(off)
        st["va"] = hex(int(meta["slab_va"], 0) + off)
        st["pa"] = hex(int(meta["slab_pa"], 0) + off)
        res["states"].append(st)
    txt = json.dumps(res, indent=2)
    if args.out: args.out.write_text(txt)
    print(txt)

if __name__ == "__main__":
    main()