"""Framework pin — the ONE place that says which NMSpy build this extractor was
verified against.

NMSpy's package version IS the No Man's Sky build id (187080.0 == the Steam
build of 2026-11-26; 183877.0 was 2026-10-29; 181442.0 was 2026-10-05; 178994.0
was Cosmos 7.01). The generated structs inside it
(nmspy.data.exported_types)
are only correct for that build, and since 2.1.0 every struct read in this mod
goes through those generated classes — there are no hand-maintained offsets
left to "fix" after a game update. So correctness == "installed nmspy matches
the game", and the pin below is how we make a mismatch LOUD instead of silent:

  * launcher.py upgrades the embedded Python to exactly this pin before the
    game starts (the mod2 patch zip carries this file, so bumping the pin in a
    release is enough to roll the framework to every player);
  * haven_extractor2.py refuses to stage captures while the installed version
    differs from the pin (readiness gate + upload hold);
  * build_release.py refuses to build a Full zip whose embedded Python carries a
    different nmspy than the pin.

  * 2.3.2: the pin alone was not enough. "installed nmspy == pin" says nothing
    about the game that is actually running: build 186923 (2026-11-25) moved the
    player-state block while every install still matched the 183877 pin, the
    gate said Ready, and the galaxy read returned another field for two weeks.
    So the RUNNING NMS.exe's build is now checked against VERIFIED_GAME_BUILDS
    below, and an unlisted build holds uploads exactly like a framework mismatch.

Bumping after a game patch: wait for monkeyman192's matching nmspy release
(https://pypi.org/project/nmspy/), set NMSPY_PIN to it, add the game build to
VERIFIED_GAME_BUILDS, run the smoke tests against a real capture, release.
"""

NMSPY_PIN = "187080.0"   # 2.3.2: the Steam build of 2026-11-26 (NMS.exe FileVersion 187080)
PYMHF_PIN = "0.2.5"      # nmspy 187080.0 requires pymhf==0.2.5

PINS = {"nmspy": NMSPY_PIN, "pymhf": PYMHF_PIN}

# NMS.exe builds (its FileVersion string) this release is verified to read
# correctly with NMSPY_PIN. A build is listed only when every struct this mod
# reads has the pinned layout on it:
#   186923  2026-11-25  nmspy 186923 -> 187080 changed nothing this mod reads
#   187080  2026-11-26  the pin itself
#   187408  2026-12-02  no nmspy release yet; the four hooked functions were
#                       compared instruction by instruction against 186923
#                       (same code, same struct displacements)
VERIFIED_GAME_BUILDS = ("186923", "187080", "187408")


def installed_version(dist_name: str):
    """Version string of an installed distribution, or None when absent."""
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover - py<3.8
        return None
    try:
        return version(dist_name)
    except PackageNotFoundError:
        return None
    except Exception:
        return None


def installed_versions() -> dict:
    return {name: installed_version(name) for name in PINS}


def framework_needs(installed: dict = None, pins: dict = None) -> list:
    """Return pip requirement strings for every pinned dist whose installed
    version differs from its pin (missing counts as different). Empty == OK."""
    installed = installed_versions() if installed is None else installed
    pins = PINS if pins is None else pins
    needs = []
    for name, pin in pins.items():
        if (installed.get(name) or "") != pin:
            needs.append(f"{name}=={pin}")
    return needs


