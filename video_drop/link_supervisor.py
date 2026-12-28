"""One long-lived process that owns the phone link: tunnel, WDA runner, port forwards.

Why this exists (evidence from the reference iPhone 16 Pro Max):

* Windows logged the phone as "surprise removed" from the USB bus 35/137/84/11
  times a day over four days (Kernel-PnP event 1010), and every overnight
  "down" in .state/link-health.log lines up with one of those events to the
  second. Each re-enumeration kills the tunnel route, orphans the WDA runner,
  and forces a full bring-up. go-ios's own tunnel daemon notices the device
  leaving and re-creates the tunnel seconds after it returns, so the daemon must
  be LEFT ALONE across a USB drop; only the runner and forwards need restarting.
* Video surfaces (TikTok feed, Instagram Reels / reel editor, Threads autoplay)
  wedge WebDriverAgent: it accepts the connection and never answers. Putting
  SpringBoard in front releases it; restarting it on top of the stuck runner
  fails with XCTest error 103. So a wedge is never a restart.
* A tunnel whose route to the phone dies while the phone is still on the bus
  (seen with no USB event) cannot be re-negotiated by a new
  daemon either. Only a replug fixes it, so after one daemon restart the user
  is told to replug instead of the tunnel being killed in a loop.
* SideTap's ``up()`` decides from one 5s probe; a slow answer under load kills
  healthy tunnels. Here every restart needs consecutive failures across ticks,
  and a declared busy window (an upload or export in progress) stretches every
  threshold.
* A *pipe stall* (docs/link-root-cause.md, S1: lockdown, WDA and the tunnel all
  silent while usbmuxd still lists the phone) is named within a few
  ticks by three raw probes (``pipe_stall``), and a recovery ladder runs: wait a little, restart Apple Mobile Device
  Service, restart the phone's USB device node, each step verified by lockdown
  answering again, and only then the replug message. The two privileged steps
  go through the USB recovery helper (``usb_helper``), an on-demand SYSTEM task
  the installer registers once; without it the ladder says so and asks for the
  replug. Every step and its timing lands in link-events.jsonl.

The decision logic (``Decider``) is pure and driven by ``Observation`` values so
tests inject probes. ``Runner`` gathers observations from go-ios/WDA and applies
the actions. ``ensure_running`` spawns the runner fully detached so a posting
script, the app server, or the shell that started it can exit without taking
the link down. Status lives in ``.state/link-status.json`` (plain language for
the UI) and every decision in ``.state/link-events.jsonl``.

This is the ONLY code that starts or stops the go-ios processes. It drives
them through the vendored driver (``video_drop/phone``), whose pid files, logs
and shared WDA session live in ``.state/phone/`` beside these files.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from video_drop import TUNNEL_API_PORT, link_probe, win_process
from video_drop.link_probe import BLINK_DETAIL, RETURN_DETAIL

ROOT = Path(__file__).resolve().parent.parent
WDA_STATUS = "http://127.0.0.1:8100/status"
# SideTap's viewer, when a human runs it, listens here and heals the link on
# its own. It keeps its own state folder, so its pid file is invisible to us;
# the port is the one thing that says it is alive.
SIDETAP_VIEWER_PORT = 8770

STATUS_FILE = "link-status.json"
EVENTS_FILE = "link-events.jsonl"
BUSY_FILE = "phone-busy.json"
REQUEST_FILE = "link-request"
PID_FILE = "link-supervisor.pid"
# Held (OS file lock) by the one running supervisor for its whole life.
LOCK_FILE = "link-supervisor.lock"
LONG_REQUEST_FILE = "long-request"  # beside the driver's files: when the driver client expects its answer
LOG_DIR = "link-logs"
# A ready link is written down again every few seconds; an older "ready" is a supervisor that hangs.
STATUS_STALE = 60.0
# The longest honest step (mounting the developer image) is bounded at 180s.
HANG_SECONDS = 300.0
TICK_FAILURES = 12  # in a row; then a fresh process takes over
HEALTH_EVERY = 300.0


def state_dir() -> Path:
    return Path(os.environ.get("VIDEO_DROP_STATE", ROOT / ".state")).resolve()


# ---- observations and decisions --------------------------------------------


@dataclass(frozen=True)
class Observation:
    """One tick's view of the link. ``None`` means "not probed this tick"."""

    device_present: bool | None = None  # `ios list` sees the phone over USB
    tunnel_alive: bool = False  # tunnel daemon process is running
    tunnel_entry: bool = False  # `ios tunnel ls` lists an address + rsdPort
    tunnel_listening: bool | None = None  # the listed userspace port accepts connections (None: not probed)
    route_ok: bool | None = None  # an RSD round trip (`ios image list`) answered
    runwda_alive: bool = False  # `ios runwda` process is running
    forwards_alive: bool = False  # both `ios forward` processes are running
    wda: str = "down"  # "up" (answers), "wedged" (accepts, never answers), "down" (refused)
    activity_landed: bool = False  # another process landed a WDA action since the last tick
    busy: bool = False  # a script declared an upload/export in progress
    runner_error: str = ""  # last "Failed running WDA" error from runwda.log, when the runner is dead
    # The USB data pipe, from pipe_stall.probe_pipe: "ok" (lockdown or WDA answered over usbmux),
    # "stalled" (phone listed, lockdown AND WDA timed out), None (not probed: WDA was up, or the
    # phone is off the bus, or the probe could not tell). Only probed while WDA is not answering.
    pipe: str | None = None
    helper_available: bool = False  # the USB recovery helper on this PC may reconnect the phone's port
    helper_enables: bool = False  # it is installed, any version: enough to switch a disabled iPhone on again
    on_bus: bool | None = None  # Windows still has the phone's USB node (only probed while device_present is False)
    disabled: bool = False  # the phone's USB node is switched off in Windows (Device Manager)
    # Apple's number for this USB attachment. It goes up on every reconnect, so a changed number names a drop
    # that came and went between two looks.
    device_id: int | None = None
    direct: bool = False  # the driver answered over Apple's connection while the port forward did not
    runner_phase: str = ""  # from the runner's log: "waiting" (iOS holds it back), "running", "" (cannot tell)
    apple_down: bool = False  # Apple's USB program does not run at all


# What a dead runner's last error means for the person holding the phone.
RUNNER_HINTS = (
    ("enabling automation mode", "Unlock the phone and allow UI automation if iOS asks (enter the passcode on the phone)"),
    ("error 103", "The previous driver is still stuck on the phone: put it on the Home Screen, the link retries by itself"),
    ("lost connection to testmanagerd", "iOS stopped the input driver (video app pressure or a USB reset); restarting it"),
    ("DeviceLocked", "Unlock the phone; the link retries by itself"),
    ("expired", "The input driver's 7-day signature expired: re-sign WebDriverAgent in Sideloadly"),
    ("could not get pid", "If the phone says Untrusted Developer: Settings > General > VPN & Device Management > "
                          "your Apple ID > Trust"),
)

# What only a person can do, as one word for a waiting caller. "" means the link comes back by itself.
NEEDS_PLUG, NEEDS_UNLOCK, NEEDS_TRUST, NEEDS_SIGNING = "plug-in", "unlock", "trust", "sign"
NEEDS_CABLE, NEEDS_ENABLE = "replug", "enable"
RUNNER_NEEDS = (("enabling automation mode", NEEDS_UNLOCK), ("DeviceLocked", NEEDS_UNLOCK),
                ("expired", NEEDS_SIGNING), ("could not get pid", NEEDS_TRUST))


def runner_needs(error: str) -> str:
    lowered = error.lower()
    return next((need for needle, need in RUNNER_NEEDS if needle.lower() in lowered), "")


def runner_hint(error: str) -> str:
    lowered = error.lower()
    for needle, hint in RUNNER_HINTS:
        if needle.lower() in lowered:
            return hint
    return ""


@dataclass(frozen=True)
class Policy:
    # Windows has the phone, Apple's USB program does not list it. After `lost_grace` a person is asked to unlock
    # it, because iOS holds USB data back until then. Restarting Apple's program made a phone it still listed
    # disappear 6 times out of 6, so it happens only here, only after that wait, and once per loss; then the
    # port is reconnected once; then only a replug is left.
    lost_grace: float = 12.0
    lost_unlock_wait: float = 120.0
    lost_restart_wait: float = 45.0
    lost_reset_wait: float = 60.0
    enable_interval: float = 35.0  # the USB helper takes one request every 30s
    enable_tries: int = 3
    # iOS kills the WDA runner ~39s after a video surface wedges it (10:47:40 ->
    # 10:48:18 and 11:24:32 -> 11:25:11, tunnel healthy both times).
    # The Home press has to land well inside that, so the tick is short, WDA is
    # probed first, and two silent probes (~10s) are enough. SideTap's viewer
    # gates at 45s, which is too late.
    tick: float = 5.0
    # While the link is coming back every look is cheap and every second is a second a post waits.
    fast_tick: float = 1.0
    # False when somebody else owns the tunnel daemon (an admin-terminal kernel
    # `ios tunnel start`, or pymobiledevice3's tunneld): the supervisor then reads
    # it, adopts it, and never starts, refreshes or kills it. A dead external
    # tunnel is reported, not repaired (docs/link-root-cause.md, experiment A/B).
    manage_tunnel: bool = True
    wda_timeout: float = 4.0
    route_failures: int = 3  # consecutive dead route probes before the route counts as dead
    # A dead route with the phone still on the bus has followed a heavy transcode
    # (Edits 4K export, TikTok editor) every time; the
    # phone-side endpoint may be starved rather than gone, and whether it recovers
    # on its own is untested. Leave the daemon alone this long before the one restart.
    route_dead_grace: float = 300.0
    wedged_ticks: int = 2  # consecutive silent probes before pressing Home (~10s)
    busy_multiplier: int = 3  # route/entry thresholds are this much longer while busy (never the wedge one)
    # Seconds a live daemon gets to list a tunnel. It needs about 3; after a failed try go-ios itself
    # waits 30s, then 60s, 120s, 240s, 300s, and only a new daemon starts that count again.
    entry_grace: float = 45.0
    entry_ticks: int = 3  # ticks past the grace without an entry before a restart
    wda_start_grace: float = 90.0  # seconds a fresh runner gets before it counts as dead
    # The runner's log says it runs: the driver answers 2-6s later (132 starts: median 7s from the launch).
    running_grace: float = 25.0
    # iOS holds the runner back (locked, or asking for the passcode); it goes on by itself once a person acts,
    # and gives up after 60s. A normal start passes this point in under 3s.
    waiting_grace: float = 8.0
    direct_interval: float = 5.0  # between restarts of a port forward that no longer reaches a working driver
    direct_tries: int = 3
    return_settle: float = 10.0  # after a reconnect the old driver can still answer; it is about to die
    # iOS refuses to launch the driver (not trusted, signing ended). Each launch puts an alert on the phone.
    refused_after: int = 4
    refused_interval: float = 300.0
    replug_retry: float = 600.0  # a daemon restart costs nothing once the link is dead, so it is tried again
    release_interval: float = 45.0  # seconds between Home presses for one wedge (WDA answers ~20s after one)
    refresh_interval: float = 20.0  # seconds between per-device tunnel refreshes (go-ios DELETE /tunnel/{udid})
    refreshes_before_restart: int = 3  # refreshes that failed to bring the listener back before a daemon restart
    releases_before_restart: int = 2  # Home presses that failed to clear a wedge before restarting the runner
    tunnel_backoff: tuple[float, ...] = (20.0, 60.0, 180.0, 300.0)  # a daemon needs ~12s to negotiate
    runner_backoff: tuple[float, ...] = (3.0, 10.0, 30.0, 60.0)
    # The pipe-stall ladder (docs/usb-recovery-helper.md). A stall is called after this many
    # consecutive "stalled" pipe probes (lockdown and WDA both timed out, phone still listed);
    # the WDA probe ahead of it is 4s and the two raw probes 2s each, so three ticks is ~30s
    # of a silent pipe. Then: wait `stall_wait` for it to clear on its own, reconnect the phone's
    # USB port once and give it `stall_usb_verify` (Windows re-enumerates the port and usbmuxd
    # re-attaches), then replug. Apple's program is left alone: the phone is still listed.
    stall_probes: int = 3
    stall_wait: float = 30.0
    stall_usb_verify: float = 60.0


