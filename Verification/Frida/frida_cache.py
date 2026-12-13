"""Process-private short XDG_CACHE_HOME for pinned Frida 17.27.5 on macOS.

Frida's Darwin helper copies details->dylib_path with strcpy into the fixed
256-byte buffer FridaAgentContext.dylib_path_storage[256]. Long inherited
bridge XDG_CACHE_HOME roots overflow that buffer before any target script loads.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile
import time

FRIDA_DYLIB_PATH_STORAGE_BYTES = 256
# Worst-case path appended by Frida under XDG_CACHE_HOME:
#   /frida/frida-<32-hex-chars>/frida-agent.dylib  (57 ASCII bytes)
FRIDA_AGENT_SUFFIX = "/frida/frida-" + ("0" * 32) + "/frida-agent.dylib"


def utf8_bytes(value):
    return len(value.encode("utf-8")) if value is not None else None


def projected_dylib_path_bytes(cache_dir):
    text = str(cache_dir).rstrip("/")
    raw_len = utf8_bytes(text + FRIDA_AGENT_SUFFIX)
    real_len = utf8_bytes(os.path.realpath(text or "/").rstrip("/") + FRIDA_AGENT_SUFFIX)
    return max(raw_len, real_len)


def validate_short_cache(cache_dir):
    projected = projected_dylib_path_bytes(cache_dir)
    if projected >= FRIDA_DYLIB_PATH_STORAGE_BYTES:
        raise ValueError(
            f"Projected Frida dylib path ({projected} bytes) does not fit under "
            f"FridaAgentContext.dylib_path_storage[{FRIDA_DYLIB_PATH_STORAGE_BYTES}]"
        )
    return projected


def record_inherited_cache(env=None):
    source = os.environ if env is None else env
    inherited = source.get("XDG_CACHE_HOME")
    return {
        "inheritedXdgCacheHome": inherited,
        "inheritedXdgCacheHomeBytes": utf8_bytes(inherited),
        "inheritedProjectedDylibBytes": projected_dylib_path_bytes(inherited) if inherited else None,
        "fridaDylibPathStorageLimitBytes": FRIDA_DYLIB_PATH_STORAGE_BYTES,
    }


def inspect_extracted_cache(cache_dir):
    root = Path(cache_dir)
    files = []
    if root.exists():
        for entry in sorted(root.rglob("*"), key=lambda item: str(item)):
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            path_str = str(entry)
            real_str = os.path.realpath(path_str)
            files.append({
                "path": path_str,
                "pathBytes": utf8_bytes(path_str),
                "realpath": real_str,
                "realpathBytes": utf8_bytes(real_str),
            })
    dylibs = [item for item in files if item["path"].endswith(".dylib")]
    return {
        "files": files,
        "dylibPaths": [item["path"] for item in dylibs],
        "dylibRealpaths": [item["realpath"] for item in dylibs],
        "extractedDylibPath": dylibs[0]["path"] if dylibs else None,
        "extractedDylibPathBytes": dylibs[0]["pathBytes"] if dylibs else None,
        "extractedDylibRealpath": dylibs[0]["realpath"] if dylibs else None,
        "extractedDylibRealpathBytes": dylibs[0]["realpathBytes"] if dylibs else None,
        "maxExtractedPathBytes": max((item["pathBytes"] for item in files), default=0),
        "maxExtractedRealpathBytes": max((item["realpathBytes"] for item in files), default=0),
        "withinFrida256ByteLimit": all(
            item["pathBytes"] < FRIDA_DYLIB_PATH_STORAGE_BYTES
            and item["realpathBytes"] < FRIDA_DYLIB_PATH_STORAGE_BYTES
            for item in files
        ),
    }


def _remove_tree(path):
    for attempt in range(3):
        if not Path(path).exists():
            return True
        try:
            shutil.rmtree(path)
            return not Path(path).exists()
        except FileNotFoundError:
            return not Path(path).exists()
        except OSError:
            if attempt == 2:
                return not Path(path).exists()
            time.sleep(0.05)
    return not Path(path).exists()


@contextmanager
def short_frida_cache(base_dir="/tmp", prefix="ew-frida-"):
    """Create a private 0700 short XDG_CACHE_HOME and restore/clean on exit."""
    inherited_info = record_inherited_cache()
    previous = os.environ.get("XDG_CACHE_HOME")
    cache_dir = tempfile.mkdtemp(prefix=prefix, dir=str(base_dir))
    try:
        projected = validate_short_cache(cache_dir)
    except Exception:
        _remove_tree(cache_dir)
        raise
    real_cache = os.path.realpath(cache_dir)
    info = {
        **inherited_info,
        "shortRuntimeCache": cache_dir,
        "shortRuntimeCacheBytes": utf8_bytes(cache_dir),
        "shortRuntimeCacheRealpath": real_cache,
        "shortRuntimeCacheRealpathBytes": utf8_bytes(real_cache),
        "shortProjectedDylibBytes": projected,
        "runtimeCacheRemoved": False,
    }
    os.environ["XDG_CACHE_HOME"] = cache_dir
    try:
        yield info
    finally:
        if previous is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = previous
        info["runtimeCacheRemoved"] = _remove_tree(cache_dir)
