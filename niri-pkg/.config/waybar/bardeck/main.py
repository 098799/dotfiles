"""bardeck — the niri bar's engine: draws every strip, holds every panel.

    bardeck daemon                     waybar starts it (custom/bardeck); one per session
    bardeck css                        write theme.css for style.css (niri runs it before waybar)
    bardeck render FILE STRIP [compact] [--scale N] [--warm S]    a strip to a PNG
    bardeck panel FILE PANEL [--scale N] [--warm S]               a panel to a PNG
    bardeck open PANEL                 open a panel by key, pinned, centred on the focused output
                                       (palette: the launcher, clip: the clipboard history)
    (socket) dictate {json}            rcmon's dictate.py (Mod+Alt+V): the dictation pill (dictation.py)
    BARDECK_TRACE=1 bardeck daemon     print how long each panel takes to open

STRIP / PANEL: quota sys net dev cam audio power disp notif clock ws (ws: a strip per output; its panel,
the overview, opens on a right click). Strip with no panel: next (the meeting on now or next; a click
joins it). Panels with no strip, opened by key only: palette clip agents (its model still feeds ws's
Claude marks; the agents pill left the bar on 9 Nov 2026).

Waybar shows each strip with bar-strip.so (bar-strip.c), which loads the pictures (raw ARGB) from
$XDG_RUNTIME_DIR/bardeck (raw ARGB, core.write_strip) and sends hover / click / scroll to this daemon's socket
there (ctl). "full" strips are drawn at 1x (DP-1), "compact" ones at 2x (the
laptop's eDP-1 at scale 1.25); bar-strip.so's "scale" says the same. On top, each
variant is drawn core.ZOOM bigger: the full bar 36/28, so bar-strip.so (which sizes
itself to the picture) shows a 36 px bar.

Theme: the palette follows ~/.config/theme/state (core.load_theme). When it changes
the daemon writes theme.css and reloads waybar (SIGUSR2), which also restarts the
daemon, so every strip and panel comes back in the new colours.

Cadence: system every second, network and devices every 2 s, power every second (drawn
only when its inputs changed: the battery is read every 5 s, a recording's clock), the
clock on the minute, quota when rcmon's federation writes, workspaces when niri says
something changed. A picture is written only when it changed, and waybar is
signalled only then. Measured cost: see the README.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import os
import signal
import socket
import sys
import time

from . import core, fit
from .core import RUN_DIR

VARIANTS = (("full", 1), ("compact", 2))
THEME_CSS = f"{core.REAL_HOME}/.config/waybar/theme.css"


def write_css() -> bool:
    """theme.css for the current theme; True when it changed."""
    css = core.theme_css()
    if core.read(THEME_CSS) == css.strip():
        write_tray_icons()  # only the missing ones
        return False
    write_tray_icons(force=True)
    with open(f"{THEME_CSS}.tmp", "w") as fh:
        fh.write(css)
    os.replace(f"{THEME_CSS}.tmp", THEME_CSS)
    return True


TRAY_DIR = f"{core.REAL_HOME}/.config/waybar/tray"
# Tray item id (modules.jsonc "tray.icons") -> the Nerd Font glyph drawn for it.
TRAY_ICONS = {"blueman": "\U000f00af", "nm-applet": "\U000f05a9", "copyq": "\U000f0147"}


def write_tray_icons(force: bool = False) -> None:
    """The tray's icons in the bar's own colour (the theme's fg), so they read as one set."""
    import cairo

    os.makedirs(TRAY_DIR, exist_ok=True)
    for name, glyph in TRAY_ICONS.items():
        path = f"{TRAY_DIR}/{name}.png"
        if os.path.exists(path) and not force:
            continue
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 64, 64)
        core.icon(cairo.Context(surf), 32, 32, glyph, 44, "fg", align=0.5)
        surf.write_to_png(f"{path}.tmp")
        os.replace(f"{path}.tmp", path)


def reload_waybar() -> None:
    core.signal_waybar(signal.SIGUSR2)