@dataclass
class Decision:
    state: str
    message: str
    actions: list[str] = field(default_factory=list)
    detail: str = ""
    ladder: dict | None = None  # the pipe-stall ladder's report, on the tick it ends (timings per step)
    needs: str = ""  # what only a person can do (NEEDS_*); "" while the link recovers by itself


READY = "ready"
UNPLUGGED = "unplugged"
STARTING = "starting"
WAITING_TUNNEL = "waiting-tunnel"
RECOVERING_TUNNEL = "recovering-tunnel"
RECOVERING_RUNNER = "recovering-runner"
WEDGED = "wedged"
NEEDS_REPLUG = "needs-replug"
EXTERNAL_TUNNEL_DOWN = "external-tunnel-down"
PIPE_STALL = "pipe-stall"  # the ladder's first step: waiting for the stall to clear by itself
PIPE_STALL_USB = "pipe-stall-usb"  # reconnecting the phone's USB port through the helper

FAST_STATES = (STARTING, UNPLUGGED, WAITING_TUNNEL, RECOVERING_TUNNEL, RECOVERING_RUNNER)

TUNNEL_MODES = ("userspace", "kernel", "pmd3")

# The ladder's steps in order; "failed" is the terminal one (the replug message).
LADDER_STEPS = ("wait", "usb", "failed")
HELPER_HINT = ("The app could not reconnect the port by itself because the USB recovery helper is missing or out of date: "
               "run scripts\\install_windows.ps1 -InstallUsbHelper once (it asks for administrator rights).")

MESSAGES = {
    PIPE_STALL: "Phone link paused: the phone's USB data link stopped answering while it stays plugged in. "
                "Unlock the iPhone; waiting a moment in case it clears…",
    PIPE_STALL_USB: "Phone link paused: resetting the phone's USB port (like a replug, without touching the "
                    "cable)…",
    EXTERNAL_TUNNEL_DOWN: "The externally started tunnel is not answering: restart it in its admin terminal "
                          "(or replug the phone). The supervisor never touches an adopted tunnel",
    READY: "Phone link ready",
    UNPLUGGED: "Phone not detected over USB. Check the cable; the link resumes by itself when it returns",
    STARTING: "Phone link starting",
    WAITING_TUNNEL: "Phone link paused: waiting for the phone to answer over USB. Recovering…",
    RECOVERING_TUNNEL: "Phone link paused: restarting the USB tunnel. Recovering…",
    RECOVERING_RUNNER: "Phone link paused: restarting the input driver on the phone. Recovering…",
    WEDGED: "Phone link paused: an app with playing video is holding the driver. Returning to the Home Screen…",
    NEEDS_REPLUG: "Unplug and replug the phone: its USB link stopped answering and only a replug restores it",
}


LOST_MESSAGE = "Phone link paused: the phone is plugged in, but Apple's USB program does not list it yet. Recovering…"
LOST_UNLOCK = ("Unlock the iPhone: it is plugged in, but it holds its USB data back until it is unlocked. "
               "The link resumes by itself")
LOST_RESTARTING = "Phone link paused: restarting Apple's USB program once, so that it looks for the phone again…"
LOST_REPLUG = ("Unplug the iPhone, plug it in again and unlock it: Apple's USB program does not find it. "
               "If that does not help, restart the PC")
LOCKED_MESSAGE = ("Phone link paused: unlock the iPhone. If it asks for the passcode to allow UI automation, "
                  "type it on the phone")
DISABLED_MESSAGE = "Phone link paused: the iPhone is switched off in Windows. Switching it on again…"
DISABLED_BY_HAND = ("The iPhone is switched off in Windows. Open Device Manager > Universal Serial Bus devices, "
                    "right-click Apple Mobile Device USB Composite Device and choose Enable device")


