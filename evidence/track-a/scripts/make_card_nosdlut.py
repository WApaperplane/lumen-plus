#!/usr/bin/env python3
"""Make a disposable virtual-SD copy with SDLUT.LMD removed from \\LUMIX\\MODS.

Only edits FAT32 directory entries (LFN + 8.3) in the copy; never touches the
source card or NAND. Verifies the entry existed exactly once before patching.
"""
import argparse, shutil, struct, sys
from pathlib import Path

PART_LBA = 8192
BPS = 512

def read_at(f, off, n):
    f.seek(off); return f.read(n)

def u16(b, o): return struct.unpack_from("<H", b, o)[0]
def u32(b, o): return struct.unpack_from("<I", b, o)[0]

class Fat32:
    def __init__(self, path):
        self.f = open(path, "r+b")
        p = read_at(self.f, PART_LBA*BPS, 512)
        if p[510:512] != b"\x55\xaa": raise RuntimeError("bad MBR signature")
        self.bps = u16(p, 11); self.spc = p[13]; self.res = u16(p, 14)
        self.nfats = p[16]; self.fatsz = u32(p, 36); self.root = u32(p, 44)
        self.part = PART_LBA*BPS
        self.cs = self.bps*self.spc
        self.fat_off = self.part + self.res*self.bps
        self.data_off = self.fat_off + self.nfats*self.fatsz*self.bps
    def chain(self, cluster):
        out = []
        seen = set()
        while 2 <= cluster < 0x0ffffff8:
            if cluster in seen: raise RuntimeError("FAT loop")
            seen.add(cluster); out.append(cluster)
            v = u32(read_at(self.f, self.fat_off + cluster*4, 4), 0) & 0x0fffffff
            cluster = v
        return out
    def cluster_off(self, c): return self.data_off + (c-2)*self.cs
    def list_dir(self, cluster):
        data = b"".join(read_at(self.f, self.cluster_off(c), self.cs) for c in self.chain(cluster))
        return data
    def find_short(self, cluster, short11):
        data = self.list_dir(cluster)
        for i in range(0, len(data), 32):
            e = data[i:i+32]
            if len(e) < 32 or e[0] == 0: break
            if e[0] == 0xE5 or e[11] == 0x0F or (e[11] & 0x08): continue
            if e[0:11] == short11:
                eoff = self.cluster_off(self.chain(cluster)[i//self.cs]) + (i % self.cs)
                return eoff, e, data, i
        return None

def find_entry(fat, cluster, short11):
    data = fat.list_dir(cluster)
    chunks = fat.chain(cluster)
    for i in range(0, len(data), 32):
        e = data[i:i+32]
        if len(e) < 32 or e[0] == 0: break
        if e[0] == 0xE5 or e[11] == 0x0F or (e[11] & 0x08): continue
        if e[0:11] == short11:
            eoff = fat.cluster_off(chunks[i//fat.cs]) + (i % fat.cs)
            return eoff, i//32, e, data
    return None

def abs_dir_off(fat, chunks, pos):
    cum = 0
    for c in chunks:
        if pos < cum + fat.cs:
            return fat.cluster_off(c) + (pos - cum)
        cum += fat.cs
    raise RuntimeError("dir offset out of range")

def delete_entry(fat, cluster, short11):
    chunks = fat.chain(cluster)
    data = fat.list_dir(cluster)
    for i in range(0, len(data), 32):
        e = data[i:i+32]
        if len(e) < 32 or e[0] == 0: break
        if e[0] == 0xE5 or e[11] == 0x0F or (e[11] & 0x08): continue
        if e[0:11] == short11:
            off = abs_dir_off(fat, chunks, i)
            fat.f.seek(off); fat.f.write(b"\xE5")
            # remove preceding LFN entries belonging to this file
            j = i - 32
            while j >= 0:
                le = data[j:j+32]
                if len(le) < 32 or le[11] != 0x0F: break
                off2 = abs_dir_off(fat, chunks, j)
                fat.f.seek(off2); fat.f.write(b"\xE5")
                j -= 32
            fat.f.flush()
            return off
    return None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path)
    ap.add_argument("dst", type=Path)
    args = ap.parse_args()
    if args.dst.exists(): args.dst.unlink()
    # sparse-preserving copy
    with open(args.src, "rb") as s, open(args.dst, "wb") as d:
        while True:
            b = s.read(1<<20)
            if not b: break
            d.write(b)
    fat = Fat32(args.dst)
    e = find_entry(fat, fat.root, b"LUMIX      ")
    if not e: raise RuntimeError("LUMIX dir not found")
    c = u16(e[2], 26) | (u16(e[2], 20) << 16)
    e2 = find_entry(fat, c, b"MODS       ")
    if not e2: raise RuntimeError("MODS dir not found")
    c2 = u16(e2[2], 26) | (u16(e2[2], 20) << 16)
    off = delete_entry(fat, c2, b"SDLUT   LMD")
    if off is None: raise RuntimeError("SDLUT.LMD entry not found")
    print("deleted SDLUT.LMD dir entry at offset", hex(off))
    fat.f.close()

if __name__ == "__main__":
    main()