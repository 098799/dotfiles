"""The dictation pill: rcmon's dictate.py (Mod+Alt+V) shows what it hears here.

Not a Deck panel: the Deck takes the keyboard for a key-opened panel, and dictation
must leave the focus where it is (wtype types into the focused window). So it is its
own resident layer surface, built once and hidden: an opening is a map and a draw
(~20 ms), where a GTK process of its own took ~350 ms to its first frame.

dictate.py sends a datagram per change to the daemon's socket (main.Daemon.message):
`dictate {json}`, the json holding only what changed:

    {"state": "connecting" | "listening" | "finishing" | "done" | "cancelled" | "error",
     "target": "work:1.0 · claude", "kind": "tmux" | "wtype", "pid": 1234}
    {"level": 0.42}   every 50 ms      {"interim": "the open turn"}
    {"final": "a typed turn", "words": 12}   {"note": "sent ⏎"}   {"error": "..."}

It looks like the palette (Mod+D) and sits where the palette opens, so it does not
cover a terminal's input line at the bottom: the palette's frame, an accent-bordered
field with the words, chips under it. Clicks: only the pill takes them. A click stops
the dictation (SIGINT to dictate.py, as the key again); a click on an ended pill
closes it.

dictate.py's Enter / Escape binds (/run/user/UID/niri-dictate.kdl): given back here
when the pill hides, and when dictate.py goes silent for DEAD_S (killed), unless a new
dictation holds dictate.py's lock.
"""

from __future__ import annotations

import collections
import fcntl
import json
import math
import os
import signal
import time

import cairo
from gi.repository import GLib, Gtk, GtkLayerShell

from . import core
from .core import rgba, text

GLYPH = {
    "connecting": "\U000f036c", "listening": "\U000f036c", "finishing": "\U000f036c",  # microphone
    "done": "\U000f012c", "cancelled": "\U000f0156", "error": "\U000f0026",  # check, close, alert
    "paused": "\U000f036d",  # microphone-off
}
GLYPH_TMUX, GLYPH_WINDOW, GLYPH_RETURN = "\U000f018d", "\U000f05af", "\U000f0311"  # console, window, return
GLYPH_CLIPBOARD = "\U000f0147"  # clipboard-text: no window had the focus and no tmux client ran
TONE = {"connecting": "warn", "listening": "hit", "finishing": "info", "done": "ok", "cancelled": "dim",
        "error": "hit", "paused": "dim"}
ENDED = ("done", "cancelled", "error")
HOLD = {"done": 0.9, "cancelled": 0.5, "error": 4.0}
FADE_IN, FADE_OUT = 0.12, 0.18
DEAD_S = 2.5  # no word from dictate.py this long while it listens: it was killed
BARS = 22
W = 620
KEYS_FILE = f"/run/user/{os.getuid()}/niri-dictate.kdl"
LOCK_FILE = f"{os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'}/dictate/dictate.lock"