class Decider:
    """Turns observations into actions. Holds only counters; never touches the phone."""

    def __init__(self, policy: Policy | None = None, clock=time.monotonic):
        self.policy = policy or Policy()
        self.clock = clock
        self.state = STARTING
        self.lost_since: float | None = None
        # Each repair runs once per loss. Only a driver that answered again ends a loss: the port reconnect itself
        # makes the phone leave and return, which must not earn another try.
        self.apple_restarted_at: float | None = None
        self.port_reset_at: float | None = None
        self.route_failures = 0
        self.route_dead_since: float | None = None
        self.last_route_ok: bool | None = None
        self.tunnel_refreshes = 0
        self.next_refresh = 0.0
        self.stale_ticks = 0
        self.entry_misses = 0
        self.wedged_ticks = 0
        self.releases = 0
        self.last_release_at: float | None = None
        self.started_at = clock()
        self.tunnel_starts = 0  # drives the backoff; reset when the route answers
        self.outage_restarts = 0  # daemon restarts for the current dead route; one, then "replug"
        self.tunnel_started_at: float | None = None
        self.next_tunnel_start = 0.0
        self.runner_restarts = 0
        self.runner_started_at: float | None = None
        self.next_runner_start = 0.0
        self.device_returned_at: float | None = None
        self.device_seen = True
        self.device_id: int | None = None
        self.usb_returned_at: float | None = None
        self.next_enable = 0.0
        self.enables = 0
        self.stale_since: float | None = None
        self.next_direct = 0.0
        self.direct_restarts = 0
        self.replug_since: float | None = None
        # The pipe-stall ladder: consecutive stalled probes, when the stall began, and the
        # ladder's own record ({"step", "since", "sent", "result", "steps": [...]}) while it runs.
        self.stall_ticks = 0
        self.stall_since: float | None = None
        self.ladder: dict | None = None
        self.stall_reports: list[dict] = []  # every finished ladder, newest last (the runner logs them)

    # -- bookkeeping the runner reports back ---------------------------------

    def ladder_step_result(self, ok: bool | None, detail: str = "") -> None:
        """The runner ran a ladder step through the helper. ``False`` skips the verification
        wait (the helper refused or failed, so there is nothing to wait for); ``None`` (no
        reply in time) and ``True`` both leave the verdict to lockdown answering."""
        if self.ladder is None:
            return
        self.ladder["result"] = "failed" if ok is False else "sent"
        self.ladder["result_detail"] = detail[:200]

    def tunnel_started(self) -> None:
        now = self.clock()
        self.tunnel_started_at = now
        self.entry_misses = 0
        self.route_failures = 0
        backoff = self.policy.tunnel_backoff[min(self.tunnel_starts, len(self.policy.tunnel_backoff) - 1)]
        self.tunnel_starts += 1
        self.next_tunnel_start = now + backoff

    def retry_now(self) -> None:
        """A flow or a person asked: whatever was waiting out a backoff is tried on the next look."""
        self.next_runner_start = 0.0

    def route_failed(self) -> None:
        """A runner start found the route dead: hold further starts until a probe answers."""
        self.last_route_ok = False
        if self.route_dead_since is None:
            self.route_dead_since = self.clock()

    def runner_started(self) -> None:
        now = self.clock()
        self.runner_started_at = now
        self.wedged_ticks = 0
        self.releases = 0
        backoff = self.policy.runner_backoff[min(self.runner_restarts, len(self.policy.runner_backoff) - 1)]
        self.runner_restarts += 1
        self.next_runner_start = now + backoff

    def released(self) -> None:
        self.last_release_at = self.clock()
        self.releases += 1
        self.wedged_ticks = 0

    # -- the decision ----------------------------------------------------------

    def _scale(self, threshold: int, busy: bool) -> int:
        return threshold * self.policy.busy_multiplier if busy else threshold

    def step(self, obs: Observation) -> Decision:
        now = self.clock()
        policy = self.policy

        if obs.device_present is None and not self.device_seen:
            # Apple's program did not answer: that says nothing new about a phone that was gone.
            return Decision(UNPLUGGED, MESSAGES[UNPLUGGED], detail="Apple's USB program does not answer",
                            needs=NEEDS_PLUG)
        if obs.device_present is False:
            if self.device_seen:
                self.device_seen = False
            self.route_failures = self.entry_misses = self.wedged_ticks = 0
            self.outage_restarts = self.tunnel_starts = 0
            # A USB device-node restart re-enumerates the phone, so a short absence during that
            # step is the step working, not a replug; any other absence ends the stall.
            if not (self.ladder and self.ladder["step"] == "usb"):
                self._end_stall()
            self.state = UNPLUGGED
            if obs.disabled:
                if not obs.helper_enables or self.enables >= policy.enable_tries and now >= self.next_enable:
                    return Decision(UNPLUGGED, DISABLED_BY_HAND, detail="disabled in Windows", needs=NEEDS_ENABLE)
                actions = []
                if now >= self.next_enable:
                    self.next_enable = now + policy.enable_interval
                    self.enables += 1
                    actions = ["enable_iphone"]
                return Decision(UNPLUGGED, DISABLED_MESSAGE, actions, detail="disabled in Windows")
            if not obs.on_bus:
                self.lost_since = None
                return Decision(UNPLUGGED, MESSAGES[UNPLUGGED], needs=NEEDS_PLUG)
            return self._lost(now, obs)
        self.lost_since = None
        self.enables = 0
        blinked = (self.device_seen and None not in (obs.device_id, self.device_id)
                   and obs.device_id != self.device_id)
        if obs.device_id is not None:
            self.device_id = obs.device_id
        returned = not self.device_seen or blinked
        if returned:
            # The phone just came back. go-ios's daemon re-creates the tunnel on
            # its own; give it the full grace before judging the entry.
            self.device_seen = True
            self.device_returned_at = self.usb_returned_at = now
            self.direct_restarts = 0
            self.next_runner_start = 0.0
            self.entry_misses = 0
            self.route_failures = 0
            self.outage_restarts = self.tunnel_starts = 0
            self.runner_restarts = 0
        stall = self._pipe_stall(now, obs)
        if stall is not None:
            return stall
        if returned:
            self.state = WAITING_TUNNEL
            # `ios forward` is bound to the USB connection the phone just dropped; a forward from
            # before the drop accepts locally and never reaches the phone.
            return Decision(WAITING_TUNNEL, MESSAGES[WAITING_TUNNEL], ["start_forwards"],
                            detail=BLINK_DETAIL if blinked else RETURN_DETAIL)

        if not obs.tunnel_alive:
            if not policy.manage_tunnel:
                self.state = EXTERNAL_TUNNEL_DOWN
                return Decision(EXTERNAL_TUNNEL_DOWN, MESSAGES[EXTERNAL_TUNNEL_DOWN],
                                detail="external tunnel daemon not running")
            if now >= self.next_tunnel_start:
                self.state = RECOVERING_TUNNEL
                return Decision(RECOVERING_TUNNEL, MESSAGES[RECOVERING_TUNNEL], ["start_tunnel"],
                                detail="tunnel daemon not running")
            self.state = RECOVERING_TUNNEL
            return Decision(RECOVERING_TUNNEL, MESSAGES[RECOVERING_TUNNEL], detail="waiting out tunnel backoff")

        answering = obs.wda == "up" and obs.runwda_alive
        if answering and self._settling(now):
            self.state = WAITING_TUNNEL
            return Decision(WAITING_TUNNEL, MESSAGES[WAITING_TUNNEL],
                            detail="the driver from before the reconnect still answers; waiting for it to end")
        if not obs.tunnel_entry and answering:
            # The runner lives on this tunnel, so an answering driver proves it. All nine daemon restarts made
            # on a missing entry while the driver answered killed a working link.
            self.entry_misses = 0
            return self._ready("the tunnel list is silent; the driver answers")
        if not obs.tunnel_entry:
            since = max(filter(None, (self.tunnel_started_at, self.device_returned_at)), default=self.started_at)
            if now - since < policy.entry_grace:
                self.state = WAITING_TUNNEL
                return Decision(WAITING_TUNNEL, MESSAGES[WAITING_TUNNEL], detail="daemon still negotiating")
            self.entry_misses += 1
            if self.entry_misses >= self._scale(policy.entry_ticks, obs.busy):
                return self._tunnel_dead(now, "daemon never listed a tunnel")
            self.state = WAITING_TUNNEL
            return Decision(WAITING_TUNNEL, MESSAGES[WAITING_TUNNEL],
                            detail=f"no tunnel entry ({self.entry_misses})")
        self.entry_misses = 0

        # A working WDA means the runner's testmanagerd link through this tunnel is alive: a refused
        # probe then is noise, and refreshing kills a working runner.
        stale = obs.tunnel_listening is False and obs.wda != "up"
        self.stale_ticks = self.stale_ticks + 1 if stale else 0
        self.stale_since = (self.stale_since if self.stale_since is not None else now) if stale else None
        if stale and self.stale_ticks >= 2 and now - self.stale_since >= policy.tick:
            # go-ios keeps a tunnel record after its userspace listener dies (seen after a
            # replug: port 60107 listed, nothing listening). The daemon's own
            # per-device refresh rebuilds it in under 5s; killing the daemon does not help.
            if not policy.manage_tunnel:
                return self._tunnel_dead(now, "tunnel listed but its port refuses connections")
            if self.tunnel_refreshes >= policy.refreshes_before_restart:
                return self._tunnel_dead(now, "tunnel listener stayed dead after refreshes")
            if now >= self.next_refresh:
                self.tunnel_refreshes += 1
                self.next_refresh = now + policy.refresh_interval
                self.state = RECOVERING_TUNNEL
                return Decision(RECOVERING_TUNNEL, MESSAGES[RECOVERING_TUNNEL], ["refresh_tunnel"],
                                detail="tunnel listed but its port refuses connections")
            self.state = RECOVERING_TUNNEL
            return Decision(RECOVERING_TUNNEL, MESSAGES[RECOVERING_TUNNEL], detail="waiting for the refreshed tunnel")
        if obs.tunnel_listening is True or obs.wda == "up":
            self.tunnel_refreshes = 0

        if obs.route_ok is False:
            self.route_failures += 1
            self.last_route_ok = False  # holds runner starts; the daemon restart waits for the counters
            if self.route_dead_since is None:
                self.route_dead_since = now
            if self.route_failures >= self._scale(policy.route_failures, obs.busy):
                dead_for = now - self.route_dead_since
                if dead_for >= self._scale(policy.route_dead_grace, obs.busy):
                    return self._tunnel_dead(now, f"route dead for {self.route_failures} probes")
        elif obs.route_ok is True:
            self.route_failures = 0
            self.route_dead_since = None
            self.last_route_ok = True
            self.outage_restarts = self.tunnel_starts = 0
            if self.state in (NEEDS_REPLUG, EXTERNAL_TUNNEL_DOWN):
                self.state = STARTING

        if self.state in (NEEDS_REPLUG, EXTERNAL_TUNNEL_DOWN) and obs.wda != "up":
            return Decision(self.state, MESSAGES[self.state], needs=NEEDS_CABLE if self.state == NEEDS_REPLUG else "")

        # A forward that accepts the connection with no runner behind it looks
        # "wedged" (accepts, never answers) but is plainly down.
        wda = obs.wda if obs.runwda_alive else "down"

        if wda == "up":
            return self._ready()

        if obs.direct and obs.runwda_alive and self.direct_restarts < policy.direct_tries:
            # The driver works; only the port forward points at a USB connection that is gone.
            self.wedged_ticks = 0
            self.state = RECOVERING_RUNNER
            if now < self.next_direct:
                return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], detail="new port forward starting")
            self.next_direct = now + policy.direct_interval
            self.direct_restarts += 1
            return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], ["start_forwards"],
                            detail="the driver answers, the port forward does not reach it")
        since_start = None if self.runner_started_at is None else now - self.runner_started_at
        if (obs.runwda_alive and obs.runner_phase == "waiting" and since_start is not None
                and policy.waiting_grace <= since_start < policy.wda_start_grace):
            self.state = RECOVERING_RUNNER
            return Decision(RECOVERING_RUNNER, LOCKED_MESSAGE, detail="iOS holds the driver back until the phone is unlocked",
                            needs=NEEDS_UNLOCK)

        if wda == "wedged":
            if obs.activity_landed:
                # Someone else's action just went through: a busy queue, not a wedge.
                self.wedged_ticks = 0
                self.state = READY
                return Decision(READY, MESSAGES[READY], detail="busy, not wedged")
            if obs.pipe == "stalled":
                # The forward accepts and nothing answers because the whole USB pipe is silent, not
                # because an app holds the driver: a Home press (`ios launch`, through the tunnel)
                # would only hang. The ladder takes over once the stall is confirmed.
                self.state = WEDGED
                return Decision(WEDGED, MESSAGES[WEDGED],
                                detail=f"USB link silent too ({self.stall_ticks}); judging a pipe stall before pressing Home")
            self.wedged_ticks += 1
            # Busy does NOT stretch this one: the wedge happens inside a busy
            # window by construction, and the runner is lost 39s in either way.
            if self.wedged_ticks < policy.wedged_ticks:
                self.state = WEDGED
                return Decision(WEDGED, MESSAGES[WEDGED], detail=f"wedged ({self.wedged_ticks})")
            if self.releases >= policy.releases_before_restart and obs.runwda_alive:
                if now >= self.next_runner_start:
                    self.state = RECOVERING_RUNNER
                    return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], ["restart_runwda"],
                                    detail=f"wedge survived {self.releases} Home presses")
                self.state = RECOVERING_RUNNER
                return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], detail="waiting out runner backoff")
            if self.last_release_at is None or now - self.last_release_at >= policy.release_interval:
                self.state = WEDGED
                return Decision(WEDGED, MESSAGES[WEDGED], ["release_springboard"], detail="pressing Home")
            self.state = WEDGED
            return Decision(WEDGED, MESSAGES[WEDGED], detail="waiting for the Home press to release the driver")

        # WDA refused the connection: the runner or a forward is gone.
        actions: list[str] = []
        if not obs.forwards_alive:
            actions.append("start_forwards")
        if not obs.runwda_alive and self.last_route_ok is False:
            # The runner talks to testmanagerd through the tunnel; starting one
            # on a dead route just fails again and burns the backoff.
            self.state = WAITING_TUNNEL
            return Decision(WAITING_TUNNEL, MESSAGES[WAITING_TUNNEL], actions,
                            detail="runner not started: the phone's USB route is not answering")
        if not obs.runwda_alive:
            hint, needs = runner_hint(obs.runner_error), runner_needs(obs.runner_error)
            message = f"{MESSAGES[RECOVERING_RUNNER]} {hint}".strip() if hint else MESSAGES[RECOVERING_RUNNER]
            if "signature expired" in obs.runner_error:
                # Every launch of an expired driver puts an "is no longer available" alert on the phone.
                self.state = RECOVERING_RUNNER
                return Decision(RECOVERING_RUNNER, f"Phone link paused. {hint}", actions,
                                detail="not started until the driver is re-signed", needs=needs)
            start_at = self.next_runner_start
            if needs == NEEDS_TRUST and start_at and self.runner_restarts >= policy.refused_after:
                start_at = (self.runner_started_at or now) + policy.refused_interval
            self.state = RECOVERING_RUNNER
            if now >= start_at:
                actions.append("start_runwda")
                return Decision(RECOVERING_RUNNER, message, actions, detail=obs.runner_error or "runner not running",
                                needs=needs)
            return Decision(RECOVERING_RUNNER, message, actions, detail="waiting out runner backoff", needs=needs)
        started = self.runner_started_at
        grace = policy.running_grace if obs.runner_phase == "running" else policy.wda_start_grace
        if started is not None and now - started < grace:
            self.state = RECOVERING_RUNNER
            return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], actions, detail="runner still starting")
        if started is None:
            # Adopted a runner we did not start; give it one grace period.
            self.runner_started_at = now
            self.state = RECOVERING_RUNNER
            return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], actions, detail="adopted runner, waiting")
        if now >= self.next_runner_start:
            # A live runner that never answers is as often a stale forward as a stuck runner; both are cheap.
            if "start_forwards" not in actions:
                actions.append("start_forwards")
            actions.append("restart_runwda")
            self.state = RECOVERING_RUNNER
            return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], actions,
                            detail="runner alive but the driver never answered")
        self.state = RECOVERING_RUNNER
        return Decision(RECOVERING_RUNNER, MESSAGES[RECOVERING_RUNNER], actions, detail="waiting out runner backoff")

    def _lost(self, now: float, obs: Observation) -> Decision:
        """Windows has the phone, Apple's USB program does not list it: ask, one restart, one reconnect, replug."""
        policy = self.policy
        if self.lost_since is None:
            self.lost_since = now
        lost_for = now - self.lost_since
        detail = f"Windows has the phone, Apple's USB program does not list it ({lost_for:.0f}s)"
        if lost_for < policy.lost_grace:
            return Decision(UNPLUGGED, LOST_MESSAGE, detail=detail)
        # A program that does not run cannot list any phone, locked or not: start it without asking first.
        asked = lost_for >= policy.lost_grace + policy.lost_unlock_wait
        if self.apple_restarted_at is None:
            if not asked and not obs.apple_down:
                return Decision(UNPLUGGED, LOST_UNLOCK, detail=detail, needs=NEEDS_UNLOCK)
            self.apple_restarted_at = now
            return Decision(UNPLUGGED, LOST_RESTARTING, ["restart_apple_usb"], detail=detail,
                            needs=NEEDS_UNLOCK if asked else "")
        if not asked or now - self.apple_restarted_at < policy.lost_restart_wait:
            return Decision(UNPLUGGED, LOST_UNLOCK, detail=detail, needs=NEEDS_UNLOCK)
        if self.port_reset_at is None and obs.helper_available:
            self.port_reset_at = now
            return Decision(UNPLUGGED, MESSAGES[PIPE_STALL_USB], ["reset_port"], detail=detail, needs=NEEDS_UNLOCK)
        if self.port_reset_at is not None and now - self.port_reset_at < policy.lost_reset_wait:
            return Decision(UNPLUGGED, LOST_UNLOCK, detail=detail, needs=NEEDS_UNLOCK)
        return Decision(UNPLUGGED, LOST_REPLUG, detail=detail + "; every automatic step ran once", needs=NEEDS_CABLE)

    def _ready(self, detail: str = "") -> Decision:
        self.wedged_ticks = self.releases = self.runner_restarts = self.direct_restarts = 0
        self.apple_restarted_at = self.port_reset_at = None
        self.state = READY
        return Decision(READY, MESSAGES[READY], detail=detail)

    def _settling(self, now: float) -> bool:
        """The phone just reconnected and its driver has not been started again since."""
        back = self.usb_returned_at
        if back is None or now - back >= self.policy.return_settle:
            return False
        return self.runner_started_at is None or self.runner_started_at < back

    # -- the pipe-stall ladder ---------------------------------------------------

    def _end_stall(self) -> None:
        self.stall_ticks = 0
        self.stall_since = None
        self.ladder = None

    def _pipe_stall(self, now: float, obs: Observation) -> Decision | None:
        """Judge the USB data pipe; run the ladder while it is stalled. None = nothing to say."""
        probed_ok = obs.pipe == "ok"
        pipe_ok = probed_ok or obs.wda == "up"  # WDA answering through the forward rides the same pipe
        if probed_ok:
            # Lockdown answered: the route probe (`ios image list`, lockdown too) cannot be dead, so a
            # runner that died with the pipe healthy gets its cheap restart instead of a route hold.
            self.route_failures = 0
            self.route_dead_since = None
            self.last_route_ok = True
        if pipe_ok:
            self.stall_ticks = 0
            if self.ladder is None:
                self.stall_since = None
                if probed_ok and self.state == NEEDS_REPLUG:
                    self.state = STARTING  # the user replugged (or the pipe healed): judge the rest afresh
                return None
            report = self._stall_report(now, recovered=True)
            self._end_stall()
            self.entry_misses = self.route_failures = 0
            self.route_dead_since = None
            self.outage_restarts = self.tunnel_starts = self.runner_restarts = 0
            self.device_returned_at = now  # the daemon gets its full grace to relist the tunnel
            self.state = WAITING_TUNNEL
            # The forwards were bound to the connection that stalled; the runner is judged next tick.
            return Decision(WAITING_TUNNEL, MESSAGES[WAITING_TUNNEL], ["start_forwards"], detail=report["summary"],
                            ladder=report)
        if obs.pipe == "stalled":
            self.stall_ticks += 1
            if self.stall_since is None:
                self.stall_since = now
        if self.ladder is None:
            if obs.pipe != "stalled" or self.stall_ticks < self._scale(self.policy.stall_probes, obs.busy):
                return None
            self.ladder = {"step": "wait", "since": now, "sent": False, "steps": []}
        return self._ladder(now, obs)

    def _ladder_next(self, now: float, outcome: str) -> None:
        lad = self.ladder
        lad["steps"].append({"step": lad["step"], "seconds": round(now - lad["since"], 1), "outcome": outcome})
        lad["step"] = LADDER_STEPS[LADDER_STEPS.index(lad["step"]) + 1]
        lad["since"] = now
        lad["sent"] = False
        lad.pop("result", None)
        lad.pop("result_detail", None)

    def _stall_report(self, now: float, *, recovered: bool) -> dict:
        lad = self.ladder or {"step": "wait", "since": now, "steps": []}
        steps = list(lad["steps"])
        current = lad["step"]
        if recovered and current != "failed":
            steps.append({"step": current, "seconds": round(now - lad["since"], 1), "outcome": "lockdown answered"})
        by = next((s["step"] for s in reversed(steps) if s["outcome"] == "lockdown answered"), None)
        total = round(now - (self.stall_since if self.stall_since is not None else now), 1)
        if recovered:
            summary = (f"pipe stall cleared after {total:g}s: lockdown answered "
                       f"{steps[-1]['seconds']:g}s into step '{by}'" if by else f"pipe stall cleared after {total:g}s")
        else:
            summary = f"pipe stall not cleared after {total:g}s; automatic recovery failed"
        report = {"recovered": recovered, "recoveredBy": by, "stallSeconds": total, "steps": steps, "summary": summary}
        self.stall_reports.append(report)
        return report

    def _ladder(self, now: float, obs: Observation) -> Decision:
        policy = self.policy
        lad = self.ladder
        while True:
            step = lad["step"]
            elapsed = now - lad["since"]
            stalled_for = now - (self.stall_since if self.stall_since is not None else now)
            if step == "wait":
                limit = self._scale(policy.stall_wait, obs.busy)
                if elapsed < limit:
                    self.state = PIPE_STALL
                    return Decision(PIPE_STALL, MESSAGES[PIPE_STALL], needs=NEEDS_UNLOCK,
                                    detail=f"pipe stalled {stalled_for:g}s; waiting {elapsed:g}s of {limit:g}s")
                self._ladder_next(now, "did not clear on its own")
                continue
            if step == "usb":
                if not lad["sent"]:
                    if self.port_reset_at is not None:
                        self._ladder_next(now, "skipped: the port was already reconnected once in this loss")
                        continue
                    if not obs.helper_available:
                        self._ladder_next(now, "skipped: USB recovery helper not installed or out of date")
                        continue
                    lad["sent"] = True
                    self.port_reset_at = now
                    self.state = PIPE_STALL_USB
                    return Decision(PIPE_STALL_USB, MESSAGES[PIPE_STALL_USB], ["reset_port"],
                                    detail=f"pipe stalled {stalled_for:g}s; step 'usb'")
                if lad.get("result") == "failed":
                    self._ladder_next(now, f"helper failed: {lad.get('result_detail', '')}")
                    continue
                if elapsed < policy.stall_usb_verify:
                    self.state = PIPE_STALL_USB
                    return Decision(PIPE_STALL_USB, MESSAGES[PIPE_STALL_USB],
                                    detail=f"waiting for lockdown to answer ({elapsed:g}s of {policy.stall_usb_verify:g}s)")
                self._ladder_next(now, f"lockdown still silent {policy.stall_usb_verify:g}s after the reconnect")
                continue
            # "failed": every step ran (or was skipped); only a replug is left. The ladder record
            # stays so the stall is not re-judged from scratch every tick; it ends when lockdown
            # answers or the phone leaves the bus.
            report = lad.get("report")
            fresh = report is None
            if fresh:
                report = lad["report"] = self._stall_report(now, recovered=False)
            message = MESSAGES[NEEDS_REPLUG]
            if not obs.helper_available:
                message = f"{message}. {HELPER_HINT}"
            self.state = NEEDS_REPLUG
            return Decision(NEEDS_REPLUG, message, detail=report["summary"] + ": " + "; ".join(
                f"{s['step']} {s['seconds']:g}s ({s['outcome']})" for s in report["steps"]),
                ladder=report if fresh else None, needs=NEEDS_CABLE)

    def _tunnel_dead(self, now: float, why: str) -> Decision:
        if not self.policy.manage_tunnel:
            # Adopted, never owned: say what died and leave the daemon to whoever started it.
            self.state = EXTERNAL_TUNNEL_DOWN
            return Decision(EXTERNAL_TUNNEL_DOWN, MESSAGES[EXTERNAL_TUNNEL_DOWN], detail=why)
        if self.outage_restarts >= 1:
            # One fresh daemon already failed to reach the phone while it sat
            # on the bus: killing more of them never helped, a replug does.
            if self.state != NEEDS_REPLUG or self.replug_since is None:
                self.replug_since = now
            self.state = NEEDS_REPLUG
            if now - self.replug_since < self.policy.replug_retry:
                return Decision(NEEDS_REPLUG, MESSAGES[NEEDS_REPLUG], detail=why, needs=NEEDS_CABLE)
            self.replug_since = now
            return Decision(NEEDS_REPLUG, MESSAGES[NEEDS_REPLUG], ["restart_tunnel"], detail=f"{why}; another try",
                            needs=NEEDS_CABLE)
        if now < self.next_tunnel_start:
            self.state = RECOVERING_TUNNEL
            return Decision(RECOVERING_TUNNEL, MESSAGES[RECOVERING_TUNNEL], detail="waiting out tunnel backoff")
        self.outage_restarts += 1
        self.route_failures = 0
        self.state = RECOVERING_TUNNEL
        return Decision(RECOVERING_TUNNEL, MESSAGES[RECOVERING_TUNNEL], ["restart_tunnel"], detail=why)


