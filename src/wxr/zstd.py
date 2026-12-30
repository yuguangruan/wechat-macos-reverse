import ctypes
import ctypes.util

MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024


def _load_zstd():
    candidates = [
        ctypes.util.find_library("zstd"),
        "/opt/homebrew/lib/libzstd.1.dylib",
        "/usr/local/lib/libzstd.1.dylib",
        "/usr/lib/libzstd.1.dylib",
    ]
    last_err = None
    for cand in candidates:
        if not cand:
            continue
        try:
            return ctypes.CDLL(cand)
        except OSError as e:
            last_err = e
    raise OSError(f"libzstd not found: {last_err}")


_lib = _load_zstd()
_lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
_lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
_lib.ZSTD_decompress.restype = ctypes.c_size_t
_lib.ZSTD_decompress.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
_lib.ZSTD_isError.restype = ctypes.c_uint
_lib.ZSTD_isError.argtypes = [ctypes.c_size_t]


def decompress(b):
    if not b:
        return b""
    b = bytes(b)
    if not b.startswith(b"\x28\xb5\x2f\xfd"):
        return b
    sz = _lib.ZSTD_getFrameContentSize(b, len(b))
    if sz >= 2**63 or sz > MAX_DECOMPRESSED_BYTES:
        return b""
    out = ctypes.create_string_buffer(sz)
    n = _lib.ZSTD_decompress(out, sz, b, len(b))
    if _lib.ZSTD_isError(n):
        return b""
    return out.raw[:n]
