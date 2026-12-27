"""
Active-window focus monitor for Direct Drive FFB safety.

Detects when the currently running sim loses window focus (Alt-Tab, Super,
clicking another monitor) so FanaLinux can immediately drop wheelbase FF to 0%
and prevent violent wheel snaps, then smoothly restore FF on focus return.

Primary backend: `xprop -spy -root _NET_ACTIVE_WINDOW` (event-driven, <10 ms
latency, works on X11 as well as GNOME/KDE Wayland for all Proton/Wine sims
running via Xwayland). Falls back to `hyprctl` / `swaymsg` on wlroots Wayland.
Never false-triggers when a game has no visible window yet or on unsupported
compositors.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable

logger = logging.getLogger("fanalinux.focus_monitor")

_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_PID_RE = re.compile(r"=\s*(\d+)")


def parse_active_window_id(output: str) -> int | None:
    """Parse hex window ID from `xprop -root _NET_ACTIVE_WINDOW` output."""
    if not output or "not found" in output:
        return None
    m = _HEX_RE.search(output)
    return int(m.group(0), 16) if m else None


def parse_client_list(output: str) -> list[int]:
    """Parse list of hex window IDs from `xprop -root _NET_CLIENT_LIST` output."""
    if not output or "not found" in output:
        return []
    return [int(tok, 16) for tok in _HEX_RE.findall(output)]


def parse_wm_pid(output: str) -> int | None:
    """Parse PID from `xprop -id <wid> _NET_WM_PID` output."""
    if not output or "not found" in output:
        return None
    m = _PID_RE.search(output)
    return int(m.group(1)) if m else None


def _proc_ancestors(pid: int, max_depth: int = 8) -> set[int]:
    """Return {pid, ppid, ...} by reading /proc/<pid>/stat."""
    seen: set[int] = set()
    cur = pid
    for _ in range(max_depth):
        if cur <= 1 or cur in seen:
            break
        seen.add(cur)
        try:
            with open(f"/proc/{cur}/stat", encoding="utf-8", errors="ignore") as f:
                stat = f.read()
            rparen = stat.rfind(")")
            if rparen < 0:
                break
            fields = stat[rparen + 2:].split()
            if len(fields) < 2:
                break
            cur = int(fields[1])
        except (OSError, ValueError):
            break
    return seen


def _pid_matches_game(window_pid: int | None, game_pid: int) -> bool:
    """True when window_pid is game_pid or a child/descendant of game_pid."""
    if window_pid is None or game_pid <= 0:
        return False
    if window_pid == game_pid:
        return True
    return game_pid in _proc_ancestors(window_pid)


class GameFocusMonitor:
    """Tracks whether the active sim's window currently has focus."""

    def __init__(self, on_focus_changed: Callable[[bool], None] | None = None):
        self.on_focus_changed = on_focus_changed
        self._lock = threading.Lock()
        self._target_pid: int | None = None
        self._last_focused: bool | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._display = os.environ.get("DISPLAY") or ":0"
        self._xprop = shutil.which("xprop")
        self._hyprctl = shutil.which("hyprctl")
        self._swaymsg = shutil.which("swaymsg")

    def set_target_pid(self, pid: int | None) -> None:
        """Start monitoring focus for `pid`, or stop monitoring when `None`."""
        with self._lock:
            if pid == self._target_pid and (pid is None or (self._thread and self._thread.is_alive())):
                return
            self._stop_locked()
            self._target_pid = pid
            self._last_focused = None
            if pid is None:
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, args=(pid,), daemon=True, name="GameFocusMonitor",
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop any running focus watcher and clean up subprocesses."""
        with self._lock:
            self._target_pid = None
            self._last_focused = None
            self._stop_locked()

    def _stop_locked(self) -> None:
        self._stop_event.set()
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        t, self._thread = self._thread, None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)

    def _emit_focus(self, target_pid: int, focused: bool) -> None:
        cb = None
        with self._lock:
            if self._target_pid != target_pid or self._last_focused is focused:
                return
            self._last_focused = focused
            cb = self.on_focus_changed
        if cb:
            try:
                cb(focused)
            except Exception as e:
                logger.debug(f"Focus callback error: {e}")

    def _xprop_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.setdefault("DISPLAY", self._display)
        return env

    def _query_window_pid(self, wid: int) -> int | None:
        if not self._xprop or wid <= 0:
            return None
        try:
            r = subprocess.run(
                [self._xprop, "-id", hex(wid), "_NET_WM_PID"],
                capture_output=True, text=True, timeout=0.5, env=self._xprop_env(),
            )
            return parse_wm_pid(r.stdout) if r.returncode == 0 else None
        except Exception:
            return None

    def _find_game_windows(self, target_pid: int) -> set[int]:
        if not self._xprop:
            return set()
        try:
            r = subprocess.run(
                [self._xprop, "-root", "_NET_CLIENT_LIST"],
                capture_output=True, text=True, timeout=0.5, env=self._xprop_env(),
            )
            if r.returncode != 0:
                return set()
        except Exception:
            return set()
        wids = set()
        for wid in parse_client_list(r.stdout):
            if _pid_matches_game(self._query_window_pid(wid), target_pid):
                wids.add(wid)
        return wids

    def _run(self, target_pid: int) -> None:
        if self._xprop and (os.environ.get("DISPLAY") or os.path.exists("/tmp/.X11-unix/X0")):
            if self._run_xprop_spy(target_pid):
                return
        if self._hyprctl and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            self._run_wlroots_poll(target_pid, "hyprland")
        elif self._swaymsg and os.environ.get("SWAYSOCK"):
            self._run_wlroots_poll(target_pid, "sway")

    def _run_xprop_spy(self, target_pid: int) -> bool:
        """Event-driven X11/Xwayland focus spy via `xprop -spy`."""
        try:
            proc = subprocess.Popen(
                [self._xprop, "-spy", "-root", "_NET_ACTIVE_WINDOW"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1, env=self._xprop_env(),
            )
        except OSError:
            return False

        with self._lock:
            if self._stop_event.is_set() or self._target_pid != target_pid:
                proc.terminate()
                return True
            self._proc = proc

        game_wids: set[int] = set()
        last_scan = 0.0
        saw_output = False

        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if self._stop_event.is_set():
                    break
                saw_output = True
                active_wid = parse_active_window_id(line)
                if active_wid is None:
                    continue

                # Fast path: check active window PID directly first.
                active_pid = self._query_window_pid(active_wid) if active_wid else None
                if _pid_matches_game(active_pid, target_pid):
                    game_wids.add(active_wid)
                    self._emit_focus(target_pid, True)
                    continue

                # Active window is NOT the game: refresh client list if needed so we
                # only mute when the game actually has a mapped X11/Xwayland window.
                now = time.monotonic()
                if not game_wids or (now - last_scan) >= 1.5:
                    game_wids = self._find_game_windows(target_pid)
                    last_scan = now

                if game_wids:
                    self._emit_focus(target_pid, False)
        except Exception as e:
            logger.debug(f"xprop focus spy stopped: {e}")
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                pass
            with self._lock:
                if self._proc is proc:
                    self._proc = None
        return saw_output

    def _run_wlroots_poll(self, target_pid: int, backend: str) -> None:
        """Fallback focus polling for native Wayland Hyprland/Sway sessions."""
        saw_game = False
        while not self._stop_event.is_set():
            focused_pid = self._query_wlroots_active_pid(backend)
            if focused_pid is not None:
                is_game = _pid_matches_game(focused_pid, target_pid)
                if is_game:
                    saw_game = True
                if saw_game:
                    self._emit_focus(target_pid, is_game)
            self._stop_event.wait(0.25)

    def _query_wlroots_active_pid(self, backend: str) -> int | None:
        try:
            if backend == "hyprland" and self._hyprctl:
                r = subprocess.run([self._hyprctl, "activewindow", "-j"], capture_output=True, text=True, timeout=0.5)
                if r.returncode == 0 and r.stdout.strip():
                    pid = json.loads(r.stdout).get("pid")
                    return int(pid) if pid is not None else None
            elif backend == "sway" and self._swaymsg:
                r = subprocess.run([self._swaymsg, "-t", "get_tree"], capture_output=True, text=True, timeout=0.5)
                if r.returncode == 0 and r.stdout.strip():
                    return self._find_sway_focused_pid(json.loads(r.stdout))
        except Exception:
            pass
        return None

    @classmethod
    def _find_sway_focused_pid(cls, node: dict) -> int | None:
        if node.get("focused") and node.get("pid"):
            return int(node["pid"])
        for key in ("nodes", "floating_nodes"):
            for child in node.get(key) or ():
                pid = cls._find_sway_focused_pid(child)
                if pid is not None:
                    return pid
        return None