# ---- status, events, busy windows ---------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def read_status(state: Path | None = None) -> dict:
    path = (state or state_dir()) / STATUS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "unknown", "message": "Phone link supervisor has not reported yet", "alive": False}
    data["alive"] = supervisor_alive(state)
    age = _age(data.get("updatedAt"))
    if data["alive"] and data.get("state") == READY and age is not None and age > STATUS_STALE:
        data.update(state="stopped", message="The phone link program stopped answering; it restarts by itself")
    if not data["alive"]:
        # What a stopped supervisor last wrote is history, not the link: a "ready" left from a
        # previous session was read as ready on 2026-10-05 and 10-06 while nothing ran.
        data.update(state="stopped", message="The phone link is not running; open the app to start it", needs="")
    return data


def _age(stamp: object) -> float | None:
    try:
        return time.time() - datetime.fromisoformat(str(stamp)).timestamp()
    except ValueError:
        return None


def replace_file(tmp: Path, target: Path, attempts: int = 5) -> None:
    """os.replace, retried: on Windows a reader holding the target open makes it fail with
    PermissionError for a moment (seen as occasional "tick failed" events)."""
    for attempt in range(attempts):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def write_status(state: Path, decision: Decision, *, since: str, extra: dict | None = None) -> None:
    payload = {"state": decision.state, "message": decision.message, "detail": decision.detail,
               "since": since, "updatedAt": _now_iso(), **(extra or {})}
    tmp = state / (STATUS_FILE + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    replace_file(tmp, state / STATUS_FILE)


def read_busy(state: Path, now: float | None = None) -> str | None:
    """The reason a script declared the phone busy, or None once its window passed."""
    try:
        data = json.loads((state / BUSY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if float(data.get("until", 0)) < (now if now is not None else time.time()):
        return None
    return str(data.get("reason") or "busy")


def declare_busy(state: Path, reason: str, seconds: float) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / BUSY_FILE).write_text(json.dumps({"reason": reason, "until": time.time() + seconds}),
                                   encoding="utf-8")


def clear_busy(state: Path) -> None:
    try:
        (state / BUSY_FILE).unlink()
    except OSError:
        pass


def request_recovery(state: Path) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / REQUEST_FILE).write_text("recover", encoding="utf-8")


# ---- process plumbing ----------------------------------------------------------


def _pid_alive(pid: int, image_prefix: str = "") -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        image = win_process.image(pid)
        return bool(image) and image.startswith(image_prefix.lower())
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def try_supervisor_lock(state: Path):
    """Take the one-supervisor lock without waiting.

    Returns the open lock file (keep it open for as long as this process is the
    supervisor) or None when another process holds it. The OS drops the lock
    when the holder exits, crashes included, so a stale pid file can never
    block a start or hide a running supervisor, and two starts at once cannot
    both win."""
    state.mkdir(parents=True, exist_ok=True)
    handle = open(state / LOCK_FILE, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def release_supervisor_lock(handle) -> None:
    if handle is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    handle.close()


def supervisor_alive(state: Path | None = None) -> bool:
    """True while some process holds the supervisor lock (the pid file is only a pointer)."""
    state = state or state_dir()
    handle = try_supervisor_lock(state)
    if handle is None:
        return True
    release_supervisor_lock(handle)
    return False


def detached_flags() -> int:
    if sys.platform != "win32":
        return 0
    return subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW


def spawn_detached(command: list[str], log: Path, *, cwd: Path | None = None, env: dict | None = None) -> int:
    """Start a process that outlives whoever started it (and any Job the caller sits in, when allowed)."""
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log, "a", encoding="utf-8")
    flags = detached_flags()
    tries = [flags | 0x01000000, flags] if sys.platform == "win32" else [0]  # CREATE_BREAKAWAY_FROM_JOB first
    last: OSError | None = None
    for creationflags in tries:
        try:
            proc = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    creationflags=creationflags, cwd=cwd, env=env, close_fds=True)
            return proc.pid
        except OSError as exc:  # breakaway refused by the Job: fall back to plain detached
            last = exc
    raise last if last else RuntimeError("could not start the process")