def embedded_python_exe():
    """python.exe of the interpreter that owns the installed nmspy.

    Inside the game the mod runs in a Python injected into NMS.exe, so
    sys.executable is useless there; the embedded image is the folder that
    holds site-packages/nmspy (…/python/Lib/site-packages/nmspy -> …/python).
    Returns None when it cannot be located — callers must then refuse to run pip.
    """
    from pathlib import Path
    try:
        import nmspy
        site = Path(nmspy.__file__).resolve().parents[1]      # .../Lib/site-packages
    except Exception:
        return None
    root = site.parents[1]                                     # .../python  (or a venv root)
    # Only interpreters whose site-packages IS the one holding nmspy. Never fall
    # back to sys.prefix/base_prefix: under a venv that is the system Python, and
    # pip-installing the pin there would touch the wrong interpreter.
    for c in (root / "python.exe", root / "Scripts" / "python.exe"):
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def pip_upgrade_command(python_exe, needs) -> list:
    """The one pip invocation both the launcher and the in-game self-upgrade use.
    Both pins go in ONE transaction on purpose: nmspy 169922 + pymhf 0.2.4 is a
    broken pairing, so a half-applied upgrade must never be possible."""
    return [str(python_exe), "-m", "pip", "install", "--upgrade", "--no-input",
            "--disable-pip-version-check", "--no-warn-script-location", *list(needs)]


def framework_status() -> tuple:
    """(ok, detail) — detail is a flat dict suitable for state.deps_detail."""
    installed = installed_versions()
    needs = framework_needs(installed)
    detail = {
        "nmspy": installed.get("nmspy"),
        "nmspy_pin": NMSPY_PIN,
        "pymhf": installed.get("pymhf"),
        "pymhf_pin": PYMHF_PIN,
        "framework_ok": not needs,
        "framework_needs": needs,
    }
    return (not needs, detail)


# ---- 2.3.2: which game build is actually running ---------------------------

def exe_file_version(path) -> str:
    """The FileVersion STRING of a Windows executable ('187408'), or '' when it
    cannot be read. The string table is read on purpose: the fixed-info numbers
    are 16-bit words, and NMS build ids passed 65535 long ago (186923 shows up
    there as 55851)."""
    try:
        import ctypes
        from ctypes import wintypes
        ver = ctypes.WinDLL("version", use_last_error=True)
        ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        ver.GetFileVersionInfoW.restype = wintypes.BOOL
        ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
        ver.VerQueryValueW.restype = wintypes.BOOL
        path = str(path)
        handle = wintypes.DWORD(0)
        size = ver.GetFileVersionInfoSizeW(path, ctypes.byref(handle))
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        length = wintypes.UINT(0)
        if not ver.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(ptr),
                                  ctypes.byref(length)) or length.value < 4:
            return ""
        lang, codepage = (ctypes.c_ushort * 2).from_address(ptr.value)
        key = f"\\StringFileInfo\\{lang:04x}{codepage:04x}\\FileVersion"
        if not ver.VerQueryValueW(buf, key, ctypes.byref(ptr), ctypes.byref(length)) or not length.value:
            return ""
        return ctypes.wstring_at(ptr.value, length.value).strip("\x00").strip()
    except Exception:
        return ""


def host_exe_path() -> str:
    """Full path of the executable this Python is running inside ('' on failure).
    Inside the game that is NMS.exe; under a test it is python.exe."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
        k32.GetModuleFileNameW.restype = wintypes.DWORD
        buf = ctypes.create_unicode_buffer(32768)
        n = k32.GetModuleFileNameW(None, buf, len(buf))
        return buf.value if n else ""
    except Exception:
        return ""


def running_game_build(exe_path: str = None) -> str:
    """Build id of the running game ('187408'), or '' when this process is not
    NMS.exe or the version cannot be read."""
    path = host_exe_path() if exe_path is None else str(exe_path)
    if not path or not path.replace("/", "\\").lower().endswith("\\nms.exe"):
        return ""
    return exe_file_version(path)


def game_build_status(build: str = None, verified=None) -> tuple:
    """(ok, detail) for the running game build.

    ok is False ONLY for a build that was read and is not in the verified list.
    An unreadable build ('' - not inside the game, or Windows would not say)
    cannot be disproved, so it does not hold uploads; detail says so."""
    build = running_game_build() if build is None else str(build or "")
    verified = VERIFIED_GAME_BUILDS if verified is None else tuple(verified)
    known = bool(build)
    ok = (not known) or (build in verified)
    return ok, {
        "game_build": build or None,
        "game_build_ok": ok,
        "game_build_known": known,
        "game_builds_verified": list(verified),
    }