def build(with_ws: bool = True):
    """Every strip and panel, wired to one sampler."""
    from .agents import Agents, AgentsPanel, AgentsStrip
    from .audio import Audio, AudioPanel, AudioStrip
    from .caffeine import Caffeine
    from .cam import Cam, CamPanel, CamStrip
    from .clip import Clip, ClipPanel
    from .clock import ClockPanel, ClockStrip
    from .devices import DevPanel, DevStrip
    from .displays import DispPanel, DispStrip, Displays
    from .lid import Lid
    from .net import NetPanel, NetStrip
    from .next import NextStrip
    from .notif import Dunst, NotifPanel, NotifStrip
    from .palette import PalettePanel
    from .power import PowerPanel, PowerStrip
    from .sample import Sampler
    from .system import SysStrip, SystemPanel
    from .wallpaper import WallPanel, WallStrip
    from .ws import WsPanel

    s = Sampler()
    caffeine = Caffeine(s)
    lid = Lid()
    disp = Displays()
    audio = Audio()
    try:  # quota imports ~/bin/qtop: a host without it still gets the rest of the bar
        from .quota import Quota, QuotaPanel
        quota = Quota()
    except Exception as err:
        core.log(f"no quota strip: {err!r}")
        quota = None
    dunst = Dunst()
    agents = Agents()
    clock_panel = ClockPanel()  # its agenda feeds the next-meeting strip too
    cam = Cam()
    strips = {
        "sys": (SysStrip(s), 1),
        "net": (NetStrip(s), 2),
        "dev": (DevStrip(s), 2),
        "power": (PowerStrip(s, caffeine, lid), 1),  # key(): redrawn only on a change (a recording's clock)
        "audio": (AudioStrip(audio), 5),  # drawn on its own events too (watch)
        "disp": (DispStrip(disp), 2),
        "clock": (ClockStrip(), 1),
        "next": (NextStrip(clock_panel.agenda), 1),  # key(): redrawn once a minute or on a new feed
        "notif": (NotifStrip(dunst), 1),
        "agents": (AgentsStrip(agents), 5),  # drawn on rcmon's answers too (watch)
        "cam": (CamStrip(cam), 5),  # drawn on fakecam's answers (watch: its own thread)
        "wallpaper": (WallStrip(), 5),  # two small file reads; key() skips a redraw when unchanged
    }
    panels = {p.name: p for p in (SystemPanel(s), NetPanel(s), DevPanel(s), PowerPanel(s, caffeine, lid),
                                  AudioPanel(audio), clock_panel, DispPanel(disp), WsPanel())}
    panels["notif"] = NotifPanel(dunst)
    panels["agents"] = AgentsPanel(agents)
    panels["cam"] = CamPanel(cam, clock_panel.agenda)
    panels["clip"] = ClipPanel(Clip())
    panels["palette"] = PalettePanel()
    panels["wallpaper"] = WallPanel()
    if quota is not None:
        panels["quota"] = QuotaPanel(quota)
    return s, quota, strips, panels