def ensure_running(state: Path | None = None, *, python: str | None = None) -> dict:
    """Start the supervisor if it is not already running. Safe to call from every client."""
    state = state or state_dir()
    state.mkdir(parents=True, exist_ok=True)
    if supervisor_alive(state):
        return {"started": False, "alive": True}
    return {"started": True, "alive": True, "pid": _spawn_supervisor(state, python=python)}


def _spawn_supervisor(state: Path, *extra: str, python: str | None = None) -> int:
    env = os.environ.copy()
    env["VIDEO_DROP_STATE"] = str(state)
    env["PYTHONIOENCODING"] = "utf-8"
    exe = python or sys.executable
    if sys.platform == "win32" and exe.lower().endswith("pythonw.exe"):
        exe = exe[:-len("pythonw.exe")] + "python.exe"
    return spawn_detached([exe, "-m", "video_drop.link_supervisor", *extra], state / "link-supervisor.log", cwd=ROOT,
                          env=env)


def stop_supervisor(state: Path | None = None) -> bool:
    """End the supervisor process only. Its go-ios processes keep running (their pid files
    stay), so the next supervisor adopts them; nothing on the phone side changes."""
    state = state or state_dir()
    path = state / PID_FILE
    if not supervisor_alive(state):
        path.unlink(missing_ok=True)  # after a crash or a PC restart the number can name another program
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if not _pid_alive(pid, "python"):
        path.unlink(missing_ok=True)
        return False
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        os.kill(pid, 15)
    for _ in range(20):
        if not _pid_alive(pid, "python"):
            break
        time.sleep(0.25)
    path.unlink(missing_ok=True)
    return True


# ---- the runner ----------------------------------------------------------------


