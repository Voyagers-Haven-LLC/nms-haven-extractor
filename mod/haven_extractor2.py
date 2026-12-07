"""Haven Extractor 2.0 — entry mod (haven-ui/docs/EXTRACTOR_2_0.md).

The final pymhf Mod class. Capture organs are verbatim transplants living in
mixins (see capture/, resolve/, language/, payload/); this file owns:

  * the DECORATED hook methods (pymhf's mod_loader iterates the class __dict__,
    so decorators must live here — thin wrappers delegate to the *_impl bodies)
  * the 2.0 systems: telemetry event bus, readiness gate, local API, staging
    sync (queue + on-disk journal — a crash no longer loses the batch),
    heartbeat, command polling, pairing
  * revived gamemode/reality detection (dead code in 1.x — every submission
    said "Normal"; D13 folds it into natural capture)

No GUI fields, no export button, no username entry: the website is the
control surface. The env file next to the install root holds the key.
"""

import json
import logging
import os
import queue
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from pymhf import Mod
from pymhf.core.mod_loader import ModState
import nmspy.data.types as nms
from nmspy.decorators import on_state_change, on_fully_booted

from capture.hooks_mixin import CaptureHooksMixin
from capture.systemread_mixin import SystemReadMixin
from capture.memory_mixin import MemoryMixin
from capture.namegen_probe import NMS_NAMEGEN_AVAILABLE
from capture.offsets import SENTINEL_LEVELS
from language.language_mixin import LanguageMixin
from payload.payload_mixin import PayloadMixin
from resolve.resolve_mixin import ResolveMixin

from state import ExtractorState
from nmspy_pin import (framework_status, framework_needs, embedded_python_exe,
                       pip_upgrade_command, game_build_status)
from readiness import registry_names, unbound_required_hooks
from payload.sanity import payload_sanity_problems, payload_soft_warnings
from payload.extraction_core import (system_key, choose_system_name, validated_system_name,
                                     select_captures)
from telemetry.events import EventBus
from telemetry import perf
from config.env_file import load_env, save_env
from sync.client import HavenSyncClient, SyncError
from api_local.server import LocalApi

logger = logging.getLogger("haven_extractor2")

__version__ = "2.3.2"

# Required memory hooks — the readiness gate checks these against pyMHF's
# registry after load (June 16 2026: 'Unable to find offset for
# cGcSolarSystem.Generate' and the mod still said "ready" — never again).
REQUIRED_HOOKS = (
    # 2.2.1: Translate_internal is no longer hooked (see the hook section below).
    "cGcSolarSystem.Generate",
    "cGcPlanetGenerator.GenerateCreatureRoles",
)

ENV_FILENAME = "haven.env"


@dataclass
class HavenPersist(ModState):
    """Everything that must survive a pyMHF mod reload (website 'Reload Mod').

    pyMHF captures every ModState attribute of the mod instance on first load and
    re-attaches the SAME objects to the fresh instance after a reload (setattr by
    attribute name, after __init__). The mod exposes these fields through
    property-backed attributes (see _persisted below), so __init__ writes its
    defaults into a throwaway HavenPersist and the reload swap makes the old
    values visible again with no call-site changes.
    """
    captured_planets: Dict[str, Any] = field(default_factory=dict)
    batch_systems: List[dict] = field(default_factory=list)
    enqueued_keys: Set[str] = field(default_factory=set)    # 2.3.0: galaxy|glyph keys (was glyph-only)
    refused_glyphs: Set[str] = field(default_factory=set)   # also galaxy|glyph keys since 2.3.0
    current_system_coords: Optional[dict] = None
    current_system_snapshot: Optional[dict] = None
    snapshot_identity_seed: int = 0
    capture_enabled: bool = False
    system_saved_to_batch: bool = False
    pending_extraction: bool = False
    cached_solar_system: Any = None
    cached_sys_data_addr: Any = None
    game_mode: str = ""             # '' until a typed source has been read (never assumed Normal)
    game_mode_preset: str = ""      # cGcPlayerStateData.DifficultyState.Preset name (Load/SaveToData hooks)
    app_game_mode: str = ""         # cGcApplication.meGameMode name (live typed read)
    combat_timer_index: Optional[int] = None   # DifficultyState.Settings.GroundCombatTimers (0..3)
    events: Any = None          # the EventBus — the website terminal keeps its history


def _persisted(name):
    """Property that stores `self.<attr>` on self.persist.<name>."""
    def _get(self):
        return getattr(self.persist, name)

    def _set(self, value):
        setattr(self.persist, name, value)
    return property(_get, _set)


class _ReloadShim:
    """What pyMHF's ModManager.reload() expects from the GUI when there is none:
    the sub-module reload flag (we want mixins reloaded too) and a tab callback."""
    module_reload_enabled = True

    def reload_tab(self, mod):
        return None


_FRAMEWORK_UPGRADE_STARTED = False   # once per game process, across reloads