class Daemon:
    def __init__(self):
        from gi.repository import GLib

        from .deck import Deck
        from .ws import WsStrip

        self.GLib = GLib
        self.s, self.quota, self.strips, self.panels = build()
        self.deck = Deck(self.panels)
        from .dictation import DictationPill

        self.dictation = DictationPill()  # rcmon's dictate.py: `dictate {json}` datagrams
        self.ws = WsStrip(self.draw_ws)
        self.panels["ws"].src = self.ws  # the overview reads the strip's niri state: no reads of its own
        self.ws.agents = self.strips["agents"][0].m  # Claude's state on its mascot
        self.ws.agents.watch(self.draw_ws)
        self.s.watch_bluez()
        self.panels["clip"].clip.watch()  # the one `wl-paste --watch` (clip.py)
        # A strip with its own event feed (audio: pactl subscribe, MPRIS) is drawn when
        # that says something changed, not on the next tick.
        for name, (strip, _) in self.strips.items():
            if hasattr(strip, "watch"):
                strip.watch(lambda name=name: self.strip_changed(name))
        self.tick_n = 0
        self.dirty = False
        self.last_variants = None
        self.last_outputs = None
        self.keys: dict[tuple, object] = {}  # (strip, variant) -> the inputs it was drawn from
        # Fit (fit.py): per bar, how many of its steps are on, what each one saved,
        # and every strip's width in bar px as last written.
        self.fit = {v: 0 for v, _ in VARIANTS}
        self.saved: dict[str, list[float]] = {v: [] for v, _ in VARIANTS}
        self.wpx: dict[str, float] = {}
        # The raw state, compared raw: a theme that falls back to gruvbox (no colors.d
        # file) must not look like a change on every tick, or waybar reloads for ever.
        self.theme = core.theme_key()
        if write_css():  # waybar started with another theme's colours
            reload_waybar()
        self.ws.load()
        self.draw_ws()
        self.tick()
        GLib.timeout_add(1000, self.tick)
        # The daily tip (tips.py): a minute after the start, then every 10 min; it
        # sends at most one a day.
        from . import tips
        GLib.timeout_add_seconds(60, lambda: tips.check() and False)
        GLib.timeout_add_seconds(tips.CHECK_EVERY_S, lambda: tips.check() or True)

    def variants(self):
        """Only the pictures a bar shows: compact while the laptop screen (eDP) is on,
        full while another screen is. Both when niri cannot say."""
        names = list(self.ws.outputs)
        if not names:
            return VARIANTS
        laptop = any(n.startswith("eDP") for n in names)
        other = any(not n.startswith("eDP") for n in names)
        return tuple(v for v in VARIANTS if (v[0] == "compact" and laptop) or (v[0] == "full" and other))

    def write(self, name: str, surf) -> None:
        variant = name.rpartition("-")[2]
        if variant in self.fit:  # not ws: its name ends in the output's place
            self.wpx[name] = surf.get_width() / dict(VARIANTS)[variant]
        if core.write_strip(f"{RUN_DIR}/{name}.argb", surf):
            self.dirty = True

    def draw_strip(self, name: str, strip, variant: str, scale: int) -> None:
        """Draw unless its inputs are the same as last time (strip.key, when it has one).
        `variant` is the bar's; fit may have the strip drawn in another, or not at all."""
        as_ = fit.drawn_as(name, variant, self.fit[variant])
        key = strip.key(as_ or variant) if hasattr(strip, "key") else None
        if key is not None and self.keys.get((name, variant)) == (as_, key):
            return
        self.keys[(name, variant)] = (as_, key)
        zoom = scale * core.ZOOM[variant]
        self.write(f"{name}-{variant}", strip.draw(as_, zoom) if as_ else self.no_pill(zoom))

    @staticmethod
    def no_pill(scale: float):
        """A strip that shows nothing: 1 px of bar, as next's when no meeting is near."""
        import cairo

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, core.px(core.BAR_H, scale))
        surf.set_device_scale(scale, scale)
        return surf

    def draw_quota(self, variant: str, scale: int) -> None:
        as_ = fit.drawn_as("quota", variant, self.fit[variant])
        zoom = scale * core.ZOOM[variant]
        self.write(f"quota-{variant}", self.quota.strips(as_, zoom) if as_ else self.no_pill(zoom))

    def redraw(self, name: str, variant: str, scale: int) -> None:
        """Draw one strip again now: fit changed how it is drawn."""
        if name == "quota":
            if self.quota is not None:
                self.draw_quota(variant, scale)
        elif name in self.strips:
            self.keys.pop((name, variant), None)
            self.draw_strip(name, self.strips[name][0], variant, scale)

    def refit(self, variants) -> None:
        """Apply fit's next step while a bar is too wide; take the last one back when
        there is room for it again (fit.py)."""
        for variant, scale in variants:
            steps = fit.STEPS.get(variant, ())
            ws = [(o["logical"]["width"], self.ws.widths[(o["logical"]["x"], o["logical"]["y"], variant)])
                  for name, o in self.ws.outputs.items()
                  if (variant == "compact") == name.startswith("eDP") and o.get("logical")
                  and (o["logical"]["x"], o["logical"]["y"], variant) in self.ws.widths]
            for _ in range(len(steps) + 1):
                over = fit.overflow(variant, self.wpx, ws)
                if over is None:
                    break
                k, saved = self.fit[variant], self.saved[variant]
                if over > 0 and k < len(steps):
                    name = steps[k][0]
                    before = self.wpx.get(f"{name}-{variant}", 0.0)
                    self.fit[variant] = k + 1
                    self.redraw(name, variant, scale)
                    saved.append(before - self.wpx.get(f"{name}-{variant}", 0.0))
                    core.log(f"fit {variant}: {over:.0f} px over, {name} -> {steps[k][1] or 'off'} (saves {saved[-1]:.0f})")
                elif over <= 0 and k > 0 and -over >= saved[-1] + fit.HYSTERESIS:
                    self.fit[variant] = k - 1
                    saved.pop()
                    self.redraw(steps[k - 1][0], variant, scale)
                    core.log(f"fit {variant}: {-over:.0f} px of room, {steps[k - 1][0]} back")
                else:
                    break

    def tick(self) -> bool:
        t0 = time.perf_counter()
        n = self.tick_n
        self.tick_n += 1
        if n % 2 == 0 and core.theme_key() != self.theme:
            self.theme = core.theme_key()
            core.load_theme()
            core.log(f"theme {' '.join(core.THEME)}: reloading waybar")
            write_css()
            reload_waybar()  # restarts this daemon too: everything comes back in the new colours
            return True
        variants = self.variants()
        fresh = variants != self.last_variants  # a screen came or went: draw its bar now
        self.last_variants = variants
        outputs = tuple(sorted((n, (o.get("logical") or {}).get("width"), (o.get("logical") or {}).get("height"))
                               for n, o in self.ws.outputs.items()))
        if outputs != self.last_outputs:
            if self.last_outputs is not None and outputs:
                # A screen came or went, or changed size: the wallpaper's version for
                # its shape (wallpaper-pick --keep: the same design), and the frosted
                # band behind the bar at its size (niri-wallpaper, which it calls).
                core.spawn([f"{core.REAL_HOME}/bin/wallpaper-pick", "--keep"])
            self.last_outputs = outputs
        if fresh and self.quota is not None:
            self.quota.seen = None
        try:
            self.s.tick()
            self.strips["power"][0].lid.check()  # the CPU guard while the lid is closed (lid.py)
            for name, (strip, every) in self.strips.items():
                if n % every == 0 or fresh:
                    for variant, scale in variants:
                        self.draw_strip(name, strip, variant, scale)
            if self.quota is not None and (n % 2 == 0 or fresh) and self.quota.changed():
                for variant, scale in variants:
                    self.draw_quota(variant, scale)
                self.deck.invalidate("quota")
            self.refit(variants)
        except Exception as err:  # keep the bar alive across one bad reading
            core.log(f"tick: {err!r}")
            if core.TRACE:
                import traceback
                traceback.print_exc()
        self.flush()
        if core.TRACE and n % 30 == 0:
            core.log(f"tick {n}: {(time.perf_counter() - t0) * 1000:.1f} ms")
        return True

    def strip_changed(self, name: str) -> None:
        strip = self.strips[name][0]
        try:
            for variant, scale in self.last_variants or self.variants():
                self.draw_strip(name, strip, variant, scale)
        except Exception as err:
            core.log(f"{name}: {err!r}")
        self.flush()
        self.deck.invalidate(name)

    def draw_ws(self) -> None:
        for output, rect, variant in self.ws.files():
            scale = dict(VARIANTS)[variant]
            surf, hits = self.ws.draw(output, variant, scale * core.ZOOM[variant])
            key = (rect["x"], rect["y"], variant)
            self.ws.hits[key] = hits
            self.ws.widths[key] = surf.get_width() / scale
            self.write(f"ws-{variant}@{rect['x']}_{rect['y']}", surf)
        self.flush()
        self.deck.invalidate("ws")  # the overview, when it is open

    def flush(self) -> None:
        if self.dirty:
            self.dirty = False
            core.signal_waybar()

    def open(self, name: str) -> None:
        """`bardeck open NAME[:FILTER]`: the panel on the focused output, at that bar's
        zoom. FILTER: the palette's filter to open on (`palette:switch` = Mod+BackSpace)."""
        from .ws import niri

        name, _, start = name.partition(":")
        if start and hasattr(self.panels.get(name), "start_filter"):
            self.panels[name].start_filter = start

        out = niri("FocusedOutput") or {}
        logical = out.get("logical") or {}
        monitor = self.deck.monitor_at(logical["x"], logical["y"]) if logical else None
        variant = "compact" if out.get("name", "").startswith("eDP") else "full"
        panel = self.panels.get(name)
        if panel is not None:  # where to paste back to (clip): the window the key was pressed in
            panel.target = niri("FocusedWindow")
        if not self.deck.open(name, monitor, core.ZOOM[variant]):
            core.log(f"open: no panel {name!r}")

    def message(self, msg: str) -> None:
        if msg.startswith("dictate "):
            self.dictation.message(msg[8:])
            return
        parts = msg.split()
        if len(parts) == 2 and parts[0] == "open":
            self.open(parts[1])
            return
        if len(parts) < 7:
            return
        verb, strip = parts[0], parts[1]
        cx, mx, my, px = (int(v) for v in parts[2:6])
        variant = parts[6]
        if strip == "ws" and verb == "right":  # the overview: a right click opens it, another closes it
            if self.deck.shown and self.deck.panel is self.panels["ws"]:
                self.deck.hide()
            else:
                self.deck.message("right", "ws", float(cx), self.deck.monitor_at(mx, my), core.ZOOM.get(variant, 1.0))
            return
        if strip == "ws":
            key = (mx, my, variant)
            # The click is in bar (zoomed) px; the click map in the code's own px.
            local = (px - (cx - self.ws.widths.get(key, 0) / 2)) / core.ZOOM.get(variant, 1.0)
            if verb == "click":
                self.ws.click(key, local)
            elif verb in ("scroll-up", "scroll-down"):
                self.ws.scroll(verb == "scroll-up")
            return
        if strip == "next":  # no panel: a click joins the meeting
            if verb == "click":
                self.strips["next"][0].click()
            return
        if verb in ("scroll-up", "scroll-down") and hasattr(self.strips.get(strip, (None,))[0], "scroll"):
            self.strips[strip][0].scroll(verb == "scroll-up")  # audio: the volume
            self.strip_changed(strip)
            return
        self.deck.message(verb, strip, float(cx), self.deck.monitor_at(mx, my), core.ZOOM.get(variant, 1.0))
        if verb == "click":
            self.s.poke()