class Runner:
    """Probes go-ios/WDA, feeds the Decider, applies its actions, keeps the files current."""

    def __init__(self, state: Path, policy: Policy | None = None, *, observe_only: bool = False,
                 tunnel_mode: str | None = None, mjpeg_forward: bool | None = None):
        self.state = state
        from .phone import config, device

        # Experiment knobs (docs/link-root-cause.md). LINK_TUNNEL_MODE: "userspace" (the
        # supervisor owns a go-ios userspace daemon, the default), "kernel" (adopt an
        # admin-started `ios tunnel start` and its wintun tunnel, never start or kill it) or
        # "pmd3" (read pymobiledevice3's tunneld on :49151 and hand its address/rsd port to
        # every go-ios command that needs RSD). LINK_SKIP_MJPEG_FORWARD=1 leaves :9100 alone.
        self.tunnel_mode = (tunnel_mode or config.get("LINK_TUNNEL_MODE", "userspace") or "userspace").lower()
        if self.tunnel_mode not in TUNNEL_MODES:
            raise ValueError(f"LINK_TUNNEL_MODE must be one of {TUNNEL_MODES}, not {self.tunnel_mode!r}")
        if mjpeg_forward is None:
            mjpeg_forward = (config.get("LINK_SKIP_MJPEG_FORWARD", "0") or "0").lower() not in ("1", "true", "yes")
        self.mjpeg_forward = mjpeg_forward
        self.forward_names = ("forward8100", "forward9100") if mjpeg_forward else ("forward8100",)
        self.policy = replace(policy or Policy(), manage_tunnel=self.tunnel_mode == "userspace")
        self.decider = Decider(self.policy)
        self.mode_mismatch = ""
        # Observe-only: probe, decide and log "would ..." but never touch a process or the
        # phone, and never claim to be the live supervisor (own pid/status/event files).
        self.observe_only = observe_only
        self.status_file = "link-observe.json" if observe_only else STATUS_FILE
        self.events_file = "link-observe.jsonl" if observe_only else EVENTS_FILE
        self.pid_file = "link-observer.pid" if observe_only else PID_FILE
        self.since = _now_iso()
        self.last_state = ""
        self.last_route_probe = 0.0
        self.last_activity_mtime = 0.0
        self.viewer_warned = False
        self.last_pipe: dict | None = None  # the raw pipe probe behind the latest observation
        # proc_status per go-ios process from the latest observe(): each is one `tasklist` spawn
        # (~50-100 ms on Windows), so the status payload reuses them instead of asking again.
        self.last_pids: dict[str, str] = {}
        self.device_id: int | None = None  # Apple's number for the current USB attachment
        self.apple_down = False
        self.proven = False  # the driver answered since the last start: its bundle and developer image are fine
        self.health: dict = {}  # power, port and signing, refreshed on a thread of its own
        self.beat = 0
        self.driver_starts = 0  # a flow that sees this number change knows its app is no longer in front
        self._helper: tuple[float, bool, bool] = (float("-inf"), False, False)  # (checked at, installed, current)
        self.helper_check_interval = 300.0

        # One owner: the driver's files (pids, logs, wda_session, the activity
        # feed) sit under THIS supervisor's state folder, whatever the process
        # environment said when the module loaded.
        config.STATE_DIR = state / "phone"
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.device = device
        self.config = config
        self.ios = device.ios_path()
        (state / LOG_DIR).mkdir(parents=True, exist_ok=True)

    # -- probes --

    def _ios(self, args: list[str], timeout: float) -> subprocess.CompletedProcess | None:
        if not self.ios:
            return None
        try:
            return subprocess.run([self.ios, *self.device.pin_udid(args)], capture_output=True, text=True,
                                  timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def device_present(self) -> bool | None:
        """Does Apple's USB program list the phone? Asked over its own socket: `ios list` is a process start,
        and on a loaded PC that took longer than its 10s limit while the phone was fine."""
        status, _ms, devices = link_probe.mux_list_devices(2.0)
        self.apple_down = status == "ConnectionRefusedError"
        if status != "ok":
            self.device_id = None
            # Refused means the program does not run at all, so nothing can list the phone.
            return False if self.apple_down else None
        self.device_id = link_probe.usb_device_id(devices, self.config.SIDETAP_UDID)
        return self.device_id is not None

    def usb_changed(self) -> bool:
        """A cheap look between two ticks: did the phone leave, or leave and come back?"""
        status, _ms, devices = link_probe.mux_list_devices(1.0)
        return status == "ok" and link_probe.usb_device_id(devices, self.config.SIDETAP_UDID) != self.device_id

    def tunnel_entry(self) -> dict | None:
        if self.tunnel_mode == "pmd3":
            return self._pmd3_entry()
        # The daemon's own API, bounded: a stalled one must not hold the loop that has ~39s to release a wedge.
        for obj in link_probe.tunnel_daemon_entries(2.0)[2]:
            if obj.get("rsdPort"):
                userspace = bool(obj.get("userspaceTun"))
                if userspace != (self.tunnel_mode == "userspace"):
                    # The listed tunnel is not the kind this mode was told to expect: adopting it
                    # would make an A/B run measure the wrong thing, so it counts as no entry.
                    self._note_mismatch(f"tunnel mode {self.tunnel_mode!r} but the listed tunnel is "
                                        f"{'userspace' if userspace else 'kernel'} (udid {obj.get('udid')})")
                    return None
                self.mode_mismatch = ""
                return obj
        return None

    def _pmd3_entry(self) -> dict | None:
        status, _ms, entries = link_probe.pmd3_entries()
        if status != "ok":
            return None
        udid = self.config.SIDETAP_UDID
        for entry in entries:
            if udid and entry.get("udid") != udid:
                continue
            # go-ios reaches this tunnel with --address/--rsd-port on every RSD command
            # (device.pin_udid adds them); the address is read at call time.
            self.config.GO_IOS_RSD_ADDRESS = entry["address"]
            self.config.GO_IOS_RSD_PORT = str(entry["rsdPort"])
            return entry
        return None

    def _note_mismatch(self, text: str) -> None:
        if text != self.mode_mismatch:
            self.mode_mismatch = text
            self._event({"event": "warning", "detail": text})

    def pmd3_alive(self) -> bool:
        return link_probe.pmd3_entries()[0] == "ok"

    @staticmethod
    def port_listening(port) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
                return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def tunnel_listening(entry: dict) -> bool:
        """A TCP connect to the tunnel: the local userspace port for a go-ios userspace
        tunnel, the phone's RSD port through the TUN adapter for a kernel/pmd3 one."""
        if entry.get("userspaceTunPort"):
            return Runner.port_listening(entry["userspaceTunPort"])
        try:
            with socket.create_connection((entry["address"], int(entry["rsdPort"])), timeout=0.5):
                return True
        except (OSError, ValueError, KeyError):
            return False

    def refresh_tunnel(self) -> str:
        """go-ios's per-device refresh: the daemon drops this phone's tunnel and builds a new one."""
        if not self.policy.manage_tunnel:
            return f"tunnel is external ({self.tunnel_mode}); not refreshed"
        entry = getattr(self, "last_entry", None) or {}
        udid = entry.get("udid")
        if not udid:
            return "no tunnel record to refresh"
        request = urllib.request.Request(f"http://127.0.0.1:{TUNNEL_API_PORT}/tunnel/{udid}", method="DELETE")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return f"refreshed tunnel ({response.status})"
        except OSError as exc:
            return f"tunnel refresh failed: {exc}"

    def route_ok(self, timeout: float = 15) -> bool:
        """Lockdown on the phone answers. Asked directly: `ios image list` asks the same service, but only
        after a process start."""
        if self.device_id is None:
            self.device_present()
        return self.device_id is not None and link_probe.lockdown_query_type(self.device_id, min(timeout, 5.0))[0] == "ok"

    def driver_direct(self) -> bool:
        """Does the driver answer over a fresh connection of our own, past the port forward?"""
        return self.device_id is not None and link_probe.wda_status_direct(self.device_id, 2.0,
                                                                          self.config.WDA_PORT)[0] == "ok"

    def runner_phase(self) -> str:
        """How far the running driver got, from its own log: "waiting", "running", or "" (cannot tell)."""
        text = self.device.log_tail("runwda", 30)
        if "didFormPlan" in text:
            return "running"
        return "waiting" if '"authorized":true' in text else ""

    def viewer_running(self) -> bool:
        """SideTap's viewer runs its own healer (admin.up() after 45s of silence). Two
        healers on one link replace healthy tunnels with dead ones, so the supervisor
        stands by while the viewer is alive. Its pid
        file lives in SideTap's own state folder, so its listening port is the probe."""
        try:
            with socket.create_connection(("127.0.0.1", SIDETAP_VIEWER_PORT), timeout=0.3):
                return True
        except OSError:
            return False

    def wda_state(self, timeout: float = 4.0) -> str:
        try:
            with urllib.request.urlopen(WDA_STATUS, timeout=timeout) as response:
                json.load(response)
                return "up"
        except TimeoutError:
            return "wedged"
        except OSError as exc:
            if isinstance(getattr(exc, "reason", None), TimeoutError) or "timed out" in str(exc).lower():
                return "wedged"
            return "down"
        except ValueError:
            return "wedged"

    def pipe_state(self) -> str | None:
        """The USB data pipe through three raw probes (pipe_stall.probe_pipe), each bounded to 2s.

        "ok" / "stalled" for the Decider; None when the probe could not tell (usbmuxd silent,
        phone not listed, a non-timeout error). The raw row is kept for the event log.
        """
        from . import pipe_stall

        try:
            row = pipe_stall.probe_pipe(udid=self.config.SIDETAP_UDID, timeout=2.0, wda_port=self.config.WDA_PORT)
        except Exception as exc:  # a probe bug must never take the loop down
            row = {"pipe": pipe_stall.PIPE_UNKNOWN, "error": repr(exc)}
        self.last_pipe = row
        return row["pipe"] if row["pipe"] in (pipe_stall.PIPE_OK, pipe_stall.PIPE_STALLED) else None

    def helper_status(self, *, refresh: bool = False) -> tuple[bool, bool]:
        """(installed, current version) of the USB recovery helper, cached; a schtasks query is ~100ms.

        An older helper also ends Apple's program when it reconnects the port, so only the current one may."""
        checked, installed, current = self._helper
        now = time.monotonic()
        if refresh or now - checked >= self.helper_check_interval:
            from . import usb_helper

            try:
                status = usb_helper.status()
                installed = bool(status.get("installed"))
                current = installed and status.get("version") == usb_helper.HELPER_VERSION
            except Exception:
                installed = current = False
            self._helper = (now, installed, current)
        return installed, current

    def proc_alive(self, name: str) -> bool:
        return self.device.proc_status(name) == "running"

    def runner_error(self) -> str:
        for line in reversed(self.device.log_tail("runwda", 30).splitlines()):
            if '"Failed running WDA"' in line:
                if self.signature_expired():  # iOS only says it got no pid; the profile says why
                    return "the driver's signature expired"
                try:
                    return str(json.loads(line).get("error", ""))[:300]
                except ValueError:
                    return line[-300:]
        return ""

    def signature_expired(self) -> bool:
        from .setup_check import saved_wda_signature, signing_status
        status = signing_status(saved_wda_signature())
        return status is not None and status["state"] == "expired"

    def activity_landed(self) -> bool:
        try:
            mtime = (self.config.STATE_DIR / "agent_activity.log").stat().st_mtime
        except OSError:
            return False
        landed = mtime > self.last_activity_mtime and time.time() - mtime < self.policy.tick * 2
        self.last_activity_mtime = max(self.last_activity_mtime, mtime)
        return landed or self.long_request_running()

    def long_request_running(self) -> bool:
        """The driver client is inside a request that is long by nature (typing a caption): not a wedge yet."""
        try:
            until = float((self.config.STATE_DIR / LONG_REQUEST_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return time.time() < until

    def observe(self) -> Observation:
        busy = read_busy(self.state) is not None
        # WDA first: a wedge has ~39s before iOS kills the runner, and nothing
        # slow may run ahead of the probe that detects it.
        wda = self.wda_state(self.policy.wda_timeout)
        pids = {name: self.device.proc_status(name) for name in ("tunnel", "runwda", *self.forward_names)}
        runwda_alive = pids["runwda"] == "running"
        if self.tunnel_mode == "pmd3":
            tunnel_alive = self.pmd3_alive()
        else:
            tunnel_alive = pids["tunnel"] == "running"
            # A daemon someone else started is adopted in every mode (pid file only). In
            # kernel mode that is the whole point; it is never started or killed from here.
            if not tunnel_alive and not self.observe_only and self._adopt_unmanaged_tunnel():
                tunnel_alive = True
                pids["tunnel"] = self.device.proc_status("tunnel")
        self.last_pids = pids
        present = self.device_present()
        on_bus, disabled, apple_down = None, False, False
        from . import apple_usb
        if present is False:
            wda = "down"
            on_bus = apple_usb.windows_sees_phone(self.config.SIDETAP_UDID)
            disabled = bool(on_bus) and apple_usb.phone_disabled(self.config.SIDETAP_UDID)
            apple_down = bool(on_bus) and self.apple_down
        # The pipe probe only runs while WDA is silent: an answering WDA already proves the pipe,
        # and a broken link pays at most ~4s here (two 2s probes) before anything else.
        pipe: str | None = "ok" if wda == "up" else None
        if wda != "up" and present is not False:
            pipe = self.pipe_state()
        # Seconds count while a wedge is judged, so a silent driver is asked past the forward only once a Home
        # press did not help.
        direct = (pipe == "ok" and runwda_alive and (wda == "down" or (wda == "wedged" and self.decider.releases > 0))
                  and self.driver_direct())
        entry = self.tunnel_entry() if (present is not False and tunnel_alive) else None
        # Every connect to the userspace port is a half-open tunnel client go-ios logs as a
        # failed preamble; probing it every tick coincided with the link cycling every ~40s.
        # Only probe when WDA already says something is wrong.
        listening = self.tunnel_listening(entry) if entry and wda != "up" else None
        self.last_entry = entry
        route: bool | None = None
        # The route probe (`ios image list`) can hang 15s on a starved phone, so it
        # never runs while a wedge is being judged, and only every 60s when ready.
        if entry and present is not False and wda != "wedged":
            interval = 60.0 if wda == "up" else 15.0
            if busy:
                interval *= self.policy.busy_multiplier
            if time.monotonic() - self.last_route_probe >= interval:
                route = self.route_ok()
                self.last_route_probe = time.monotonic()
        installed, current = self.helper_status(refresh=pipe == "stalled" and self.decider.ladder is None)
        return Observation(device_present=present, on_bus=on_bus, disabled=disabled, device_id=self.device_id,
                           direct=direct, runner_phase=self.runner_phase() if runwda_alive and wda != "up" else "",
                           apple_down=apple_down,
                           tunnel_alive=tunnel_alive, tunnel_entry=entry is not None,
                           tunnel_listening=listening,
                           route_ok=route, runwda_alive=runwda_alive,
                           forwards_alive=all(pids[name] == "running" for name in self.forward_names),
                           wda=wda, activity_landed=self.activity_landed(), busy=busy,
                           runner_error="" if runwda_alive else self.runner_error(),
                           pipe=pipe, helper_available=current, helper_enables=installed)

    # -- actions --

    def _rotate_log(self, name: str) -> None:
        src = self.device._log_file(name)
        if not src.is_file() or src.stat().st_size == 0:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copyfile(src, self.state / LOG_DIR / f"{name}-{stamp}.log")
        kept = sorted((self.state / LOG_DIR).glob(f"{name}-*.log"))
        for old in kept[:-20]:
            old.unlink(missing_ok=True)
        try:
            src.write_text("", encoding="utf-8")  # the copy holds the history; the live log starts clean
        except OSError:
            pass

    def _spawn(self, name: str, args: list[str]) -> int:
        self._rotate_log(name)
        pid = spawn_detached([self.ios, *self.device.pin_udid(args)], self.device._log_file(name))
        self.device._pid_file(name).write_text(str(pid), encoding="utf-8")
        return pid

    def _stop(self, names: tuple[str, ...]) -> list[str]:
        for name in names:
            self._rotate_log(name)
        return self.device.stop_all(names)

    def _other_ios(self, name: str, pattern: str) -> list[int]:
        """PIDs of go-ios processes matching `pattern` that are not the one in <name>.pid.

        A human or SideTap's viewer starts these too; a second daemon or runner
        beside theirs fights them, so the supervisor adopts what it finds.
        """
        if sys.platform != "win32":
            return []
        ours = set()
        for known_name in self.device.PROCS:
            try:
                ours.add(int(self.device._pid_file(known_name).read_text().strip()))
            except (OSError, ValueError):
                pass
        if not any(image == "ios.exe" and pid not in ours for pid, image in win_process.listing().items()):
            return []  # asking for command lines costs a PowerShell start, seconds on a loaded PC
        try:
            proc = subprocess.run(["powershell", "-NoProfile", "-Command",
                                   "Get-CimInstance Win32_Process -Filter \"Name='ios.exe'\" | "
                                   f"Where-Object {{ $_.CommandLine -match '{pattern}' }} | "
                                   "ForEach-Object { $_.ProcessId }"],
                                  capture_output=True, text=True, timeout=20,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            return []
        known = self.device.proc_status(name) == "running"
        try:
            own = int(self.device._pid_file(name).read_text().strip()) if known else -1
        except (OSError, ValueError):
            own = -1
        return [int(line) for line in proc.stdout.split() if line.strip().isdigit() and int(line) != own]

    def _other_runners(self) -> list[int]:
        return self._other_ios("runwda", " runwda")

    def _adopt_unmanaged_tunnel(self) -> bool:
        """Write tunnel.pid for a daemon someone started by hand; True if adopted."""
        if self.device.proc_status("tunnel") == "running":
            return False
        others = self._other_ios("tunnel", " tunnel start")
        if not others:
            return False
        self.device._pid_file("tunnel").write_text(str(others[0]), encoding="utf-8")
        self._event({"event": "adopted an unmanaged tunnel daemon", "pid": others[0]})
        return True

    def start_runwda(self) -> str:
        others = self._other_runners()
        if others:
            # SideTap's viewer (or a human) already started one; adopt it instead of
            # racing it with a second runner, which fails with XCTest error 103.
            self.device._pid_file("runwda").write_text(str(others[0]), encoding="utf-8")
            self.decider.runner_started()
            return f"adopted runner pid {others[0]}"
        # Everything below (bundle lookup, image mount, the runner itself) goes through the
        # phone's route. On a dead route `ios image auto` blocks this loop 180s,
        # so a short probe decides first and a dead route starts nothing.
        if not self.route_ok(timeout=6):
            self.decider.route_failed()
            return "phone route not answering; runner not started"
        # A driver that worked a moment ago needs no search and no image check: both survive a USB drop. A start
        # that fails clears ``proven``, so the next one checks everything.
        bundle = self._cached_bundle() if self.proven else None
        self.proven = False
        if not bundle:
            bundle = self.device.detect_wda_bundle()
            if not bundle:
                return "no WebDriverAgent bundle found on the phone"
            if not self.device.ddi_mounted():
                ok, msg = self.device.mount_ddi()
                if not ok:
                    return f"developer image: {msg}"
        pid = self._spawn("runwda", ["runwda", f"--bundleid={bundle}", f"--testrunnerbundleid={bundle}",
                                     "--xctestconfig=WebDriverAgentRunner.xctest"])
        self.driver_starts += 1
        self.decider.runner_started()
        return f"started runner pid {pid}"

    def _cached_bundle(self) -> str | None:
        try:
            return self.config.WDA_BUNDLE_ID or self.device._wda_cache_file().read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def start_forwards(self) -> str:
        self._stop(("forward8100", "forward9100"))
        self.device._free_port(self.config.WDA_PORT)
        pids = [self._spawn("forward8100", ["forward", str(self.config.WDA_PORT), "8100"])]
        if self.mjpeg_forward:
            self.device._free_port(self.config.MJPEG_PORT)
            pids.append(self._spawn("forward9100", ["forward", str(self.config.MJPEG_PORT), "9100"]))
        return "forwards " + "/".join(str(p) for p in pids) + ("" if self.mjpeg_forward else " (no MJPEG forward)")

    def start_tunnel(self) -> str:
        if not self.policy.manage_tunnel:
            return f"tunnel is external ({self.tunnel_mode}); not started"
        pid = self._spawn("tunnel", ["tunnel", "start", "--userspace"])
        self.decider.tunnel_started()
        return f"started tunnel daemon pid {pid}"

    def restart_tunnel(self) -> str:
        if not self.policy.manage_tunnel:
            return f"tunnel is external ({self.tunnel_mode}); not restarted"
        stopped = self._stop(("runwda", "forward8100", "forward9100", "tunnel"))
        return f"stopped {stopped}; " + self.start_tunnel()

    def restart_runwda(self) -> str:
        stopped = self._stop(("runwda",))
        return f"stopped {stopped}; " + self.start_runwda()

    def release_springboard(self) -> str:
        ok = self.device.foreground_springboard()
        self.decider.released()
        return "pressed Home" if ok else "Home press failed"

    def reset_port(self) -> str:
        """Reconnect the phone's USB port through the helper; the verdict stays with lockdown."""
        from . import usb_helper

        started = time.monotonic()
        try:
            result = usb_helper.request("restart-usb-device")
        except Exception as exc:
            result = {"ok": False, "detail": f"helper call failed: {exc}"}
        self.decider.ladder_step_result(result.get("ok"), str(result.get("detail") or ""))
        verdict = {True: "done", False: "failed", None: "no reply"}[result.get("ok")]
        return f"USB port reconnect {verdict} ({result.get('detail', '')}) in {time.monotonic() - started:.1f}s"

    def restart_apple_usb(self) -> str:
        """Restart (or start) Apple's program, checked once more: never while it lists the phone."""
        from . import apple_usb, usb_helper
        if self.device_present() is not False:
            return "Apple's USB program lists the phone again or does not answer yet; not restarted"
        if apple_usb.has_service():
            result = usb_helper.request("restart-apple-service")
            return f"Apple's service: {result.get('detail', '')}"
        return apple_usb.restart()

    def enable_iphone(self) -> str:
        """The helper first switches a disabled iPhone on, whichever command it gets."""
        from . import usb_helper
        result = usb_helper.request("restart-apple-service")
        return f"enable the iPhone: {result.get('detail', '')}"

    def apply(self, action: str) -> str:
        return {
            "start_tunnel": self.start_tunnel, "restart_tunnel": self.restart_tunnel,
            "refresh_tunnel": self.refresh_tunnel,
            "start_runwda": self.start_runwda, "restart_runwda": self.restart_runwda,
            "start_forwards": self.start_forwards, "release_springboard": self.release_springboard,
            "restart_apple_usb": self.restart_apple_usb, "reset_port": self.reset_port,
            "enable_iphone": self.enable_iphone,
        }[action]()

    def _viewer_check(self) -> None:
        if self.viewer_warned:
            return
        self._event({"event": "warning", "detail": "SideTap's viewer is running its own link healer; the supervisor "
                                                   "observes but takes no action until the viewer is closed."})
        self.viewer_warned = True

    # -- loop --

    def tick(self) -> Decision:
        requested = (self.state / REQUEST_FILE).is_file()
        if requested:
            try:
                (self.state / REQUEST_FILE).unlink(missing_ok=True)
            except OSError:
                pass  # the asking process still has it open; the next look removes it
            self.last_route_probe = 0.0
            self.decider.retry_now()
        obs = self.observe()
        decision = self.decider.step(obs)
        results = []
        standby = not self.observe_only and self.viewer_running()
        if standby and decision.actions:
            decision = replace(decision, message="Phone link supervisor is standing by: SideTap's viewer is running "
                                                 "its own link healer. Close the viewer to let the app own the link.",
                               detail=f"viewer running; not doing {decision.actions}")
        for action in decision.actions:
            self.beat += 1
            if self.observe_only or standby:
                results.append(f"would {action}")
                # Keep the counters honest as if the action had run, so the log
                # shows the real cadence (one restart, then replug, etc.).
                {"start_tunnel": self.decider.tunnel_started, "restart_tunnel": self.decider.tunnel_started,
                 "start_runwda": self.decider.runner_started, "restart_runwda": self.decider.runner_started,
                 "release_springboard": self.decider.released,
                 "reset_port": lambda: self.decider.ladder_step_result(None, "observe only"),
                 }.get(action, lambda: None)()
                continue
            try:
                results.append(f"{action}: {self.apply(action)}")
            except Exception as exc:  # the loop must survive a failed action
                results.append(f"{action}: failed {exc}")
        if decision.state != self.last_state or results or requested or decision.ladder:
            if decision.state != self.last_state:
                self.since = _now_iso()
            event = {"state": decision.state, "message": decision.message, "detail": decision.detail,
                     "needs": decision.needs, "actions": results, "requested": requested, "observation": obs.__dict__}
            if obs.pipe is not None or self.last_pipe:
                event["pipeProbe"] = self.last_pipe
            if decision.ladder:
                event["ladder"] = decision.ladder  # the whole stall: each step, its seconds and outcome
            self._event(event)
            self.last_state = decision.state
        if decision.state == READY:
            self.proven = True
        payload = {"state": decision.state, "message": decision.message, "detail": decision.detail,
                   "needs": decision.needs, "driverStarts": self.driver_starts, **self.health,
                   "since": self.since, "updatedAt": _now_iso(), "busy": read_busy(self.state),
                   "pids": {n: self.last_pids[n] if n in self.last_pids else self.device.proc_status(n)
                            for n in ("tunnel", "runwda", *self.forward_names)},
                   "supervisorPid": os.getpid(), "observeOnly": self.observe_only, "standby": standby,
                   "tunnelMode": self.tunnel_mode, "mjpegForward": self.mjpeg_forward,
                   "modeMismatch": self.mode_mismatch, "usbHelper": self._helper[1],
                   "lastStall": self.decider.stall_reports[-1] if self.decider.stall_reports else None}
        tmp = self.state / (self.status_file + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        replace_file(tmp, self.state / self.status_file)
        if standby:
            self._viewer_check()
        return decision

    def _event(self, event: dict) -> None:
        try:
            with (self.state / self.events_file).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"ts": _now_iso(), **event}) + "\n")
        except OSError:
            pass  # a log line another program blocked is no reason to stop looking after the phone

    # -- slow measurements, never on the loop --

    def measure_health(self) -> None:
        """Power, port and signing. Each one is only ever advice, so a failed read changes nothing."""
        from .setup_check import saved_wda_signature, signing_status

        reads: list[dict] = self.__dict__.setdefault("_power_reads", [])
        if self.last_state == READY:
            reads.append(link_probe.battery_snapshot(self.config.SIDETAP_UDID, ios=self.ios))
            del reads[:-6]
        port = link_probe.port_report(link_probe.recent_events(self.state / self.events_file))
        signing = signing_status(saved_wda_signature())
        if signing:
            signing = {key: signing[key] for key in ("expires", "daysLeft", "state", "command")}
        warnings = [text for text in (signing_warning(signing), link_probe.power_warning(reads),
                                      link_probe.port_warning(port)) if text]
        if warnings and warnings != self.health.get("warnings"):
            self._event({"event": "warning", "detail": " ".join(warnings)})
        self.health = {"power": reads[-1] if reads else None, "port": port, "signing": signing, "warnings": warnings}

    def _health_loop(self) -> None:
        while True:
            time.sleep(HEALTH_EVERY if self.health else 60.0)
            try:
                self.measure_health()
            except Exception as exc:
                self._event({"event": "health check failed", "detail": repr(exc)})

    def _watchdog(self) -> None:
        """End a supervisor whose loop hangs and leave a fresh one behind.

        Counts its own looks instead of clock time, so a PC that slept is not taken for a hang."""
        seen, same = -1, 0
        while True:
            time.sleep(5.0)
            seen, same = self.beat, same + 1 if self.beat == seen else 0
            if same * 5.0 >= HANG_SECONDS:
                self._event({"event": "supervisor hung", "detail": f"no progress for {HANG_SECONDS:g}s; replaced"})
                _spawn_supervisor(self.state, "--takeover")
                os._exit(70)

    def run(self) -> None:
        import threading

        (self.state / self.pid_file).write_text(str(os.getpid()), encoding="utf-8")
        self._event({"event": "observer started" if self.observe_only else "supervisor started",
                     "pid": os.getpid(), "ios": self.ios})
        if not self.observe_only:
            write_status(self.state, Decision(STARTING, "Phone link starting"), since=_now_iso())
            for work in (self._watchdog, self._health_loop):
                threading.Thread(target=work, name=work.__name__, daemon=True).start()
        failures = 0
        while True:
            self.beat += 1
            decision = None
            try:
                decision = self.tick()
                failures = 0
            except Exception as exc:
                failures += 1
                self._event({"event": "tick failed", "detail": repr(exc), "at": _where(exc), "inARow": failures})
                if failures >= TICK_FAILURES:
                    raise
                if failures > 1:
                    self._report_trouble(exc)
            self._pause(decision)

    def _report_trouble(self, exc: Exception) -> None:
        """A waiting flow must not read the last good state while the loop fails."""
        try:
            write_status(self.state, Decision(STARTING, "Phone link paused: the link program hit a problem and tries again",
                                              detail=repr(exc)), since=_now_iso())
        except OSError:
            pass

    def _pause(self, decision: Decision | None) -> None:
        """Wait for the next look; a request or a change on USB ends the wait."""
        recovering = decision is not None and decision.state in FAST_STATES
        until = time.monotonic() + (self.policy.fast_tick if recovering else self.policy.tick)
        while (left := until - time.monotonic()) > 0:
            if not self.observe_only and (self.state / REQUEST_FILE).is_file():
                return
            time.sleep(min(1.0, left))
            if not recovering and self.usb_changed():
                return


def _where(exc: BaseException) -> str:
    trace = exc.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    return f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}" if trace else ""


def signing_warning(signing: dict | None) -> str | None:
    if not signing or signing["state"] == "ok":
        return None
    if signing["state"] == "expired":
        return f"The control app's signing ended. Run: {signing['command']}"
    left = "today" if signing["state"] == "today" else f"in {signing['daysLeft']} day{'s' if signing['daysLeft'] != 1 else ''}"
    return f"The control app's signing ends {left}. Run: {signing['command']}"


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Own the phone link: tunnel, WDA runner, port forwards.")
    parser.add_argument("--observe", action="store_true",
                        help="probe and log decisions only; never start, stop or touch anything")
    parser.add_argument("--tunnel-mode", choices=TUNNEL_MODES, default=None,
                        help="userspace (own a go-ios userspace daemon, default), kernel (adopt an admin-started "
                             "`ios tunnel start`, never start/kill it) or pmd3 (pymobiledevice3 tunneld on :49151). "
                             "Overrides LINK_TUNNEL_MODE")
    parser.add_argument("--no-mjpeg-forward", action="store_true",
                        help="do not forward :9100 (the MJPEG stream); overrides LINK_SKIP_MJPEG_FORWARD")
    parser.add_argument("--takeover", action="store_true", help="replace a supervisor that ends right now")
    args = parser.parse_args(argv)
    state = state_dir()
    state.mkdir(parents=True, exist_ok=True)
    lock = None
    if not args.observe:
        # Atomic: of two supervisors started at once, exactly one gets the lock.
        # A client that asks "is one running?" holds the lock for an instant, so one refusal is not an answer.
        until = time.monotonic() + (30.0 if args.takeover else 1.0)
        while (lock := try_supervisor_lock(state)) is None and time.monotonic() < until:
            time.sleep(0.2)
        if lock is None:
            print("link supervisor already running; this one exits", flush=True)
            return 0
    modes = [*(["--tunnel-mode", args.tunnel_mode] if args.tunnel_mode else []),
             *(["--no-mjpeg-forward"] if args.no_mjpeg_forward else [])]
    try:
        if args.takeover:
            time.sleep(10.0)  # whatever ended the last one may need a moment; never a tight crash loop
        Runner(state, observe_only=args.observe, tunnel_mode=args.tunnel_mode,
               mjpeg_forward=False if args.no_mjpeg_forward else None).run()
    except Exception:
        if not args.observe:
            _spawn_supervisor(state, "--takeover", *modes)
        raise
    finally:
        release_supervisor_lock(lock)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
