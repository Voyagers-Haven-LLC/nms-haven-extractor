"""The galaxy resolver against the REAL generated cGcPlayerState layout (2.3.2).

Reproduces the build-186923 failure at the struct level: the game moved the
player-state block by 0x40 bytes, so a mod on the old layout read
mLocation.RealityIndex 0x40 bytes early - on mGameStartLocation1's
SolarSystemIndex, the save's start system. Here a real cGcPlayerState is laid
over a buffer, and the "stale" case maps the same struct 0x40 bytes early.

Run: py mod/tests/test_galaxy_resolve.py   (headless, no game)
"""
# pyMHF imports every .py one level under mod/ INSIDE THE GAME. This file is a
# script: everything lives in main() so importing it does nothing at all.


def main():
    import ctypes
    import logging
    import os
    import sys
    from pathlib import Path
    from types import SimpleNamespace as NS

    os.environ.setdefault("PYTEST_VERSION", "1")
    MOD = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(MOD))

    try:
        import nmspy
        from pymhf import Mod  # noqa: F401  (loads pyMHF before the generated types, as the mod does)
        import nmspy.data.types as nms
    except Exception as e:  # pragma: no cover - environment dependent
        print(f"SKIP: framework not importable here ({e.__class__.__name__}: {e})")
        raise SystemExit(0)

    from nmspy_pin import NMSPY_PIN  # noqa: E402
    if nmspy.__version__ != NMSPY_PIN:
        print(f"SKIP: nmspy {nmspy.__version__} here, pin is {NMSPY_PIN}")
        raise SystemExit(0)

    import resolve.resolve_mixin as rm  # noqa: E402

    logging.basicConfig(level=logging.CRITICAL)

    ok = True

    def check(label, cond):
        print(("PASS " if cond else "FAIL ") + label)
        return cond

    SHIFT = 0x40                        # what build 186923 added in front of mGameState
    size = ctypes.sizeof(nms.cGcPlayerState)
    buf = (ctypes.c_ubyte * (size + SHIFT))()
    base = ctypes.addressof(buf) + SHIFT
    live = nms.cGcPlayerState.from_address(base)             # the layout the game is using
    stale = nms.cGcPlayerState.from_address(base - SHIFT)    # the same struct read 0x40 early

    def set_addr(field, planet, ssi, x, y, z, galaxy):
        ga = field.GalacticAddress
        ga.PlanetIndex, ga.SolarSystemIndex = planet, ssi
        ga.VoxelX, ga.VoxelY, ga.VoxelZ = x, y, z
        field.RealityIndex = galaxy

    def ua(ssi, x, y, z, planet=0):
        return (x & 0xFFF) | ((z & 0xFFF) << 12) | ((y & 0xFF) << 24) | ((ssi & 0xFFF) << 40) | ((planet + 1) << 52)

    class Host(rm.ResolveMixin):
        _cached_sys_data_addr = 0

        def _safe_int(self, val, default=0):
            try:
                return int(val.value) if hasattr(val, "value") else int(val)
            except Exception:
                return default

        def _make_proc_names(self, glyph_code, galaxy_idx, system_idx, x, y, z):
            return (f"sys@{galaxy_idx}", f"region@{galaxy_idx}")

    def scene(player_state, ssi, x, y, z, geninput, sysdata):
        """A host whose cached solar system is (ssi, x, y, z) with the two scratch
        galaxy copies given; gameData.player_state is the struct view passed in."""
        rm.gameData = NS(player_state=player_state)
        h = Host()
        planet0 = NS(mPlanetGenerationInputData=NS(RealityIndex=geninput),
                     mPlanetDiscoveryData=NS(mUniverseAddress=ua(ssi, x, y, z)))
        h._cached_solar_system = NS(
            maPlanets=[planet0],
            mSolarSystemData=NS(PlanetGenerationInputs=[NS(RealityIndex=sysdata)]))
        return h

    # The save started in system 60 of some region; the player is now elsewhere.
    set_addr(live.mGameStartLocation1, 0, 60, 7, 3, -9, 0)

    # --- sanity: the stale view really reads the start system's index as the galaxy
    set_addr(live.mLocation, 0, 130, 0x46C, 0, -0x76C, 0)
    ok &= check("reproduced: the 0x40-early read returns the start-system index (60) as the galaxy",
                int(stale.mLocation.RealityIndex) == 60 and int(live.mLocation.RealityIndex) == 0)

    # --- Grippa: really in Euclid, every system uploaded as galaxy 60 (Leckandmeram)
    h = scene(stale, 130, 0x46C, 0, -0x76C, geninput=0, sysdata=0)
    c = h._get_coords_from_universe_address()
    ok &= check("stale layout, player in Euclid: NOT uploaded as galaxy 60",
                c is not None and c["galaxy_index"] != 60)
    ok &= check("...it is held as unknown (60 is unproven, and so is Euclid against a non-zero read)",
                c["galaxy_unknown"] and c["galaxy_index"] is None)

    # --- Richard: in Muhacksonto (15), purple system, the scratch copies do not agree
    set_addr(live.mGameStartLocation1, 0, 65, 7, 3, -9, 0)
    set_addr(live.mLocation, 0, 1045, 1493, -52, 1499, 15)
    for gen, sysd in ((15, 0), (0, 15), (0, 0)):
        h = scene(stale, 1045, 1493, -52, 1499, geninput=gen, sysdata=sysd)
        c = h._get_coords_from_universe_address()
        ok &= check(f"stale layout, purple system, copies ({gen},{sysd}): held as unknown, never galaxy 65",
                    c is not None and c["galaxy_unknown"] and c["galaxy_index"] is None and c["galaxy_name"] is None)
        ok &= check(f"...and the glyph is still captured ({c['glyph_code']})", c["glyph_code"] == "0415CC5DB5D5")
    h = scene(stale, 1045, 1493, -52, 1499, geninput=15, sysdata=15)
    ok &= check("stale layout, normal system: the two agreeing copies still win (15)",
                h._get_coords_from_universe_address()["galaxy_index"] == 15)

    # --- the correct layout: the location is proven by its own coordinates and decides
    for gen, sysd in ((15, 0), (0, 15), (0, 0), (15, 15)):
        h = scene(live, 1045, 1493, -52, 1499, geninput=gen, sysdata=sysd)
        c = h._get_coords_from_universe_address()
        ok &= check(f"correct layout, purple system, copies ({gen},{sysd}): Muhacksonto (15)",
                    c["galaxy_index"] == 15 and not c["galaxy_unknown"] and c["system_name"] == "sys@15")
    set_addr(live.mLocation, 0, 130, 0x46C, 0, -0x76C, 0)
    h = scene(live, 130, 0x46C, 0, -0x76C, geninput=9, sysdata=0)
    ok &= check("correct layout, proven location 0: Euclid even with a stale non-zero copy",
                h._get_coords_from_universe_address()["galaxy_index"] == 0)

    # --- location pointing at ANOTHER system (not yet updated, or a neighbour's capture)
    set_addr(live.mLocation, 0, 77, 1493, -52, 1499, 15)
    h = scene(live, 1045, 1493, -52, 1499, geninput=0, sysdata=0)
    c = h._get_coords_from_universe_address()
    ok &= check("location is a different system + both copies 0: held (15 unproven, Euclid unproven)",
                c["galaxy_unknown"])
    h = scene(live, 1045, 1493, -52, 1499, geninput=15, sysdata=0)
    ok &= check("location is a different system but one copy agrees with it: 15",
                h._get_coords_from_universe_address()["galaxy_index"] == 15)

    # --- the refresh loop upgrades a held system once the location catches up
    h = scene(live, 1045, 1493, -52, 1499, geninput=0, sysdata=0)
    h._current_system_coords = h._get_coords_from_universe_address()
    held = h._current_system_coords["galaxy_unknown"]
    set_addr(live.mLocation, 0, 1045, 1493, -52, 1499, 15)
    h._refresh_galaxy_on_current_coords()
    c = h._current_system_coords
    ok &= check("held, then the location reaches this system: refresh resolves it to 15 and renames",
                held and c["galaxy_index"] == 15 and not c["galaxy_unknown"]
                and c["region_name"] == "region@15" and c["system_name"] == "sys@15")
    # ...and never downgrades a known galaxy when a later read is inconclusive
    set_addr(live.mLocation, 0, 2, 1, 1, 1, 15)
    h._refresh_galaxy_on_current_coords()
    ok &= check("an inconclusive later read does not clobber a known galaxy",
                h._current_system_coords["galaxy_index"] == 15)

    # --- the player-state coordinate fallback cannot prove itself
    set_addr(live.mLocation, 0, 1045, 1493, -52, 1499, 15)
    rm.gameData = NS(player_state=live)
    h = Host()
    h._cached_solar_system = None
    c = h._get_coords_from_player_state()
    ok &= check("fallback coords (no solar system cached): galaxy unknown, flagged from_fallback",
                c is not None and c["from_fallback"] and c["galaxy_unknown"])

    print()
    print("ALL PASS" if ok else "FAILURES PRESENT")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