def daemon() -> int:
    os.makedirs(RUN_DIR, exist_ok=True)
    libc = ctypes.CDLL("libc.so.6")
    libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG: go when waybar goes
    lock = open(f"{RUN_DIR}/daemon.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # both bars start one; the second waits here
    libc.prctl(15, b"bardeck", 0, 0, 0)  # PR_SET_NAME
    os.nice(5)

    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    d = Daemon()
    ctl = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    path = f"{RUN_DIR}/ctl"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    ctl.bind(path)
    ctl.setblocking(False)

    # Act from an idle callback at default priority, never straight from a source
    # above GDK's: GDK starts a Wayland read in its source's prepare step, a
    # higher-priority dispatch skips the check step that finishes it, and the
    # layer-shell map then waits for that read for ever (seen: the first click froze
    # the daemon inside show_all).
    def on_ctl(*_args) -> bool:
        while True:
            try:
                msg = ctl.recv(8192).decode(errors="replace")  # dictate's datagrams carry text
            except BlockingIOError:
                return True
            GLib.idle_add(lambda msg=msg: d.message(msg) or False)

    GLib.io_add_watch(ctl.fileno(), GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN, on_ctl)
    Gtk.main()
    return 0


def render(argv: list[str]) -> int:
    """`render FILE STRIP [compact]` and `panel FILE PANEL`: draw one to a PNG."""
    scale = int(argv[argv.index("--scale") + 1]) if "--scale" in argv else 1
    warm = float(argv[argv.index("--warm") + 1]) if "--warm" in argv else 2.0
    os.makedirs(RUN_DIR, exist_ok=True)
    s, quota, strips, panels = build()
    end = time.time() + warm
    while True:
        s.tick()
        if time.time() >= end:
            break
        time.sleep(1)
    s._slow()
    out, what = argv[2], argv[3]
    if argv[1] == "render":
        variant = "compact" if "compact" in argv[4:] else "full"
        scale = scale * core.ZOOM[variant]
        if what == "quota":
            quota.changed()
            surf = quota.strips(variant, scale)
        elif what == "ws":
            from .ws import WsStrip
            w = WsStrip(lambda: None)
            w.load()
            name = next(iter(w.outputs))
            surf, _ = w.draw(name, variant, scale)
        else:
            if what == "cam":
                strips[what][0].cam.read_now()
            surf = strips[what][0].draw(variant, scale)
        surf.write_to_png(out)
        return 0
    import cairo

    p = panels[what]
    if what == "quota":
        quota.changed()
    if what == "sys":
        s.want_top = True
        s._top(time.monotonic())
        time.sleep(1)
        s._top(time.monotonic())
    p.opened()
    if what == "net":  # the network list is read only while the panel is open
        s._slow()
    if what == "dev":  # the device list too, and its mirror waits for a main loop
        s.bt.load()
    if what == "cam":  # fakecam is read on the daemon's thread: once, here
        p.cam.read_now()
    w, h = p.size()
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w * scale, h * scale)
    surf.set_device_scale(scale, scale)
    p.draw(cairo.Context(surf), core.Hits())
    surf.write_to_png(out)
    return 0


def send_open(name: str) -> int:
    """`bardeck open NAME`: one datagram to the daemon (bin/bardeck sends it without
    importing this module: Mod+D should not wait 0.2 s for cairo and Pango)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        try:
            s.sendto(f"open {name}".encode(), f"{RUN_DIR}/ctl")
        except OSError as err:
            print(f"bardeck: no daemon ({err})", file=sys.stderr)
            return 1
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "open" and len(argv) > 2:
        return send_open(argv[2])
    if cmd == "daemon":
        return daemon()
    if cmd == "css":
        write_css()
        return 0
    if cmd in ("render", "panel") and len(argv) > 3:
        return render(argv)
    print(__doc__, file=sys.stderr)
    return 2