class HavenExtractor2(Mod, CaptureHooksMixin, SystemReadMixin, MemoryMixin,
                      LanguageMixin, PayloadMixin, ResolveMixin):
    __author__ = "Voyagers Haven"
    __version__ = __version__
    __description__ = "Haven Extractor 2.0 — web-controlled capture agent (havenmap.online/extractor)"

    # State that survives a pyMHF reload lives on self.persist (see HavenPersist).
    _captured_planets = _persisted("captured_planets")
    _batch_systems = _persisted("batch_systems")
    _enqueued_keys = _persisted("enqueued_keys")
    _refused_glyphs = _persisted("refused_glyphs")
    _current_system_coords = _persisted("current_system_coords")
    _current_system_snapshot = _persisted("current_system_snapshot")
    _snapshot_identity_seed = _persisted("snapshot_identity_seed")
    _capture_enabled = _persisted("capture_enabled")
    _system_saved_to_batch = _persisted("system_saved_to_batch")
    _pending_extraction = _persisted("pending_extraction")
    _cached_solar_system = _persisted("cached_solar_system")
    _cached_sys_data_addr = _persisted("cached_sys_data_addr")
    _game_mode = _persisted("game_mode")
    _game_mode_preset = _persisted("game_mode_preset")
    _app_game_mode = _persisted("app_game_mode")
    _combat_timer_index = _persisted("combat_timer_index")
    events = _persisted("events")

    # Fallback level maps (verbatim v1 class attrs; used by planet capture)
    FLORA_LEVELS = {0: "None", 1: "Sparse", 2: "Average", 3: "Bountiful"}
    FAUNA_LEVELS = {0: "None", 1: "Sparse", 2: "Regular", 3: "Copious"}
    SENTINEL_LEVELS = SENTINEL_LEVELS   # capture/offsets.py — keyed to cGcPlanetSentinelLevel (2.1.1)

    # ------------------------------------------------------------------ init

    def __init__(self):
        super().__init__()
        # Must exist before any persisted attribute is touched. On a reload pyMHF
        # replaces this object with the one from the previous instance.
        self.persist = HavenPersist()
        self._shut_down = False

        # ---- capture state buckets (verbatim v1 semantics) ----------------
        self._captured_planets = {}
        self._batch_systems = []
        self._current_system_coords = None
        self._current_system_snapshot = None
        self._snapshot_identity_seed = 0
        self._foreign_generation_active = False
        self._translation_cache = {}
        self._translation_cache_hits = 0
        self._translation_cache_misses = 0
        self._adjective_file_cache = {}
        # 2.1.1 live Translate state (language/language_mixin.py _translate_live)
        self._lang_manager_seen = 0        # address the game passes to Translate - captured, verified
        self._lang_types = None            # pyMHF's exact pointer classes for the call
        self._lang_live_results = {}       # id -> display text (successes only)
        self._lang_live_failures = 0
        self._lang_live_disabled = False
        self._lang_live_announced = False
        self._lang_in_live_call = False
        self._lang_n_live = 0
        self._lang_n_cache = 0
        self._lang_n_unresolved = 0
        self._lang_n_offthread = 0         # 2.2.1: live calls refused off the game thread
        self._game_language = ""           # 2.2.1: eLanguageRegion name ("English", "German"...)
        self._game_thread_id = None        # 2.2.1: set by every hook (they run on the game thread)
        self._capture_enabled = False
        self._capture_dirty = False         # 2.3.0: set by a real capture; the hook publishes only then
        self._late_refresh_tries = 0        # 2.3.0: bounded late refresh (capture/hooks_mixin.py)
        self._late_refresh_last = 0.0
        self._batch_mode_enabled = True     # v1 flag, always on in 2.0
        self._system_saved_to_batch = False
        self._pending_extraction = False
        self._cached_solar_system = None
        self._cached_sys_data_addr = None
        self._status_display = "Loading"
        self._output_dir = Path.home() / "Documents" / "Haven-Extractor"
        self._output_dir.mkdir(parents=True, exist_ok=True)

        # ---- 2.0 systems ---------------------------------------------------
        self.state = ExtractorState()
        self.state.version = __version__
        self.events = EventBus()
        self._install_root = Path(__file__).resolve().parent.parent
        self._env_path = self._install_root / ENV_FILENAME
        self.env = load_env(str(self._env_path))
        self._migrate_1x_key()
        self.sync = HavenSyncClient(self.env.get("HAVEN_API_URL"),
                                    self.env.get("HAVEN_API_KEY", ""))
        self._hook_last_fire = {}
        self._enqueued_keys = set()
        self._refresh_requested = False
        self._upload_q = queue.Queue()
        self._journal_path = self._output_dir / "staged_queue_v2.jsonl"
        self._journal_lock = threading.Lock()
        self._stop = threading.Event()
        self._readiness_lock = threading.Lock()
        self._readiness_reported = False
        self._refused_glyphs = set()

        # deps health (no runtime pip installs in 2.0 — this surfaces instead)
        # 2.1.0: the framework pin is part of deps. Every struct read goes through
        # nmspy's generated classes, so "installed nmspy == the build this mod was
        # verified against" IS correctness. A mismatch holds all uploads.
        self._framework_ok, self._framework_detail = framework_status()
        # 2.3.2: and the game that is RUNNING must be a build this release was
        # verified on. The pin check above cannot see a game update (build 186923
        # moved the player-state block under an install that still matched its pin).
        self._game_build_ok, self._game_build_detail = game_build_status()
        deps_detail = {"nms_namegen": NMS_NAMEGEN_AVAILABLE}
        deps_detail.update(self._framework_detail)
        deps_detail.update(self._game_build_detail)
        self.state.update(deps_ok=(NMS_NAMEGEN_AVAILABLE and self._framework_ok
                                   and self._game_build_ok),
                          deps_detail=deps_detail)
        if self._game_build_detail.get("game_build_known"):
            logger.info(f"[GAME_BUILD] NMS.exe build {self._game_build_detail.get('game_build')} "
                        f"({'verified' if self._game_build_ok else 'NOT VERIFIED'}; this release covers "
                        f"{', '.join(self._game_build_detail.get('game_builds_verified') or [])})")
        else:
            logger.warning("[GAME_BUILD] could not read the running game's build; "
                           "the build check is skipped this session")
        if not self._game_build_ok:
            self.events.emit("HEALTH", self._game_build_message() + " Captures are HELD, "
                             "not uploaded.", level="error", coalesce_key="game-build")
        if not NMS_NAMEGEN_AVAILABLE:
            self.events.emit("HEALTH", "numpy/nms_namegen unavailable — procedural "
                                       "names degrade to System_<glyph>", level="error")
        if not self._framework_ok:
            self.events.emit(
                "HEALTH",
                f"FRAMEWORK MISMATCH — nmspy {self._framework_detail.get('nmspy')} installed, "
                f"this extractor needs {self._framework_detail.get('nmspy_pin')} "
                f"(pymhf {self._framework_detail.get('pymhf')} / needs "
                f"{self._framework_detail.get('pymhf_pin')}). Captures are HELD, not "
                f"uploaded. Installing the right version in the background now — "
                f"restart the game when told.",
                level="error", coalesce_key="framework-mismatch")
            threading.Thread(target=self._framework_self_upgrade,
                             name="HavenFrameworkUpgrade", daemon=True).start()

        self.events.emit("SESSION", f"Haven Extractor v{__version__} loading")
        self._load_adjective_cache()

        # local API (defensive bind — never let a failure escape into pyMHF)
        try:
            self.local_api = LocalApi(self.state, self.events, on_pair=self._on_pair,
                                      allowed_origins=self.env.get("HAVEN_ALLOWED_ORIGINS"))
            port = self.local_api.start(int(self.env.get("HAVEN_LOCAL_PORT", "8770")))
            if port:
                self.events.emit("SESSION", f"Local API on 127.0.0.1:{port} — "
                                            f"control at havenmap.online/extractor")
        except Exception as e:
            logger.error(f"local api failed to start: {e}")

        if self.sync.api_key:
            self.state.update(linked=True)
            self.events.emit("ACCOUNT", f"Using saved key from {ENV_FILENAME} "
                                        f"({self.sync.api_key[:16]}…)")
        else:
            self.events.emit("ACCOUNT", "Not linked — open havenmap.online/extractor "
                                        "and hit 'Link this PC'", level="warning")

        self._reload_journal()
        threading.Thread(target=self._uploader_loop, name="HavenUploader", daemon=True).start()
        threading.Thread(target=self._heartbeat_loop, name="HavenHeartbeat", daemon=True).start()
        threading.Thread(target=self._command_loop, name="HavenCommands", daemon=True).start()
        threading.Thread(target=self._readiness_check, name="HavenReadiness", daemon=True).start()
        threading.Thread(target=self._settle_loop, name="HavenSettle", daemon=True).start()
        perf.start_reporter(self._stop)      # 2.3.0: one [PERF] line a minute (telemetry/perf.py)

        self._status_display = "Ready (pending hook check)"
        logger.info(f"Haven Extractor v{__version__} loaded — readiness check pending")

    # ------------------------------------------------ framework self-upgrade

    def _framework_self_upgrade(self):
        """First start after a patch on an old install: the old launcher already
        started the game with the old framework, so do the pip step here, in the
        background, and tell the player to restart. Makes the second start a plain
        restart (no download) whichever bat they use. Once per game process."""
        global _FRAMEWORK_UPGRADE_STARTED
        if _FRAMEWORK_UPGRADE_STARTED:
            return
        _FRAMEWORK_UPGRADE_STARTED = True
        needs = framework_needs()
        if not needs:
            return
        exe = embedded_python_exe()
        if exe is None:
            self.events.emit("HEALTH", "Framework update: could not locate the embedded "
                                       "python.exe — restart via RUN_HAVEN_EXTRACTOR.bat "
                                       "to let the launcher install it.", level="error",
                             coalesce_key="framework-upgrade")
            return
        cmd = pip_upgrade_command(exe, needs)
        self.events.emit("HEALTH", f"Framework update installing ({', '.join(needs)}) — "
                                   f"keep playing, this takes about a minute.",
                         coalesce_key="framework-upgrade")
        logger.info(f"[FRAMEWORK] {' '.join(cmd)}")
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=900,
                                    creationflags=flags)
        except Exception as e:
            logger.error(f"[FRAMEWORK] upgrade could not run: {e}")
            self.events.emit("HEALTH", f"Framework update failed to run ({e}). Restart via "
                                       f"RUN_HAVEN_EXTRACTOR.bat to retry.", level="error",
                             coalesce_key="framework-upgrade")
            return
        tail = (result.stdout or "").strip().splitlines()[-3:]
        logger.info(f"[FRAMEWORK] pip exit {result.returncode}: {' | '.join(tail)}")
        if result.returncode == 0:
            self.events.emit("HEALTH", "Framework updated. RESTART THE GAME (close it, run "
                                       "RUN_HAVEN_EXTRACTOR.bat) to start uploading again.",
                             level="warning", coalesce_key="framework-upgrade")
        else:
            err = (result.stderr or "").strip().splitlines()[-1:] or ["no output"]
            self.events.emit("HEALTH", f"Framework update FAILED: {err[0][:160]}. Check your "
                                       f"internet connection and restart via "
                                       f"RUN_HAVEN_EXTRACTOR.bat to retry.", level="error",
                             coalesce_key="framework-upgrade")

    # ------------------------------------------------------ reload (website)

    def _shutdown_background(self):
        """Stop this instance's threads and free the local API port so a reloaded
        instance can take over. pyMHF has no unload hook, so we do it ourselves."""
        self._shut_down = True
        self._stop.set()
        try:
            if getattr(self, "local_api", None):
                self.local_api.stop()
        except Exception as e:
            logger.debug(f"local api stop: {e}")

    def _reload_self(self):
        """Website 'Reload Mod': re-import this mod (and its mixins) in-game through
        pyMHF's own reload, keeping batch/capture/terminal state via HavenPersist."""
        self.events.emit("SESSION", "Reloading the mod (website command)…")
        self._shutdown_background()
        time.sleep(0.5)   # let the HTTP server release the port
        try:
            from pymhf.core.mod_loader import mod_manager
            mod_manager.reload(self._mod_name, _ReloadShim())
        except Exception as e:
            logger.error(f"[RELOAD] failed: {e}")
            # Reload failed: this instance is still the live one — bring it back.
            self._shut_down = False
            self._stop.clear()
            try:
                self.local_api.start(int(self.env.get("HAVEN_LOCAL_PORT", "8770")))
            except Exception:
                pass
            self.events.emit("HEALTH", f"Reload failed: {e} — the running mod is unchanged.",
                             level="error")

    def _migrate_1x_key(self):
        """First-run inheritance from a 1.x install (EXTRACTOR_2_0.md phase 4).

        The old Documents\\Haven-Extractor\\config.json holds the user's
        vh_live_ key. If haven.env has no key yet, adopt the old one — the
        server-side key->profile binding already exists, so an upgrading
        member is linked and syncing with zero manual steps. The old file is
        left untouched (never delete user files); it simply goes inert.
        """
        if self.env.get("HAVEN_API_KEY"):
            return
        old_config = self._output_dir / "config.json"
        try:
            if not old_config.exists():
                return
            with open(old_config, "r", encoding="utf-8") as f:
                old = json.load(f)
            old_key = (old.get("api_key") or "").strip()
            if old_key.startswith("vh_live_"):
                self.env["HAVEN_API_KEY"] = old_key
                save_env(str(self._env_path), self.env)
                self.events.emit("ACCOUNT",
                                 f"Imported your 1.x extractor key ({old_key[:16]}…) — "
                                 f"captures sync to your existing Haven identity. "
                                 f"Claim/log in at havenmap.online/extractor to manage them.")
                logger.info("Migrated 1.x api_key from Documents config.json into haven.env")
        except Exception as e:
            logger.warning(f"1.x key migration skipped: {e}")

    # ------------------------------------------------------- readiness gate

    def _run_readiness_check(self, trigger: str):
        """The gate (D16): no READY unless every required hook is in pyMHF's
        registry AND the framework matches the pin.

        2.1.0: membership in ``hook_manager.hooks`` is the truth. The 2.0.x gate
        read ``failed_hooks``, which pyMHF never fills for an unresolved pattern
        (it logs 'Unable to find offset for X' and returns), so a game update left
        the mod reporting READY with dead hooks. See readiness.py.
        """
        names = None
        try:
            from pymhf.core.hooking import hook_manager
            names = registry_names(hook_manager)
        except Exception as e:
            logger.warning(f"readiness check could not read hook registry: {e}")
        if names is not None and not getattr(self, "_hooks_logged", False):
            self._hooks_logged = True
            logger.info(f"readiness: hooks bound in pyMHF registry: {sorted(names)}")
        failed = unbound_required_hooks(names, REQUIRED_HOOKS)
        if failed is None:
            failed = []
            bound = len(REQUIRED_HOOKS)  # can't disprove; last-fire watchdog still covers us
            logger.warning("readiness: hook registry unreadable — assuming bound")
        else:
            bound = len(REQUIRED_HOOKS) - len(failed)
        # Count only OUR mod against expectation — pyMHF's registry includes
        # its own internal mods, which inflated the count (3/1 on first run).
        mods_loaded = 1
        try:
            from pymhf.core.mod_loader import mod_manager
            registry = getattr(mod_manager, "mods", {}) or {}
            ours = [k for k in registry if "HavenExtractor2" in str(k)]
            mods_loaded = 1 if ours or not registry else 0
        except Exception:
            pass
        self.state.update(hooks_bound=bound, hooks_expected=len(REQUIRED_HOOKS),
                          mods_loaded=mods_loaded, mods_expected=1, game_running=True)
        try:
            self._publish_current()   # after a reload the persisted capture is republished
        except Exception:
            pass
        with self._readiness_lock:
            first_report = not self._readiness_reported
            self._readiness_reported = True
        if failed:
            self._status_display = f"BROKEN: {failed[0]} not bound"
            self.events.emit("HEALTH",
                             f"MOD BROKEN — hook(s) failed to bind: {', '.join(failed)}. "
                             f"The game build no longer matches this extractor; captures "
                             f"will NOT work until the extractor is updated "
                             f"(check: {trigger}).", level="error",
                             coalesce_key="hooks-broken")
        elif not self._game_build_ok:
            self._status_display = "HELD: game updated"
            self.events.emit("HEALTH",
                             f"NOT READY — {self._game_build_message()} Uploads held "
                             f"(check: {trigger}).", level="error",
                             coalesce_key="game-build")
        elif not self._framework_ok:
            self._status_display = "BROKEN: framework mismatch"
            self.events.emit("HEALTH",
                             f"NOT READY — hooks {bound}/{len(REQUIRED_HOOKS)} bound but "
                             f"nmspy {self._framework_detail.get('nmspy')} != pin "
                             f"{self._framework_detail.get('nmspy_pin')}; uploads held "
                             f"(check: {trigger}).", level="error",
                             coalesce_key="framework-mismatch")
        else:
            self._status_display = "Ready"
            if first_report or trigger == "fully_booted":
                self.events.emit("SESSION",
                                 f"READY — hooks {bound}/{len(REQUIRED_HOOKS)} bound, "
                                 f"nmspy {self._framework_detail.get('nmspy')} == pin, "
                                 f"deps {'ok' if self.state.deps_ok else 'MISSING'} "
                                 f"(check: {trigger})")

    def _game_build_message(self) -> str:
        """One sentence for the player when the running game is a build this
        release was not verified on."""
        d = self._game_build_detail
        return (f"GAME UPDATED — No Man's Sky is build {d.get('game_build')}, and Haven "
                f"Extractor {__version__} is verified for "
                f"{', '.join(d.get('game_builds_verified') or [])} only. A game update can "
                f"move the data this mod reads, so nothing is sent until an extractor "
                f"update covers the new build (restart with RUN_HAVEN_EXTRACTOR.bat to "
                f"check for one).")

    def _readiness_check(self):
        """Fallback timer: if the game never reaches the mode selector while we
        are watching (hot reload, mod loaded mid-session), still verify ~15s after
        load. The primary trigger is @on_fully_booted below."""
        if self._stop.wait(15):
            return   # shut down (reloaded) before the fallback check was due
        with self._readiness_lock:
            already = self._readiness_reported
        if not already:
            self._run_readiness_check("timer")

    # ------------------------------------------------------- decorated hooks

    # 2.2.1: no hook on cTkLanguageManagerBase::Translate_internal. The game calls it for
    # every string it draws, so a Python detour there ran thousands of times a second on the
    # game thread (the lag/freeze reports, 2026-10-23) to learn one address. The language
    # manager now comes from cTkLanguageManager::GetInstance (the same address — the 2.1.2
    # logs print "GetInstance -> ... matches the game's Translate this"), and the mod calls
    # Translate itself only for the ~30 ids a system needs (language/language_mixin.py).

    def _note_game_thread(self):
        """Hooks run on the game thread; remember it so live game calls never come from ours."""
        self._game_thread_id = threading.get_ident()

    # 2.3.0: every hook records its wall time (telemetry/perf.py) so a player's log shows
    # what the mod cost the game thread - the 2.1.x freeze reports had no such line.

    @nms.cGcSolarSystem.Generate.after
    def on_system_generate(self, this, lbUseSettingsFile, lSeed):
        t0 = time.perf_counter()
        self._note_game_thread()
        self._hook_last_fire["generate"] = time.time()
        self._late_refresh_tries = 0             # 2.3.0: a new system opens a new late-refresh window
        result = self._on_system_generate_impl(this, lbUseSettingsFile, lSeed)
        try:
            self._drain_batch_to_sync()          # previous system froze on warp
            self._publish_current(warp=True)
        except Exception as e:
            logger.error(f"[2.0] post-warp publish failed: {e}")
        perf.record("system_generate", time.perf_counter() - t0)
        return result

    @nms.cGcPlanetGenerator.GenerateCreatureRoles.after
    def on_creature_roles_generate(self, this, lPlanetData, lUA):
        t0 = time.perf_counter()
        self._note_game_thread()
        self._hook_last_fire["creature_roles"] = time.time()
        result = self._on_creature_roles_generate_impl(this, lPlanetData, lUA)
        # 2.3.0: this hook also fires for every neighbouring system the game generates
        # while the player browses the galaxy map (~60/s). Publishing on each fire rebuilt
        # the planet list and re-read the game mode twice a second for nothing; now only
        # a real capture of OUR system (the impl sets _capture_dirty) reaches the website.
        try:
            if self._capture_dirty:
                self._capture_dirty = False
                self._publish_current()
                self._maybe_late_refresh("planet")
        except Exception as e:
            logger.debug(f"[2.0] publish failed: {e}")
        perf.record("creature_roles", time.perf_counter() - t0)
        return result

    # 2.1.1: the difficulty preset lives in the save struct, which the game hands
    # us as a typed cGcPlayerStateData pointer on load and on every save (autosave
    # included). Optional hooks: not in REQUIRED_HOOKS, the typed application
    # game mode still covers reality if a pattern ever fails to resolve.
    @nms.cGcPlayerState.LoadFromData.after
    def on_player_state_loaded(self, this, lData, a3, lbNetworkClientLoad, lbIsLoadingForReset, a6):
        t0 = time.perf_counter()
        self._note_game_thread()
        self._hook_last_fire["player_state_load"] = time.time()
        try:
            if self._note_difficulty_state(lData, "LoadFromData"):
                self._detect_game_mode()
            self._maybe_late_refresh("load")
        except Exception as e:
            logger.debug(f"[GAME_MODE] LoadFromData hook failed: {e}")
        perf.record("player_state_load", time.perf_counter() - t0)

    @nms.cGcPlayerState.SaveToData.after
    def on_player_state_saved(self, this, lData):
        t0 = time.perf_counter()
        self._note_game_thread()
        self._hook_last_fire["player_state_save"] = time.time()
        try:
            if self._note_difficulty_state(lData, "SaveToData"):
                self._detect_game_mode()
            # 2.3.0: autosaves are the game-thread moments a half-read system gets re-read
            self._maybe_late_refresh("autosave")
        except Exception as e:
            logger.debug(f"[GAME_MODE] SaveToData hook failed: {e}")
        perf.record("player_state_save", time.perf_counter() - t0)

    @on_fully_booted
    def on_fully_booted(self):
        """pyMHF's MODESELECTOR trigger: hook registration is final by now, so
        this is the authoritative moment to verify binding (2.1.0)."""
        self._hook_last_fire["fully_booted"] = time.time()
        try:
            self._run_readiness_check("fully_booted")
        except Exception as e:
            logger.error(f"[2.1] readiness check failed: {e}")

    @on_state_change("APPVIEW")
    def on_appview(self):
        t0 = time.perf_counter()
        self._note_game_thread()
        self._hook_last_fire["appview"] = time.time()
        try:
            self._lang_refresh_language()        # 2.2.1: the player may have switched language
        except Exception as e:
            logger.debug(f"[LANG] language read failed: {e}")
        result = self._on_appview_impl()
        try:
            self._detect_game_mode()             # REVIVED (dead code in 1.x)
            self._maybe_late_refresh("APPVIEW")  # 2.3.0: a later menu transition re-reads a half-read system
            if self._refresh_requested:
                self._refresh_requested = False
                getattr(self, "_lang_live_results", {}).clear()   # re-ask the game (language may have changed)
                self._auto_refresh_for_export()
                self.events.emit("SESSION", "Adjectives refreshed (website command)")
            self._drain_batch_to_sync()          # appview auto-saves the system
            self._publish_current()
        except Exception as e:
            logger.error(f"[2.0] appview post-processing failed: {e}")
        perf.record("appview", time.perf_counter() - t0)
        return result

    def _flush_current_system(self, force=False, reason=""):
        """Freeze + stage the current system WITHOUT waiting for the next warp.

        1.x users had the Export button as the manual freeze moment; 2.0
        removed it, which left a single visited system stuck in memory until
        a second warp (Parker's report, 2026-08-08). The freeze
        (_save_current_system_to_batch) is pure — it reads only the cached
        dicts, never game memory — so it is safe from any thread.
        """
        try:
            if not self._current_system_coords or not self._captured_planets:
                return False
            self._save_current_system_to_batch(force_update=force)
            self._drain_batch_to_sync()
            # Mark saved so the settle loop doesn't re-flush every cycle
            # (2.0.1 respammed "flushed current system" every 15s).
            self._system_saved_to_batch = True
            if reason:
                logger.info(f"[2.0] flushed current system ({reason})")
            return True
        except Exception as e:
            logger.error(f"[2.0] flush failed: {e}")
            return False

    def _settle_loop(self):
        """Auto-stage the current system once captures settle (~45s quiet),
        so a single system syncs without a second warp."""
        while not self._stop.wait(15):
            try:
                if self._system_saved_to_batch or not self._captured_planets:
                    continue
                last = self.state.last_capture_at
                if not last:
                    continue
                try:
                    age = (datetime.now(timezone.utc)
                           - datetime.fromisoformat(last)).total_seconds()
                except ValueError:
                    continue
                if age > 45:
                    if self._flush_current_system(reason="captures settled"):
                        self.events.emit("CAPTURE", "System settled — staged without "
                                                    "waiting for the next warp")
            except Exception as e:
                logger.debug(f"settle loop: {e}")

    # ----------------------------------------------- live state publication

    _last_publish = 0.0

    def _publish_current(self, warp=False):
        """Mirror capture state into the local-API snapshot (throttled — the
        creature-roles hook fires ~60/sec; the panel needs ~2 Hz)."""
        now = time.time()
        if not warp and now - self._last_publish < 0.5:
            return
        self._last_publish = now
        coords = self._current_system_coords or {}
        snap = self._current_system_snapshot or {}
        game_mode = self._detect_game_mode()
        reality = self._reality()
        self.state.update(game_mode=game_mode, reality=reality)
        system = {**{k: v for k, v in snap.items() if not k.startswith('_')},
                  **coords, "game_mode": game_mode or "Unknown", "reality": reality}
        if coords or snap:
            # 2.3.0: the live view shows the name the upload will ship - validated, with
            # the procedural fallback - never a raw control character.
            proc = ""
            try:
                if (coords.get("galaxy_index") is not None and not coords.get("galaxy_unknown")
                        and not validated_system_name(coords.get("system_name"))
                        and not validated_system_name(snap.get("system_name"))):
                    proc = self._generate_system_name(
                        coords.get("glyph_code", ""), coords["galaxy_index"],
                        system_idx=coords.get("solar_system_index"), x=coords.get("voxel_x"),
                        y=coords.get("voxel_y"), z=coords.get("voxel_z"))
            except Exception as e:
                logger.debug(f"[2.3] live-view name fallback failed: {e}")
            system["system_name"] = choose_system_name(coords.get("system_name"), snap.get("system_name"),
                                                       proc, coords.get("glyph_code", ""))
        if warp:
            name = system.get("system_name") or "…"
            self.state.begin_system(system)
            self.events.emit("CAPTURE",
                             f"Warp → {name} · {system.get('glyph_code') or '…'} · "
                             f"{system.get('galaxy_name') or 'galaxy resolving…'}")
        else:
            self.state.update(current_system=system or None)
            # The live snapshot publishes the SAME planet shape the upload ships
            # (_planet_from_captured -> build_planet_entry): game display adjectives
            # for flora/fauna/sentinel/weather, cleaned weather, translated resources.
            # It used to copy the raw captured dict, whose flora/fauna/sentinel/
            # weather are the game's enum LEVEL words (Bountiful/Limited/Clear), so
            # the website's Current System view disagreed with the pending submission
            # (High/Attentive/Blissful). One builder, one set of words.
            planets = []
            # 2.3.0: the same body filter the upload uses (no phantom sixth body in the live view)
            chosen = select_captures(self._captured_planets, count_hint=snap.get('_planets_count'))
            for idx, (_key, p) in enumerate(chosen):
                try:
                    q = self._planet_from_captured(p, idx)
                except Exception as e:
                    logger.debug(f"[2.1] snapshot planet build failed, publishing raw capture: {e}")
                    q = dict(p)
                    q.setdefault("sentinel_level", q.get("sentinel_display") or q.get("sentinel"))
                    q.setdefault("flora_level", q.get("flora_display") or q.get("flora"))
                    q.setdefault("fauna_level", q.get("fauna_display") or q.get("fauna"))
                if not q.get("planet_name"):
                    q["planet_name"] = p.get("planet_name")
                planets.append(q)
            known = {x.get("planet_name") for x in self.state.current_planets}
            fresh = [q for q in planets
                     if q.get("planet_name") and q["planet_name"] not in known]
            for q in fresh:
                self.events.emit("CAPTURE",
                                 f"Captured: {q['planet_name']}"
                                 f"{' (moon)' if q.get('is_moon') else ''} — "
                                 f"{q.get('biome', '?')}")
            self.state.update(current_planets=planets, capturing=self._capture_enabled)
            if fresh:
                self.state.update(
                    last_capture_at=datetime.now(timezone.utc).isoformat())

    # --------------------------------------------------- staging sync plane

    def _drain_batch_to_sync(self):
        """Move newly frozen batch entries into the upload queue + journal.
        The freeze itself is the verbatim v1 path (_save_current_system_to_batch);
        this replaces the old Export button with auto-staging (D1/D3)."""
        game_mode = self._detect_game_mode()
        reality = self._reality()
        from payload.extraction_core import galaxy_is_known
        for entry in list(self._batch_systems):
            glyph = entry.get("glyph_code") or ""
            key = system_key(entry)                  # 2.3.0: galaxy + glyph, not glyph alone
            if not glyph or key in self._enqueued_keys:
                continue
            if glyph == "000000000000":
                self.events.emit("HEALTH", f"Dropped capture with null glyph "
                                           f"(coordinate resolution failed)", level="warning",
                                 coalesce_key="null-glyph")
                continue
            # v1's export HOLD, preserved: a galaxy-unknown system must never
            # be staged (the server would default it to Euclid). The frozen
            # entry updates in place when the galaxy resolves on a later hook
            # fire, and this drain runs again after every warp/appview.
            if not galaxy_is_known(entry):
                self.events.emit("HEALTH",
                                 f"HELD: galaxy unresolved for "
                                 f"{entry.get('system_name') or glyph} — warp out "
                                 f"and back in to fix, it will stage automatically.",
                                 level="warning", coalesce_key=f"held-{key}")
                continue
            # 2.3.2 game-build hold: an unverified game build is the same risk as a
            # mismatched framework (it is how wrong galaxies were uploaded for two
            # weeks), so the same rule applies - nothing leaves this machine.
            if not self._game_build_ok:
                self.events.emit("HEALTH",
                                 f"HELD: {entry.get('system_name') or glyph} not staged — "
                                 f"No Man's Sky build "
                                 f"{self._game_build_detail.get('game_build')} is not "
                                 f"verified for this extractor. Restart via "
                                 f"RUN_HAVEN_EXTRACTOR.bat to check for an update.",
                                 level="error", coalesce_key="held-game-build")
                continue
            # 2.1.0 framework hold: with a mismatched nmspy every struct read is
            # suspect, so nothing leaves this machine until the launcher fixes it.
            if not self._framework_ok:
                self.events.emit("HEALTH",
                                 f"HELD: {entry.get('system_name') or glyph} not staged — "
                                 f"framework mismatch (nmspy "
                                 f"{self._framework_detail.get('nmspy')} != "
                                 f"{self._framework_detail.get('nmspy_pin')}). Restart via "
                                 f"RUN_HAVEN_EXTRACTOR.bat to update.",
                                 level="error", coalesce_key="held-framework")
                continue
            # 2.1.0 upload sanity gate: refuse implausible captures LOUDLY instead of
            # uploading plausible garbage (the whole point of dropping hand offsets).
            problems = payload_sanity_problems(entry)
            if problems:
                if key not in self._refused_glyphs:
                    self._refused_glyphs.add(key)
                    self.state.update(refused_count=len(self._refused_glyphs))
                    logger.error(f"[SANITY] REFUSED {glyph}: {problems}")
                    self.events.emit("HEALTH",
                                     f"REFUSED upload of {entry.get('system_name') or glyph}: "
                                     f"{'; '.join(problems[:4])}"
                                     f"{' …' if len(problems) > 4 else ''}. This looks like "
                                     f"a struct misread (game/framework layout changed) — "
                                     f"update the extractor via RUN_HAVEN_EXTRACTOR.bat.",
                                     level="error", coalesce_key=f"refused-{key}")
                continue
            soft = payload_soft_warnings(entry)
            if soft:
                self.events.emit("CAPTURE",
                                 f"{entry.get('system_name') or glyph}: "
                                 f"{len(soft)} planet field(s) read as raw enum "
                                 f"({soft[0]}{' …' if len(soft) > 1 else ''}) — staged, "
                                 f"flagged for review.",
                                 level="warning", coalesce_key=f"soft-{key}")
            payload = dict(entry)
            if game_mode:
                payload["game_mode"] = game_mode   # omitted while unread — never claims Normal
            payload["reality"] = reality
            payload["extractor_version"] = __version__
            self._enqueued_keys.add(key)
            self._journal_append(payload)
            self._upload_q.put(payload)
            self.state.update(batch_count=len(self._enqueued_keys))
            self.state.finish_system(staged=False)  # staged flips true on sync OK

    def _uploader_loop(self):
        backoff = 5
        while not self._stop.is_set():
            try:
                payload = self._upload_q.get(timeout=2)
            except queue.Empty:
                continue
            if not self.sync.api_key:
                # Not linked yet — requeue quietly and wait.
                self._upload_q.put(payload)
                self.events.emit("SYNC", "Captures waiting — extractor not linked yet "
                                         "(Link this PC on havenmap.online/extractor)",
                                 level="warning", coalesce_key="unlinked")
                time.sleep(10)
                continue
            name = payload.get("system_name") or payload.get("glyph_code")
            # 2.1.1: stamp game mode / reality at SEND time. The difficulty preset
            # arrives with the first autosave, which is usually after the system was
            # staged at APPVIEW; stamping here picks it up when it beat the upload.
            try:
                gm = self._detect_game_mode()
                if gm:
                    payload["game_mode"] = gm
                payload["reality"] = self._reality()
            except Exception as e:
                logger.debug(f"[GAME_MODE] send-time stamp skipped: {e}")
            # 2.2.1: the language the words were captured in (read on the game thread at
            # APPVIEW; never re-read from here). Haven keys on planets[].text_ids.
            if self._game_language and not payload.get("game_language"):
                payload["game_language"] = self._game_language
            try:
                result = self.sync.stage(payload)
                self._journal_remove(system_key(payload))
                self.state.update(last_sync_at=datetime.now(timezone.utc).isoformat())
                self.state.finish_system(staged=True)
                dd = result.get("dedup_status")
                note = {"already_charted": " · already charted (submit = edit)",
                        "pending_merge": " · merges into a pending submission"}.get(dd, "")
                self.events.emit("SYNC", f"Staged to Haven: {name} "
                                         f"({result.get('planet_count', 0)}p"
                                         f"+{result.get('moon_count', 0)}m){note}")
                backoff = 5
            except SyncError as e:
                self._upload_q.put(payload)
                self.events.emit("SYNC", f"Stage failed for {name}: {e} — retrying",
                                 level="warning", coalesce_key="stage-fail")
                time.sleep(min(backoff, 120))
                backoff = min(backoff * 2, 120)

    # Crash safety: unsent captures persist to disk and reload on next launch
    # (fixes the 1.x total-loss-on-crash gap — the batch lived only in memory).

    def _journal_append(self, payload):
        with self._journal_lock:
            try:
                with open(self._journal_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(payload) + "\n")
            except OSError as e:
                logger.warning(f"journal append failed: {e}")

    def _journal_remove(self, key):
        """Drop the sent capture (by galaxy|glyph key) from the journal. 2.3.0: the rewrite
        goes through a temp file + os.replace, so a crash mid-write can no longer leave a
        truncated journal (the old open('w') emptied the file before writing it back)."""
        with self._journal_lock:
            try:
                if not self._journal_path.exists():
                    return
                kept = []
                with open(self._journal_path, "r", encoding="utf-8") as f:
                    for line in f:
                        try:
                            if system_key(json.loads(line)) != key:
                                kept.append(line)
                        except (json.JSONDecodeError, AttributeError):
                            continue
                fd, tmp = tempfile.mkstemp(prefix=self._journal_path.name + ".",
                                           suffix=".tmp", dir=self._journal_path.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.writelines(kept)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, self._journal_path)
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
            except OSError as e:
                logger.warning(f"journal rewrite failed: {e}")

    def _reload_journal(self):
        try:
            if not self._journal_path.exists():
                return
            count = 0
            with open(self._journal_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(payload, dict) or not payload.get("glyph_code"):
                        continue
                    key = system_key(payload)
                    if key not in self._enqueued_keys:
                        self._enqueued_keys.add(key)
                        self._upload_q.put(payload)
                        count += 1
            if count:
                self.state.update(batch_count=len(self._enqueued_keys))
                self.events.emit("SYNC", f"Recovered {count} unsent capture(s) from the "
                                         f"journal (previous session)")
        except OSError as e:
            logger.warning(f"journal reload failed: {e}")

    # ------------------------------------------------------ account plane

    def _on_pair(self, token):
        """Local API hands us a pairing token from the logged-in browser."""
        result = self.sync.handshake(token)
        profile = result.get("profile") or {}
        if result.get("key"):
            self.env["HAVEN_API_KEY"] = result["key"]
            save_env(str(self._env_path), self.env)
            self.events.emit("ACCOUNT", f"Key provisioned and saved to {ENV_FILENAME} "
                                        f"({result.get('key_prefix', '')}…)")
        self.state.update(username=profile.get("username"), linked=True)
        self.events.emit("ACCOUNT", f"Linked to Haven profile '{profile.get('username')}'")
        return {"status": "ok", "profile": profile}

    def _heartbeat_loop(self):
        while not self._stop.wait(30):
            if not self.sync.api_key:
                continue
            try:
                self.sync.heartbeat({
                    "version": __version__,
                    "hooks_bound": self.state.hooks_bound,
                    "hooks_expected": self.state.hooks_expected,
                    "deps_ok": self.state.deps_ok,
                    "last_capture_at": self.state.last_capture_at,
                })
            except SyncError as e:
                self.events.emit("HEALTH", f"Heartbeat failed: {e}", level="warning",
                                 coalesce_key="hb-fail")

    def _command_loop(self):
        while not self._stop.wait(5):
            if not self.sync.api_key:
                continue
            try:
                commands = self.sync.poll_commands()
            except SyncError:
                continue
            acked = [cmd["id"] for cmd in commands]
            if acked:
                # Ack BEFORE acting: a reload replaces this loop, and the new
                # instance must not re-poll and re-run the same command.
                try:
                    self.sync.ack_commands(acked)
                except SyncError:
                    pass
                acked = []
            for cmd in commands:
                name = cmd.get("command")
                if name == "sync_now":
                    if self._flush_current_system(force=True, reason="website Sync Now"):
                        self.events.emit("SYNC", "Sync Now: current system staged")
                    else:
                        self.events.emit("SYNC", "Sync Now: nothing to stage yet "
                                                 "(no captured system in memory)",
                                         level="warning")
                elif name == "refresh_mod":
                    self._reload_self()              # real pyMHF reload, state preserved
                    return                           # this instance's loop ends here
                elif name == "refresh_adjectives":
                    self._refresh_requested = True   # applied on next APPVIEW (game thread)
                    self.events.emit("SESSION", "Adjective refresh queued — applies next "
                                                "time you enter game view")
                elif name == "clear_batch":
                    drained = 0
                    try:
                        while True:
                            self._upload_q.get_nowait()
                            drained += 1
                    except queue.Empty:
                        pass
                    self._batch_systems[:] = []
                    self._enqueued_keys.clear()
                    with self._journal_lock:
                        try:
                            self._journal_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    self.state.update(batch_count=0)
                    self.events.emit("SYNC", f"Batch cleared by website command "
                                             f"({drained} unsent dropped)")
                else:
                    self.events.emit("SESSION", f"Unknown command '{name}' ignored",
                                     level="warning")
            if acked:
                try:
                    self.sync.ack_commands(acked)
                except SyncError:
                    pass