class Model:
    """What dictate.py said; the drawing reads only this."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.state = "connecting"
        self.target, self.kind, self.pid = "", "tmux", 0
        self.committed = self.interim = self.note = self.error = ""
        self.words = 0
        self.level = self.raw = 0.0
        self.levels = collections.deque([0.0] * BARS, maxlen=BARS)
        now = time.monotonic()
        self.born = self.heard = now
        self.since = None  # listening since
        self.ended = None  # entered an ended state at
        self.flash = -10.0  # a turn was typed at

    def apply(self, msg: dict) -> None:
        now = time.monotonic()
        self.heard = now
        if "state" in msg:
            self.state = msg["state"]
            if self.state == "listening" and self.since is None:
                self.since = now
            if self.state in ENDED and self.ended is None:
                self.ended = now
        for k in ("target", "kind", "pid", "interim", "note", "error", "words"):
            if k in msg:
                setattr(self, k, msg[k])
        if "final" in msg:
            self.committed = (self.committed + " " + msg["final"]).strip()[-600:]
            self.flash = now
        if "level" in msg:
            self.raw = msg["level"]
            self.levels.append(msg["level"])

    def tick(self) -> None:
        # fast attack, slow release: the orb jumps with a syllable and settles softly
        self.level += (self.raw - self.level) * (0.55 if self.raw > self.level else 0.12)
        if self.state != "listening":
            self.raw *= 0.8

    def alpha(self, now: float) -> float:
        a = min(1.0, (now - self.born) / FADE_IN)
        if self.ended is not None:
            a = min(a, max(0.0, 1 - (now - self.ended - HOLD.get(self.state, 0.9)) / FADE_OUT))
        return a


def give_keys_back() -> None:
    """Empty dictate.py's niri keys file, unless a dictation runs (it holds the lock)."""
    try:
        with open(LOCK_FILE, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.exists(KEYS_FILE) and os.path.getsize(KEYS_FILE):
                open(KEYS_FILE, "w").close()
    except OSError:
        pass


def field_lines(cr, model: Model, width: float, size: float) -> tuple[str, int]:
    """Markup for the field: the typed tail, then the open turn; at most two lines."""
    from gi.repository import Pango

    esc = GLib.markup_escape_text
    flash = max(0.0, 1 - (time.monotonic() - model.flash) / 0.8)
    typed_c = core.mix(core.PALETTE["title"], core.PALETTE["ok"], 0.85 * flash)

    def markup(committed: str) -> str:
        parts = []
        if committed:
            parts.append(f'<span foreground="{typed_c}">{esc(committed, -1)}</span>')
        if model.interim:
            parts.append(f'<span foreground="{core.PALETTE["dim"]}">{esc(model.interim, -1)}</span>')
        return " ".join(parts)

    committed = model.committed
    lay = core.layout(cr, "", size, markup=True)
    lay.set_width(int(width * Pango.SCALE))
    lay.set_wrap(Pango.WrapMode.WORD_CHAR)
    shown = markup(committed)
    lay.set_markup(shown, -1)
    while lay.get_line_count() > 2 and committed:  # drop whole words from the front
        cut = committed.find(" ", 10)
        committed = committed[cut + 1 :] if cut > 0 else ""
        shown = markup(("… " + committed) if committed else "")
        lay.set_markup(shown, -1)
    return shown, lay.get_line_count()


def draw(cr, model: Model, now: float, hits: core.Hits | None = None) -> tuple[float, float]:
    """The pill at (0, 0) in panel px. Returns its size."""
    from gi.repository import Pango, PangoCairo

    tone = TONE.get(model.state, "hit")
    ended = model.state in ENDED
    P, FS = 16, 17  # the palette's padding and field font size
    field_x, field_w = 62, W - 62 - P
    text_w = field_w - 24 - (BARS * 4 + 12 if not ended else 0)

    # field text first: its height sets the pill's
    if ended:
        n = model.words
        head = {"done": f"{n} word{'s' if n != 1 else ''} typed" if n else "nothing heard",
                "cancelled": "cancelled", "error": model.error or "dictation failed"}[model.state]
        sub = {"done": model.note, "cancelled": f"{n} word{'s' if n != 1 else ''} typed before" if n else "nothing typed",
               "error": ""}[model.state]
        body = (f'<span foreground="{core.PALETTE["title" if model.state != "error" else "hit"]}" weight="bold">'
                f'{GLib.markup_escape_text(head, -1)}</span>')
        if sub:
            body += f'   <span foreground="{core.PALETTE["dim"]}">{GLib.markup_escape_text(sub, -1)}</span>'
        lines = 1
    else:
        body, lines = field_lines(cr, model, text_w, FS)
        if not body:
            hint = {"connecting": "connecting…", "finishing": "the last words…",
                    "paused": "paused — space resumes"}.get(model.state, "listening — speak")
            body = f'<span foreground="{core.PALETTE["dim"]}">{hint}</span>'
            lines = 1
    line_h = FS * 1.32
    fh = max(38, 14 + lines * line_h)
    H = 12 + fh + 10 + 22 + 10

    core.panel_frame(cr, W, H)

    # the orb: the tone's disc with the state's glyph; while listening a glow and a ring follow the voice
    ox, oy = P + 20, 12 + fh / 2
    lvl = model.level
    if model.state == "listening":
        glow_r = 18 + 14 * lvl
        g = cairo.RadialGradient(ox, oy, 6, ox, oy, glow_r)
        g.add_color_stop_rgba(0, *rgba(tone, 0.45))
        g.add_color_stop_rgba(1, *rgba(tone, 0.0))
        cr.set_source(g)
        cr.arc(ox, oy, glow_r, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(*rgba(tone, 0.35 + 0.45 * lvl))
        cr.set_line_width(1.4)
        cr.arc(ox, oy, 15 + 5 * lvl, 0, 2 * math.pi)
        cr.stroke()
    r = 13 + (1.5 * lvl if model.state == "listening" else 0)
    cr.arc(ox, oy, r, 0, 2 * math.pi)
    cr.set_source_rgba(*rgba(tone))
    cr.fill()
    if model.state in ("connecting", "finishing"):
        spin = now * 5
        cr.set_source_rgba(*rgba(tone))
        cr.set_line_width(2)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.arc(ox, oy, r + 4, spin, spin + 1.8)
        cr.stroke()
    core.icon(cr, ox, oy, GLYPH.get(model.state, GLYPH["listening"]), 16, "bg", align=0.5)

    # the field, as the palette's: bg1 with a 1.3 px border in the state's tone
    fy = 12
    core.rrect(cr, field_x + 0.5, fy + 0.5, field_w - 1, fh - 1, 9)
    cr.set_source_rgba(*rgba("bg1"))
    cr.fill_preserve()
    cr.set_source_rgba(*rgba(tone, 1.0 if not ended else 0.6))
    cr.set_line_width(1.3)
    cr.stroke()
    lay = core.layout(cr, "", FS, markup=True)
    lay.set_width(int(text_w * Pango.SCALE))
    lay.set_wrap(Pango.WrapMode.WORD_CHAR)
    lay.set_spacing(int((line_h - FS * 1.17) * Pango.SCALE))
    lay.set_markup(body, -1)
    lw, lh = lay.get_pixel_size()
    tx, ty = field_x + 12, fy + (fh - lh) / 2
    cr.move_to(tx, ty)
    PangoCairo.show_layout(cr, lay)
    if model.state == "listening" and int(now * 1.8) % 2 == 0:  # the caret, as the palette's
        last = lay.get_line_readonly(lay.get_line_count() - 1)
        _ink, logical = last.get_pixel_extents()
        cx = tx + logical.x + logical.width + 2
        cy = ty + lh - line_h + 5
        cr.rectangle(cx, cy, 1.5, line_h - 10)
        cr.set_source_rgba(*rgba("accent"))
        cr.fill()
    if not ended:  # the live waveform at the field's right end
        bx = field_x + field_w - 12 - BARS * 4
        live = model.state == "listening"
        for i, v in enumerate(model.levels):
            h = 3 + (20 * v if live else 0)
            core.rrect(cr, bx + i * 4, oy - h / 2, 2.5, h, 1.25)
            cr.set_source_rgba(*rgba(tone if live else "dim", 0.2 + 0.75 * (i + 1) / BARS))
            cr.fill()

    # the row under it: a chip for where the words go, its name, then keys or the clock
    y = fy + fh + 10
    mid = y + 11
    kind_label, kind_tone, kind_glyph = {"tmux": ("tmux", "info", GLYPH_TMUX),
                                         "clipboard": ("clipboard", "warn", GLYPH_CLIPBOARD)}.get(
        model.kind, ("window", "purple", GLYPH_WINDOW))
    cw = core.text_w(cr, kind_label, 10) + 30
    x = field_x
    core.rrect(cr, x + 0.5, mid - 8.5, cw - 1, 17, 8.5)
    cr.set_source_rgba(*rgba(kind_tone, 0.10))
    cr.fill_preserve()
    cr.set_source_rgba(*rgba(kind_tone, 0.6))
    cr.set_line_width(1)
    cr.stroke()
    core.icon(cr, x + 9, mid, kind_glyph, 12, kind_tone)
    text(cr, x + 22, mid, kind_label, 10, kind_tone, valign=0.5)
    x += cw + 8

    secs = int((model.ended or now) - model.since) if model.since else 0
    clock = f"{secs // 60}:{secs % 60:02d}"
    right = W - P
    right -= text(cr, right, mid, clock, 11, "dim", align=1, valign=0.5) + 12
    if model.state in ("connecting", "listening", "paused"):
        keys = (("esc", "cancel"), ("␣", "resume" if model.state == "paused" else "pause"), ("⏎", "send"))
        for key, what in keys:  # right to left
            ww = core.text_w(cr, what, 10)
            text(cr, right, mid, what, 10, "dim", align=1, valign=0.5)
            right -= ww + 5
            kw = core.text_w(cr, key, 10) + 10
            core.rrect(cr, right - kw + 0.5, mid - 8.5, kw - 1, 17, 4)
            cr.set_source_rgba(*rgba("bg1"))
            cr.fill_preserve()
            cr.set_source_rgba(*rgba("bg2"))
            cr.set_line_width(1)
            cr.stroke()
            text(cr, right - kw / 2, mid, key, 10, "fg2", align=0.5, valign=0.5)
            right -= kw + 12
    text(cr, x, mid, model.target, 11, "dim", valign=0.5, width=max(20, right - x - 4))
    return W, H


class DictationPill:
    """The resident surface. message() takes dictate.py's datagrams (main loop)."""

    FREE_TOP = 0.12  # where the palette opens: Deck.FREE_TOP

    def __init__(self):
        from .ws import niri

        self.niri = niri
        self.model = Model()
        self.shown = False
        self.timer = 0
        self.zoom = 1.0
        self.rect: tuple[int, int, int, int] | None = None
        self.shaped = None
        win = self.win = Gtk.Window()
        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_namespace(win, "bardeck-dictation")
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                     GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(win, edge, True)
        GtkLayerShell.set_exclusive_zone(win, 0)  # under the bar, as the Deck
        GtkLayerShell.set_keyboard_mode(win, GtkLayerShell.KeyboardMode.NONE)
        visual = win.get_screen().get_rgba_visual()
        if visual is not None:
            win.set_visual(visual)
        win.set_app_paintable(True)
        from gi.repository import Gdk

        win.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        win.connect("draw", self.on_draw)
        win.connect("button-press-event", self.on_press)
        win.connect("realize", lambda w: w.get_window().input_shape_combine_region(cairo.Region(), 0, 0))

    def message(self, payload: str) -> None:
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        if msg.get("state") == "connecting" or not self.shown:
            self.open()
        self.model.apply(msg)

    def open(self) -> None:
        from .deck import Deck

        self.model.reset()
        out = self.niri("FocusedOutput") or {}
        logical = out.get("logical") or {}
        monitor = Deck.monitor_at(logical["x"], logical["y"]) if logical else None
        if monitor is not None:
            GtkLayerShell.set_monitor(self.win, monitor)
        self.zoom = core.ZOOM["compact" if out.get("name", "").startswith("eDP") else "full"]
        self.shaped = None
        if not self.shown:
            self.shown = True
            self.win.show_all()
        if not self.timer:
            self.timer = GLib.timeout_add(16, self.frame)

    def frame(self) -> bool:
        m, now = self.model, time.monotonic()
        m.tick()
        if m.state not in ENDED and now - m.heard > DEAD_S:  # paused still sends levels
            m.apply({"state": "error", "error": "dictate stopped answering"})
            give_keys_back()
        if m.ended is not None and m.alpha(now) <= 0:
            self.hide()
            return False
        self.win.queue_draw()
        self.shape()
        return True

    def hide(self) -> None:
        self.timer = 0
        self.shown = False
        self.win.hide()
        give_keys_back()

    def shape(self) -> None:
        gdk = self.win.get_window()
        if gdk is None or self.rect == self.shaped:
            return
        region = cairo.Region(cairo.RectangleInt(*self.rect)) if self.rect else cairo.Region()
        gdk.input_shape_combine_region(region, 0, 0)
        self.shaped = self.rect

    def on_draw(self, _w, cr) -> bool:
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if not self.shown:
            return False
        now = time.monotonic()
        a = self.model.alpha(now)
        width = self.win.get_allocated_width()
        z = self.zoom
        rise = (1 - min(1.0, (now - self.model.born) / 0.18)) * 8
        x = round((width - W * z) / 2)
        y = max(6, round(self.win.get_allocated_height() * self.FREE_TOP)) - rise
        cr.push_group()
        cr.translate(x, y)
        cr.scale(z, z)
        w, h = draw(cr, self.model, now)
        cr.pop_group_to_source()
        cr.paint_with_alpha(a)
        self.rect = (int(x), int(y), int(w * z), int(h * z))
        return False

    def on_press(self, *_a) -> bool:
        m = self.model
        if m.state in ENDED:
            self.hide()
        elif m.pid:
            try:
                os.kill(int(m.pid), signal.SIGINT)
            except (ProcessLookupError, ValueError):
                self.hide()
        return True


def demo(path: str, state: str = "listening", scale: float = 2.0) -> None:
    """A frame to a PNG, on the bar's wallpaper-less background: `python -c` checks of the look."""
    core.load_theme()
    m = Model()
    m.born -= 5
    m.since = time.monotonic() - 12
    m.apply({"state": state, "target": "legartis-W-2:0.0 · claude", "kind": "tmux", "words": 42})
    if state in ("listening", "finishing"):
        m.committed = "Consider the new Gemini Live model that we enabled in rcmon."
        m.interim = "Do you think we can write a plugin for tmux so I can dictate"
        for v in (0.1, 0.3, 0.6, 0.8, 0.5, 0.7, 0.9, 0.6, 0.4, 0.7, 0.5, 0.3, 0.6, 0.8, 0.7, 0.5, 0.2, 0.4, 0.6, 0.7, 0.9, 0.6):
            m.apply({"level": v})
        m.level = 0.6
    if state == "error":
        m.error = "gemini setup refused: API key not valid"
    if state == "done":
        m.note = "sent ⏎"
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, int((W + 40) * scale), int(150 * scale))
    cr = cairo.Context(surf)
    cr.scale(scale, scale)
    cr.set_source_rgba(*rgba("bg1"))
    cr.paint()
    cr.translate(20, 20)
    draw(cr, m, time.monotonic() - 0.01 if state != "listening" else math.floor(time.monotonic() * 1.8) / 1.8 + 0.01)
    surf.write_to_png(path)
