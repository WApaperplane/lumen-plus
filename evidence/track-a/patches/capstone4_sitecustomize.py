"""Local compatibility shim for Ubuntu Capstone 4.0.2.

The shared build_lmod.py already rejects all LSE mnemonics via
FORBIDDEN_PREFIXES and only needs the ARM64_GRP_LSE symbol for its group
intersection. Capstone 4 does not export that symbol, so provide an
unreachable sentinel group id without modifying shared source.
"""
try:
    import capstone.arm64_const as _c
    if not hasattr(_c, "ARM64_GRP_LSE"):
        _c.ARM64_GRP_LSE = 0x7FFFFFFF
except Exception:
    pass