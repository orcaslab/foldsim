#!/usr/bin/env python3
"""elf_patch.py ELF OUT SECTION OFFSET HEX: a copy of ELF with HEX's bytes written at OFFSET of section SECTION
(tests of what foldsim-stacks refuses in malformed DWARF)."""
import struct
import sys

src, out, name, off, hexb = sys.argv[1:]
d = bytearray(open(src, "rb").read())
cls, e = d[4], "<" if d[5] == 1 else ">"
if cls == 1:
    shoff, shentsize, shnum, shstrndx = struct.unpack_from(e + "I", d, 32)[0], *struct.unpack_from(e + "HHH", d, 46)
    fmt = e + "IIIIII"
else:
    shoff, shentsize, shnum, shstrndx = struct.unpack_from(e + "Q", d, 40)[0], *struct.unpack_from(e + "HHH", d, 58)
    fmt = e + "IIQQQQ"
secs = [struct.unpack_from(fmt, d, shoff + i * shentsize) for i in range(shnum)]
stroff = secs[shstrndx][4]
for nm, _, _, _, offset, size in secs:
    if d[stroff + nm:d.index(b"\0", stroff + nm)].decode() == name:
        b = bytes.fromhex(hexb)
        d[offset + int(off, 0):offset + int(off, 0) + len(b)] = b
        open(out, "wb").write(bytes(d))
        sys.exit(0)
sys.exit(f"{src}: no section {name}")
