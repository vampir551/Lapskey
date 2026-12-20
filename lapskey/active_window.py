"""Track the active window program without xdotool / X11.

KWin has no non-interactive "what is focused" method on Wayland, but its
scripting API exposes ``workspace.activeWindow`` and the ``windowActivated``
signal.  We load a tiny KWin script which calls a session D-Bus method every
time the active window changes; a small service thread receives those updates.

Tracking is optional: if KWin scripting or D-Bus python modules are missing,
the daemon logs a warning and auto mode simply keeps working everywhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from . import config as config_mod
from .util import LapsKeyError, decode, run_command, which

log = logging.getLogger(__name__)

SERVICE_NAME = "org.lapskey.ActiveWindow"
OBJECT_PATH = "/ActiveWindow"
INTERFACE = "org.lapskey.ActiveWindow"
KWIN_PLUGIN = "lapskey-active-window"

KWIN_SCRIPT = r"""
// LapSKey active window reporter.
// Keep everything as strings so callDBus has a stable signature.
var lapskeyService = "org.lapskey.ActiveWindow";
var lapskeyPath = "/ActiveWindow";
var lapskeyInterface = "org.lapskey.ActiveWindow";

function lapskeyReport(win) {
    var cls = "";
    var name = "";
    var desktop = "";
    var pid = "0";
    var caption = "";
    if (win) {
        try {
            cls = String(win.resourceClass || "");
            name = String(win.resourceName || "");
            desktop = String(win.desktopFileName || "");
            pid = String(win.pid || 0);
            caption = String(win.caption || "");
        } catch (e) {
            // A window can disappear while properties are read.
        }
    }
    try {
        callDBus(
            lapskeyService,
            lapskeyPath,
            lapskeyInterface,
            "Update",
            cls,
            name,
            desktop,
            pid,
            caption
        );
    } catch (e) {
        // D-Bus service may still be starting or the daemon stopped.
    }
}

function lapskeyReportWindows() {
    try {
        var list = workspace.windowList();
        var arr = [];
        for (var i = 0; i < list.length; i++) {
            var w = list[i];
            if (!w || w.deleted || w.desktopWindow || w.dock || w.splash ||
                w.notification || w.tooltip || w.popupWindow || w.menu ||
                w.dropdownMenu || w.appletPopup || w.onScreenDisplay) {
                continue;
            }
            var cls = String(w.resourceClass || "");
            var desktop = String(w.desktopFileName || "");
            if (!cls && !desktop) {
                continue;
            }
            arr.push({
                cls: cls,
                name: String(w.resourceName || ""),
                desktop: desktop,
                pid: Number(w.pid || 0),
                caption: String(w.caption || "")
            });
        }
        callDBus(
            lapskeyService,
            lapskeyPath,
            lapskeyInterface,
            "UpdateWindows",
            JSON.stringify(arr)
        );
    } catch (e) {
        // Window list is best-effort; active window tracking still works.
    }
}

lapskeyReport(workspace.activeWindow);
lapskeyReportWindows();
workspace.windowActivated.connect(function(win) {
    lapskeyReport(win);
});
workspace.windowAdded.connect(function(win) {
    lapskeyReportWindows();
});
workspace.windowRemoved.connect(function(win) {
    lapskeyReportWindows();
});
"""


def app_variants(value: str) -> set[str]:
    """Lower-case aliases used to match a config entry to a window."""
    if not isinstance(value, str):
        return set()
    raw = value.strip().lower().rsplit("/", 1)[-1]
    if not raw:
        return set()
    result = {raw}
    if raw.endswith(".desktop"):
        stem = raw[: -len(".desktop")]
        if stem:
            result.add(stem)
            if "." in stem:
                result.add(stem.rsplit(".", 1)[-1])
    for item in list(result):
        compact = "".join(ch for ch in item if ch.isalnum())
        if compact:
            result.add(compact)
    return result


def _process_aliases(pid: int) -> set[str]:
    result: set[str] = set()
    if pid <= 0:
        return result
    proc = Path(f"/proc/{pid}")
    with contextlib.suppress(OSError):
        result |= app_variants(os.readlink(proc / "exe"))
    with contextlib.suppress(OSError):
        result |= app_variants((proc / "comm").read_text(encoding="utf-8", errors="ignore"))
    return result


@dataclass(frozen=True)
class ActiveWindow:
    resource_class: str = ""
    resource_name: str = ""
    desktop_file: str = ""
    pid: int = 0
    caption: str = ""
    identifiers: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        names: set[str] = set()
        for value in (self.resource_class, self.resource_name, self.desktop_file):
            names |= app_variants(value)
        names |= _process_aliases(self.pid)
        object.__setattr__(self, "identifiers", frozenset(names))

    @property
    def display_name(self) -> str:
        return (
            self.resource_class
            or self.resource_name
            or self.desktop_file
            or self.caption
            or "unknown"
        )

    def as_dict(self) -> dict:
        return {
            "resource_class": self.resource_class,
            "resource_name": self.resource_name,
            "desktop_file": self.desktop_file,
            "pid": self.pid,
            "caption": self.caption,
            "identifiers": sorted(self.identifiers),
        }


def is_excluded(active: ActiveWindow | None, patterns: Iterable[str]) -> bool:
    """True if the active program matches one of the exclusion entries."""
    if active is None or not patterns:
        return False
    names = active.identifiers
    if not names:
        return False
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        if names & app_variants(pattern):
            return True
    return False


@dataclass(frozen=True)
class AppEntry:
    name: str
    patterns: tuple[str, ...]
    aliases: frozenset[str]
    source: str  # running | installed | custom
    detail: str = ""


def _read_desktop_entry(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    in_entry = False
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return data
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            if stripped == "[Desktop Entry]":
                in_entry = True
                continue
            if in_entry:
                break
            continue
        if not in_entry or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        data[key.strip()] = value.strip()
    return data


def installed_apps(directories: Iterable[Path] | None = None) -> list[AppEntry]:
    if directories is None:
        dirs: list[Path] = [Path.home() / ".local/share/applications"]
        for base in os.environ.get(
            "XDG_DATA_DIRS", "/usr/local/share:/usr/share"
        ).split(":"):
            if base:
                dirs.append(Path(base) / "applications")
        dirs.extend(
            [
                Path.home() / ".local/share/flatpak/exports/share/applications",
                Path("/var/lib/flatpak/exports/share/applications"),
            ]
        )
    else:
        dirs = list(directories)
    result: list[AppEntry] = []
    seen_names: set[str] = set()
    seen_aliases: set[str] = set()
    skip_exec = {
        "env",
        "sh",
        "bash",
        "flatpak",
        "python",
        "python3",
        "java",
        "wine",
        "steam",
        "gtk-launch",
    }
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.desktop")):
            if path.name in seen_names:
                continue
            data = _read_desktop_entry(path)
            if not data:
                continue
            if data.get("Type", "Application") != "Application":
                continue
            if data.get("NoDisplay", "").lower() == "true":
                continue
            if data.get("Hidden", "").lower() == "true":
                continue
            name = (
                data.get("Name[ru]")
                or data.get("Name")
                or data.get("Name[en]")
                or path.stem
            ).strip()
            if not name:
                continue
            stem = path.name[: -len(".desktop")]
            patterns: list[str] = []
            startup = data.get("StartupWMClass", "").strip()
            if startup:
                patterns.append(startup)
            if stem and stem.lower() not in {p.lower() for p in patterns}:
                patterns.append(stem)
            if not startup:
                exec_line = data.get("Exec", "").strip()
                if exec_line:
                    token = exec_line.split()[0].strip("\"'")
                    base = Path(token).name
                    if (
                        base
                        and base not in skip_exec
                        and base.lower() not in {p.lower() for p in patterns}
                    ):
                        patterns.append(base)
            if not patterns:
                continue
            aliases: set[str] = set()
            for pattern in patterns:
                aliases |= app_variants(pattern)
            if not aliases:
                continue
            primary = patterns[0].lower()
            if primary in seen_aliases:
                continue
            seen_names.add(path.name)
            seen_aliases |= {p.lower() for p in patterns}
            result.append(
                AppEntry(
                    name=name,
                    patterns=tuple(patterns),
                    aliases=frozenset(aliases),
                    source="installed",
                    detail=stem,
                )
            )
    result.sort(key=lambda entry: entry.name.casefold())
    return result


def running_apps(windows: Iterable[dict]) -> list[AppEntry]:
    result: list[AppEntry] = []
    seen_aliases: set[str] = set()
    for window in windows:
        if not isinstance(window, dict):
            continue
        resource_class = str(window.get("resource_class") or "").strip()
        resource_name = str(window.get("resource_name") or "").strip()
        desktop_file = str(window.get("desktop_file") or "").strip()
        caption = str(window.get("caption") or "").strip()
        if resource_class.lower() in ("lapskey", "plasmashell"):
            continue
        pattern = resource_class or resource_name or desktop_file
        if not pattern:
            continue
        identifiers = window.get("identifiers")
        aliases: set[str] = set()
        if isinstance(identifiers, (list, tuple, set)):
            aliases = {str(item).lower() for item in identifiers if item}
        if not aliases:
            aliases = app_variants(pattern)
        if seen_aliases & aliases:
            continue
        seen_aliases |= aliases
        display = caption if caption and len(caption) <= 48 else pattern
        result.append(
            AppEntry(
                name=display,
                patterns=(pattern,),
                aliases=frozenset(aliases),
                source="running",
                detail=pattern,
            )
        )
    return result


def build_app_choices(
    running: Iterable[AppEntry],
    installed: Iterable[AppEntry],
    selected: Iterable[str],
) -> list[AppEntry]:
    running_list = list(running)
    running_aliases: set[str] = set()
    for entry in running_list:
        running_aliases |= set(entry.aliases)
    choices: list[AppEntry] = list(running_list)
    for entry in installed:
        if entry.aliases & running_aliases:
            continue
        choices.append(entry)
    matched: set[str] = set()
    for pattern in selected:
        if not isinstance(pattern, str) or not pattern.strip():
            continue
        variants = app_variants(pattern)
        if any(entry.aliases & variants for entry in choices):
            matched |= variants
            continue
        choices.append(
            AppEntry(
                name=pattern,
                patterns=(pattern,),
                aliases=frozenset(variants),
                source="custom",
                detail="вручную",
            )
        )
    return choices


class ActiveWindowTracker:
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_change: Callable[[ActiveWindow | None], None] | None = None,
    ) -> None:
        self.loop = loop
        self.on_change = on_change
        self.current_window: ActiveWindow | None = None
        self._windows: list[ActiveWindow] = []
        self.error: str | None = None
        self.service_running = False
        self.script_loaded = False

        self._state_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._glib_loop = None
        self._bus = None
        self._bus_name = None
        self._service_obj = None
        self._script_path: Path | None = None
        self._watch_task: asyncio.Task | None = None
        self._stopping = False
        self._gdbus = which("gdbus")

    # ------------------------------------------------------------- interface
    def current(self) -> ActiveWindow | None:
        with self._state_lock:
            return self.current_window

    def windows(self) -> list[ActiveWindow]:
        with self._state_lock:
            return list(self._windows)

    def excluded(self, patterns: Iterable[str]) -> bool:
        return is_excluded(self.current(), patterns)

    # ----------------------------------------------------------- DBus thread
    def _receive_update(
        self,
        resource_class: str,
        resource_name: str,
        desktop_file: str,
        pid: str,
        caption: str,
    ) -> None:
        try:
            pid_value = int(str(pid).strip() or "0")
        except (TypeError, ValueError):
            pid_value = 0
        active = ActiveWindow(
            resource_class=str(resource_class or ""),
            resource_name=str(resource_name or ""),
            desktop_file=str(desktop_file or ""),
            pid=pid_value,
            caption=str(caption or ""),
        )
        with self._state_lock:
            previous = self.current_window
            self.current_window = active
        if previous != active:
            log.debug(
                "active window: %s (%s), class=%r name=%r desktop=%r pid=%s",
                active.display_name,
                active.caption,
                active.resource_class,
                active.resource_name,
                active.desktop_file,
                active.pid,
            )
        if self.on_change is not None:
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.on_change, active)

    def _receive_windows(self, payload: str) -> None:
        import json

        try:
            raw = json.loads(str(payload or "[]"))
        except (TypeError, ValueError):
            return
        if not isinstance(raw, list):
            return
        windows: list[ActiveWindow] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            active = ActiveWindow(
                resource_class=str(item.get("cls") or ""),
                resource_name=str(item.get("name") or ""),
                desktop_file=str(item.get("desktop") or ""),
                pid=pid,
                caption=str(item.get("caption") or ""),
            )
            if active.identifiers:
                windows.append(active)
        with self._state_lock:
            self._windows = windows

    def _start_service_thread(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return self.service_running
        ready = threading.Event()

        def run() -> None:
            try:
                import dbus
                import dbus.service
                from dbus.mainloop.glib import DBusGMainLoop
                from gi.repository import GLib

                DBusGMainLoop(set_as_default=True)
                bus = dbus.SessionBus()
                bus_name = dbus.service.BusName(
                    SERVICE_NAME, bus, do_not_queue=True
                )
                tracker = self

                class _Service(dbus.service.Object):
                    @dbus.service.method(
                        INTERFACE, in_signature="sssss", out_signature=""
                    )
                    def Update(
                        self,
                        resource_class,
                        resource_name,
                        desktop_file,
                        pid,
                        caption,
                    ):
                        tracker._receive_update(
                            resource_class,
                            resource_name,
                            desktop_file,
                            pid,
                            caption,
                        )

                    @dbus.service.method(
                        INTERFACE, in_signature="s", out_signature=""
                    )
                    def UpdateWindows(self, payload):
                        tracker._receive_windows(payload)

                service = _Service(bus, OBJECT_PATH)
                glib_loop = GLib.MainLoop()
                with self._state_lock:
                    self._bus = bus
                    self._bus_name = bus_name
                    self._service_obj = service
                    self._glib_loop = glib_loop
                    self.service_running = True
                ready.set()
                glib_loop.run()
            except Exception as exc:  # noqa: BLE001 - optional feature
                with self._state_lock:
                    self.error = f"active-window D-Bus service: {exc}"
                    self.service_running = False
                ready.set()
            finally:
                with self._state_lock:
                    service_obj = self._service_obj
                    self.service_running = False
                if service_obj is not None:
                    with contextlib.suppress(Exception):
                        service_obj.remove_from_connection()

        self._thread = threading.Thread(
            target=run, name="lapskey-active-window", daemon=True
        )
        self._thread.start()
        ready.wait(2.0)
        with self._state_lock:
            return self.service_running

    def _stop_service_thread(self) -> None:
        with self._state_lock:
            glib_loop = self._glib_loop
            self._glib_loop = None
        if glib_loop is not None:
            try:
                from gi.repository import GLib

                GLib.idle_add(lambda: (glib_loop.quit(), False)[1])
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        with self._state_lock:
            self._thread = None
            self._glib_loop = None
            self._bus = None
            self._bus_name = None
            self._service_obj = None

    # ------------------------------------------------------------- KWin script
    async def _kwin_call(self, method: str, *args: str) -> str:
        if not self._gdbus:
            raise LapsKeyError("gdbus не найден")
        rc, out, err = await run_command(
            [
                self._gdbus,
                "call",
                "--session",
                "--dest",
                "org.kde.KWin",
                "--object-path",
                "/Scripting",
                "--method",
                f"org.kde.kwin.Scripting.{method}",
                *args,
            ],
            timeout=2.0,
        )
        if rc != 0:
            raise LapsKeyError(decode(err) or f"KWin Scripting.{method} failed")
        return decode(out)

    async def _load_kwin_script(self) -> bool:
        if self._script_path is None:
            runtime = config_mod.runtime_dir()
            runtime.mkdir(parents=True, exist_ok=True)
            self._script_path = runtime / "lapskey-active-window.js"
        try:
            self._script_path.write_text(KWIN_SCRIPT, encoding="utf-8")
        except OSError as exc:
            self.error = f"cannot write active-window script: {exc}"
            log.warning("%s", self.error)
            return False
        with contextlib.suppress(LapsKeyError):
            await self._kwin_call("unloadScript", KWIN_PLUGIN)
        try:
            await self._kwin_call("loadScript", str(self._script_path), KWIN_PLUGIN)
            await self._kwin_call("start")
        except LapsKeyError as exc:
            self.error = f"KWin scripting: {exc}"
            self.script_loaded = False
            log.warning("active-window tracking unavailable: %s", exc)
            return False
        self.script_loaded = True
        return True

    async def _watch_script(self) -> None:
        while not self._stopping:
            await asyncio.sleep(15.0)
            if self._stopping:
                return
            try:
                raw = await self._kwin_call("isScriptLoaded", KWIN_PLUGIN)
            except LapsKeyError:
                continue
            if "true" not in raw.lower():
                log.info("active-window KWin script was unloaded; reloading")
                await self._load_kwin_script()

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> bool:
        self._stopping = False
        if not self._start_service_thread():
            if self.error is None:
                self.error = "не удалось запустить D-Bus сервис активного окна"
            log.warning(
                "active-window tracking unavailable (%s); app exclusions "
                "will not work",
                self.error,
            )
            return False
        ok = await self._load_kwin_script()
        if ok:
            self._watch_task = self.loop.create_task(self._watch_script())
            # Let the script report its initial window before status requests.
            await asyncio.sleep(0.05)
            log.info(
                "active-window tracking ready (current: %s)",
                self.current().display_name if self.current() else "unknown",
            )
        else:
            self._stop_service_thread()
        return ok

    async def stop(self) -> None:
        self._stopping = True
        if self._watch_task is not None:
            self._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._watch_task
            self._watch_task = None
        if self._gdbus and self.script_loaded:
            with contextlib.suppress(LapsKeyError):
                await self._kwin_call("unloadScript", KWIN_PLUGIN)
        self.script_loaded = False
        self._stop_service_thread()
        if self._script_path is not None:
            with contextlib.suppress(OSError):
                self._script_path.unlink()
            self._script_path = None
