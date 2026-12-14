"""Always-on-top desktop overlay showing Claude subscription usage.

A small frameless widget that floats above the desktop. Drag it anywhere; the
position is remembered. Right-click for the menu, double-click to open the
usage page. The arrow top-right folds it down to one line (label, percentage,
and a ⚠ if a run won't fit) and back out.

Three presets, switchable live and shared with the tray icon:
  badge   flat tile with the percentage as a big number
  bucket  tapered pail that fills up as usage climbs
  pie     round donut dial

Appearance (right-click -> Appearance...):
  Size        60%-250% slider
  Opacity     25%-100% slider
  Ghost mode  drops the panel entirely -- only the figure and text remain

Run estimate (right-click -> Estimate for), once usage_learn.py has a model:
  a faint band above the fill shows where a typical run of the chosen type
  would take the 5-hour window, a thin mark where a bad one would, and one
  line of text says whether it fits -- or warns to wait for the reset.

Uses Tkinter only (Python standard library) -- no pystray, no Pillow -- so it
runs anywhere Python has Tk, including macOS and Linux.

Recent prompts (right-click -> Recent prompts...): what your last prompts took
in time and share of the limits, and what a prompt takes on each model.

Reads only local files: the mirror written by statusline.py, the model written
by usage_learn.py and, for that window, Claude Code's transcripts. No network
calls, no credentials, no API key. Costs nothing to run.

Windows:  pythonw.exe overlay.pyw
macOS:    python3 overlay.pyw
"""
import os
import sys
import threading
import time
import webbrowser

try:
    import tkinter as tk
except Exception:  # pragma: no cover - Tk missing
    sys.stderr.write("tkinter is required. On Debian/Ubuntu: sudo apt install python3-tk\n")
    raise SystemExit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import usage_core as core
import usage_drop as drop
import usage_tk as utk

POLL_MS = 5000
BASE_GRAPHIC = 58     # canvas size for bucket / pie at 100%
DARK_BG = "#26262a"   # backdrop for the graphic styles
TRACK = "#3d3d42"     # unfilled portion of the pie
FG_MAIN = "#ffffff"
FG_DIM = "#e6e6e6"
FG_HEAD = "#9a9aa2"
FG_HEAD_ON_COLOUR = "#ffffff"

# Chroma key for ghost mode. Windows renders every pixel of exactly this colour
# fully transparent, which is what removes the panel. Deliberately an odd value
# so nothing we actually draw collides with it.
GHOST_KEY = "#010203"
FG_GHOST_SUB = "#d8d8de"

FONT = "Segoe UI" if sys.platform.startswith("win") else \
       ("Helvetica Neue" if sys.platform == "darwin" else "DejaVu Sans")


class Overlay:
    def __init__(self):
        self.cfg = core.load_config()
        self.style = core.get_style(self.cfg)
        self.scale = core.get_scale(self.cfg)
        self.ghost = core.get_ghost(self.cfg)
        self.estimate_for = core.get_estimate_for(self.cfg)
        self.folded = core.get_folded(self.cfg)
        self._positioned = False  # until then there's no real position to re-clamp
        self._ghost_ok = True     # does this platform support -transparentcolor?
        self._settings = None
        self._prompts = None
        self._apply_job = None
        self._catcher = None      # ghost mode's click surface, see _sync_catcher

        self.root = tk.Tk()
        self.root.title("Claude usage")
        self.root.overrideredirect(True)          # frameless, no taskbar entry
        self.root.attributes("-topmost", True)

        self.frame = tk.Frame(self.root, bg=DARK_BG, padx=10, pady=7)
        self.frame.pack(fill="both", expand=True)

        self._drag = None
        self._moved_to = None
        self._last_key = None
        self._tip = None        # hover tooltip window, while shown
        self._tip_job = None
        self._tip_text = ""
        self.root.bind("<Enter>", self._tip_enter, add="+")
        self.root.bind("<Leave>", self._tip_leave, add="+")
        self.root.bind("<Configure>", self._on_configure, add="+")
        self._bind_mouse(self.root)

        self._build_menu()
        self._apply_alpha()
        self._apply_ghost()
        self._build_content()

        # Fill in the real text first, so the window is measured at its final
        # size rather than at the width of the "--" placeholder.
        self.refresh()
        self._restore_position()
        # Deferred on purpose -- see _float_above_macos: the window has to be
        # mapped before the level sticks.
        self.root.after(300, self._float_above_macos)
        self.root.after(POLL_MS, self._tick)
        # Drop a folder on the widget to start Claude Code there (Windows).
        drop.enable(self.root, self.on_drop)
        self._sync_catcher()

    # ---------- appearance helpers ----------

    def _float_above_macos(self):
        """Actually make the badge stay on top on macOS.

        `-topmost` is a no-op under the Tk 8.5 that ships with Apple's system
        Python: measured with CGWindowListCopyWindowInfo, the window still comes
        out at layer 0 (normal), so the badge is created correctly, sits at the
        right coordinates, reports onscreen=True -- and is buried behind every
        ordinary window. It looks exactly like it never launched.

        So we set the NSWindow level ourselves. This runs deferred, via after(),
        because it only takes once the window has actually been mapped: called
        inline during __init__ -- even after update() -- the level is reset and
        the window stays at layer 0.

        REJECTED ALTERNATIVE, do not reintroduce: promoting the window to the
        Aqua `floating` class with ::tk::unsupported::MacWindowStyle also reaches
        layer 3, and looks like the tidier, dependency-free fix. It is not. It
        quietly undoes overrideredirect -- the badge comes back with a full title
        bar and traffic lights, 24px taller, and its content never renders, i.e.
        an empty decorated window. Both the class change and the blank body were
        reproduced directly.

        pyobjc is already a macOS requirement for the tray, but the overlay is
        meant to run on the standard library alone, so a missing AppKit costs
        always-on-top and nothing else.
        """
        if sys.platform != "darwin":
            return
        try:
            import AppKit
            app = AppKit.NSApp()
            if app is None:
                return
            for window in app.windows():
                window.setLevel_(AppKit.NSFloatingWindowLevel)
        except Exception:
            pass

    def _f(self, size):
        """Scale a font size, keeping it legible at the smallest setting."""
        return max(6, int(round(size * self.scale)))

    @property
    def graphic(self):
        return max(24, int(round(BASE_GRAPHIC * self.scale)))

    @property
    def panel_bg(self):
        """Background for panels: the chroma key when ghosting, else dark."""
        return GHOST_KEY if (self.ghost and self._ghost_ok) else DARK_BG

    def _apply_alpha(self):
        try:
            self.root.attributes("-alpha", core.get_alpha(self.cfg))
        except Exception:
            pass

    def _apply_ghost(self):
        """Turn the chroma key on or off.

        -transparentcolor is Windows-only. Where it isn't supported we fall back
        to the normal dark panel rather than leaving a solid block of #010203.
        """
        if self.ghost:
            try:
                self.root.attributes("-transparentcolor", GHOST_KEY)
                self._ghost_ok = True
            except tk.TclError:
                self._ghost_ok = False
        else:
            try:
                self.root.attributes("-transparentcolor", "")
            except tk.TclError:
                pass
        try:
            self.root.configure(bg=self.panel_bg)
        except Exception:
            pass

    # ---------- ghost mode's click surface ----------

    def _sync_catcher(self):
        """Make the whole widget clickable in ghost mode, not just its pixels.

        Windows sends clicks on chroma-keyed pixels to whatever is behind the
        window, which leaves only the letters and lines to hit. So a second
        window sits right behind the widget, too faint to see but not fully
        transparent, and takes the clicks (and folder drops) that fall through.
        """
        try:
            if not (self.ghost and self._ghost_ok):
                if self._catcher is not None:
                    self._catcher.withdraw()
                return
            if self._catcher is None:
                win = tk.Toplevel(self.root, bg="#000000")
                win.overrideredirect(True)
                win.attributes("-alpha", 0.01)  # 0 would let clicks through again
                win.attributes("-topmost", True)
                self._bind_mouse(win)
                win.bind("<Button-1>", self._catcher_press)
                win.bind("<Double-Button-1>", self._catcher_double)
                win.bind("<Enter>", self._tip_enter)
                win.bind("<Leave>", self._tip_leave)
                self._catcher = win
                self._place_catcher()
                drop.enable(win, self.on_drop)
            else:
                self._place_catcher()
                self._catcher.deiconify()
            self._catcher.lower(self.root)
        except tk.TclError:
            pass

    def _place_catcher(self):
        self._catcher.geometry("%dx%d+%d+%d" % (
            self.root.winfo_width(), self.root.winfo_height(),
            self.root.winfo_x(), self.root.winfo_y()))

    def _on_configure(self, event):
        # Also fires for every child widget; only the window itself matters.
        if event.widget is self.root and self._catcher is not None:
            try:
                self._place_catcher()
            except tk.TclError:
                pass

    def _on_arrow(self, event):
        """Is the pointer on the fold arrow? Its gaps fall through as well."""
        w = self.lbl_fold
        return (0 <= event.x_root - w.winfo_rootx() < w.winfo_width()
                and 0 <= event.y_root - w.winfo_rooty() < w.winfo_height())

    def _catcher_press(self, event):
        # A click can raise the catcher; keep it behind the widget.
        self._catcher.lower(self.root)
        if self._on_arrow(event):
            return self.on_fold(event)
        self.on_press(event)

    def _catcher_double(self, event):
        if self._on_arrow(event):
            return self.on_fold(event)
        self.on_double(event)

    # ---------- layout ----------

    def _build_content(self):
        """(Re)create widgets for the current style and size."""
        for child in self.frame.winfo_children():
            child.destroy()
        self.canvas = None

        bg = self.panel_bg
        # The frame itself survives a rebuild, and the badge style tints it with
        # the usage colour. Reset it, or switching to bucket/pie leaves a
        # coloured border around the dark widget where the padding shows through.
        pad = max(4, int(round(10 * self.scale)))
        self.frame.configure(bg=bg, padx=pad, pady=max(3, int(round(7 * self.scale))))

        # Always label it. A filling bucket next to a clock reads as a battery
        # indicator otherwise. Folded, the header is all that's left, so it
        # carries the percentage too.
        self.head = tk.Frame(self.frame, bg=bg)
        self.head.pack(fill="x")
        self.lbl_head = tk.Label(self.head, text="CLAUDE USAGE", bg=bg, fg=FG_HEAD,
                                 font=(FONT, self._f(7), "bold"))
        self.lbl_head.pack(side="left")
        self.lbl_mini = tk.Label(self.head, text="", bg=bg, fg=FG_MAIN,
                                 font=(FONT, self._f(9), "bold"))
        if self.folded:
            self.lbl_mini.pack(side="left", padx=(max(3, int(5 * self.scale)), 0))
        self.lbl_fold = tk.Label(self.head, text="▾" if self.folded else "▴",
                                 bg=bg, fg=FG_HEAD, cursor="hand2",
                                 font=(FONT, self._f(9), "bold"))
        self.lbl_fold.pack(side="right", padx=(max(4, int(8 * self.scale)), 0))

        self.body = tk.Frame(self.frame, bg=bg)
        if not self.folded:
            self.body.pack(fill="both", expand=True, pady=(max(1, int(3 * self.scale)), 0))

        if self.style == "badge":
            self.lbl_pct = tk.Label(self.body, text="--", bg=bg, fg=FG_MAIN,
                                    font=(FONT, self._f(22), "bold"))
            self.lbl_pct.pack(anchor="w")
            self.lbl_sub = tk.Label(self.body, text="", bg=bg, fg=FG_DIM,
                                    font=(FONT, self._f(8)), justify="left")
            self.lbl_sub.pack(anchor="w")
            run_parent = self.body
        else:
            row = tk.Frame(self.body, bg=bg)
            row.pack(fill="both", expand=True)
            g = self.graphic
            self.canvas = tk.Canvas(row, width=g, height=g, bg=bg,
                                    highlightthickness=0, bd=0)
            self.canvas.pack(side="left", padx=(0, max(4, int(9 * self.scale))))
            text = tk.Frame(row, bg=bg)
            text.pack(side="left", anchor="center")
            self.lbl_pct = tk.Label(text, text="--", bg=bg, fg=FG_MAIN,
                                    font=(FONT, self._f(15), "bold"))
            self.lbl_pct.pack(anchor="w")
            self.lbl_sub = tk.Label(text, text="", bg=bg, fg=FG_DIM,
                                    font=(FONT, self._f(8)), justify="left")
            self.lbl_sub.pack(anchor="w")
            run_parent = text

        # The run estimate line. refresh() packs it only when there's something
        # to say, so without a model the widget looks exactly as before.
        self.lbl_run = tk.Label(run_parent, text="", bg=bg, fg=FG_DIM,
                                font=(FONT, self._f(8)), justify="left")
        self._run_shown = False

        self._bind_fold()
        self._last_key = None  # force a redraw into the new widgets

    def _build_menu(self):
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Open usage page", command=self.open_usage)
        self.menu.add_command(label="Recent prompts...", command=self.open_prompts)
        if sys.platform.startswith("win"):
            # Refreshed by on_menu just before the menu opens, so the list is
            # never stale. Not with postcommand, which rebuilds the entries
            # while the submenu is up -- see _fill_projects_menu.
            self._projects_menu = tk.Menu(self.menu, tearoff=0)
            self.menu.add_cascade(label="Start Claude in", menu=self._projects_menu)
            self._fill_projects_menu()
        self.menu.add_separator()

        self._style_var = tk.StringVar(value=self.style)
        styles = tk.Menu(self.menu, tearoff=0)
        for s in core.STYLES:
            styles.add_radiobutton(label=core.STYLE_LABELS[s], value=s,
                                   variable=self._style_var,
                                   command=lambda s=s: self.set_style(s))
        self.menu.add_cascade(label="Style", menu=styles)

        self._estimate_var = tk.StringVar(value=self.estimate_for)
        self._estimate_menu = tk.Menu(self.menu, tearoff=0, postcommand=self._fill_estimate_menu)
        self._fill_estimate_menu()
        self.menu.add_cascade(label="Estimate for", menu=self._estimate_menu)

        self._ghost_var = tk.BooleanVar(value=self.ghost)
        self.menu.add_checkbutton(label="Ghost mode", variable=self._ghost_var,
                                  command=lambda: self.set_ghost(self._ghost_var.get()))
        self._folded_var = tk.BooleanVar(value=self.folded)
        self.menu.add_checkbutton(label="Folded", variable=self._folded_var,
                                  command=lambda: self.set_folded(self._folded_var.get()))
        self.menu.add_command(label="Appearance...", command=self.open_settings)

        self.menu.add_separator()
        self.menu.add_command(label="Reset position", command=self.reset_position)
        self.menu.add_separator()
        self.menu.add_command(label="Quit", command=self.quit)

    def _bind_mouse(self, window):
        """Bind a top-level window only, never its children as well: Tk passes
        a child's events on to its toplevel's bindings, so binding both ran
        every handler twice -- and the menu came straight back after a pick."""
        window.bind("<Button-1>", self.on_press)
        window.bind("<B1-Motion>", self.on_drag)
        window.bind("<ButtonRelease-1>", self.on_release)
        window.bind("<Double-Button-1>", self.on_double)
        # Button-3 is right-click everywhere; Button-2 is right-click on some Macs.
        window.bind("<Button-3>", self.on_menu)
        window.bind("<Button-2>", self.on_menu)

    def _bind_fold(self):
        # The arrow is a button, not a drag handle. A quick second click
        # arrives as <Double-Button-1>, so that folds too instead of opening
        # the usage page.
        for seq in ("<B1-Motion>", "<ButtonRelease-1>"):
            self.lbl_fold.bind(seq, lambda e: "break")
        self.lbl_fold.bind("<Button-1>", self.on_fold)
        self.lbl_fold.bind("<Double-Button-1>", self.on_fold)

    def _size(self):
        """Actual window size, falling back to the requested size.

        Before the window is mapped, winfo_width()/winfo_height() return 1 --
        not 0 -- so `or 120` does NOT catch it. Using that 1 would park the
        badge one pixel from the screen edge, i.e. almost entirely off-screen.
        winfo_reqwidth()/reqheight() are valid as soon as geometry is
        calculated, so prefer them whenever the real size isn't known yet.
        """
        self.root.update_idletasks()
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        if w <= 1:
            w = self.root.winfo_reqwidth()
        if h <= 1:
            h = self.root.winfo_reqheight()
        return max(int(w), 40), max(int(h), 24)

    def _restore_position(self):
        x = self.cfg.get("x")
        y = self.cfg.get("y")
        w, _h = self._size()
        if not isinstance(x, int) or not isinstance(y, int):
            # Default: top-right, tucked under the usual taskbar/menu bar.
            x, y = max(0, self.root.winfo_screenwidth() - w - 24), 24
        x, y = self._clamp(x, y)
        self.root.geometry("+%d+%d" % (x, y))
        self._positioned = True

    def _work_area(self, x, y):
        """(left, top, right, bottom) of the usable area where (x, y) lies.

        On Windows that is the work area of the nearest monitor, i.e. the
        screen minus the taskbar. Clamping to the full screen instead let the
        badge settle under the taskbar -- running, drawn, and invisible.
        Elsewhere, or if the call fails, the whole primary screen.
        """
        if sys.platform.startswith("win"):
            try:
                import ctypes
                from ctypes import wintypes

                class MONITORINFO(ctypes.Structure):
                    _fields_ = [("cbSize", wintypes.DWORD),
                                ("rcMonitor", wintypes.RECT),
                                ("rcWork", wintypes.RECT),
                                ("dwFlags", wintypes.DWORD)]

                user32 = ctypes.windll.user32
                user32.MonitorFromPoint.restype = wintypes.HMONITOR
                user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
                user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR,
                                                   ctypes.POINTER(MONITORINFO)]
                MONITOR_DEFAULTTONEAREST = 2
                mon = user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)),
                                              MONITOR_DEFAULTTONEAREST)
                info = MONITORINFO()
                info.cbSize = ctypes.sizeof(MONITORINFO)
                if mon and user32.GetMonitorInfoW(mon, ctypes.byref(info)):
                    r = info.rcWork
                    if r.right > r.left and r.bottom > r.top:
                        return r.left, r.top, r.right, r.bottom
            except Exception:
                pass
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _clamp(self, x, y):
        """Keep the widget fully inside the usable screen area, even if the
        display layout or the taskbar changed."""
        w, h = self._size()
        x, y = int(x), int(y)
        # Pick the monitor by the badge's centre, not its corner.
        left, top, right, bottom = self._work_area(x + w // 2, y + h // 2)
        return (max(left, min(x, right - w)),
                max(top, min(y, bottom - h)))

    def _save_position(self, x, y):
        """Persist the position, merging into whatever is on disk right now.

        Writing self.cfg wholesale would clobber a style or ghost change made
        from the tray menu since we last loaded it.
        """
        x, y = int(x), int(y)
        cfg = core.load_config()
        if (cfg.get("x"), cfg.get("y")) == (x, y):
            self.cfg = cfg
            return
        cfg["x"], cfg["y"] = x, y
        core.save_config(cfg)
        self.cfg = cfg

    def _reclamp(self):
        """Re-clamp after a size change, and remember wherever it ended up."""
        x, y = self._clamp(self.root.winfo_x(), self.root.winfo_y())
        self.root.geometry("+%d+%d" % (x, y))
        self._save_position(x, y)

    # ---------- events ----------

    # ---------- hover tooltip ----------

    def _tip_enter(self, event=None):
        """Every child widget passes its Enter/Leave through the toplevel's
        bindings, so this fires moving between labels too; only the first
        one starts the timer."""
        if self._tip is None and self._tip_job is None and self._drag is None:
            self._tip_job = self.root.after(700, self._tip_show)

    def _tip_leave(self, event=None):
        # Leaving a label for its neighbour is still inside the overlay; check
        # where the pointer actually is once the event storm has passed.
        self.root.after(50, self._tip_check)

    def _tip_check(self):
        try:
            px, py = self.root.winfo_pointerxy()
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            if x <= px < x + w and y <= py < y + h:
                return
        except Exception:
            pass
        self._tip_hide()

    def _tip_show(self):
        self._tip_job = None
        if self._drag is not None or not self._tip_text:
            return
        tip = tk.Toplevel(self.root)
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        tk.Label(tip, text=self._tip_text, justify="left", bg="#1b1b1f", fg=FG_DIM,
                 font=(FONT, 9), padx=8, pady=5, bd=1, relief="solid").pack()
        self._tip = tip
        self._tip_place()
        # macOS: -topmost doesn't stick (see _float_above_macos), and a window
        # made after startup starts at the normal level, i.e. behind other apps.
        self.root.after(50, self._float_above_macos)

    def _tip_place(self):
        """Under the overlay, right edges lined up; above it near the bottom."""
        tip = self._tip
        tip.update_idletasks()
        tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
        w, h = self._size()
        x = self.root.winfo_x() + w - tw
        y = self.root.winfo_y() + h + 6
        if y + th > self.root.winfo_screenheight():
            y = self.root.winfo_y() - th - 6
        x = max(0, min(x, self.root.winfo_screenwidth() - tw))
        tip.geometry("+%d+%d" % (x, max(0, y)))

    def _tip_hide(self):
        if self._tip_job is not None:
            try:
                self.root.after_cancel(self._tip_job)
            except Exception:
                pass
            self._tip_job = None
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None

    def _tip_update(self):
        """New numbers arrived while the tooltip is up."""
        if self._tip is None:
            return
        try:
            self._tip.winfo_children()[0].configure(text=self._tip_text)
            self._tip_place()
        except Exception:
            self._tip_hide()

    def on_press(self, event):
        self._tip_hide()
        self._drag = (event.x_root, event.y_root,
                      self.root.winfo_x(), self.root.winfo_y())
        self._moved_to = None

    def on_drag(self, event):
        if not self._drag:
            return
        sx, sy, ox, oy = self._drag
        nx, ny = ox + event.x_root - sx, oy + event.y_root - sy
        # Remember where we asked the window to go. winfo_x()/winfo_y() lag
        # behind geometry() until the event loop processes the request, so
        # reading them on release can persist the pre-drag position.
        self._moved_to = (nx, ny)
        self.root.geometry("+%d+%d" % (nx, ny))

    def on_release(self, event):
        if not self._drag:
            return
        self._drag = None
        if self._moved_to is not None:
            x, y = self._moved_to
        else:
            self.root.update_idletasks()
            x, y = self.root.winfo_x(), self.root.winfo_y()
        self._moved_to = None
        x, y = self._clamp(x, y)
        self.root.geometry("+%d+%d" % (x, y))
        self._save_position(x, y)

    def _fill_projects_menu(self):
        try:
            folders = drop.recent_projects(core.claude_dir())
        except Exception:
            folders = []
        # Rebuild only when the list changed. Tk applies menu changes to the
        # native Windows menu later, at idle; if that happens while the menu
        # is up, a click lands on an entry id that no longer exists and is
        # silently dropped. So don't touch it needlessly, and when it did
        # change, let Tk finish before the menu is shown (update_idletasks).
        if folders == getattr(self, "_projects_shown", None):
            return
        self._projects_shown = folders
        m = self._projects_menu
        m.delete(0, "end")
        for folder in folders:
            m.add_command(label=drop.menu_label(folder),
                          command=lambda f=folder: self.start_claude(f))
        if not folders:
            m.add_command(label="(no recent projects)", state="disabled")
        m.add_separator()
        m.add_command(label="Choose folder...", command=self._choose_folder)
        self.root.update_idletasks()

    def _choose_folder(self):
        try:
            from tkinter import filedialog
            folder = filedialog.askdirectory(parent=self.root, mustexist=True,
                                             title="Start Claude Code in")
        except Exception:
            return
        if folder:
            self.start_claude(os.path.normpath(folder))

    def on_drop(self, paths):
        """A folder (or a file) was dropped: open Claude Code in it."""
        folder = drop.folder_for(paths)
        if folder:
            self.start_claude(folder)

    def start_claude(self, folder):
        try:
            drop.launch_claude(folder)
        except Exception as exc:
            try:
                from tkinter import messagebox
                messagebox.showerror("Claude usage",
                                     "Couldn't start Claude Code in\n%s\n\n%s" % (folder, exc),
                                     parent=self.root)
            except Exception:
                pass

    def on_double(self, event):
        self.open_usage()

    def on_fold(self, event=None):
        self._tip_hide()
        self.set_folded(not self.folded)
        return "break"

    def on_menu(self, event):
        self._tip_hide()
        if getattr(self, "_projects_menu", None) is not None:
            self._fill_projects_menu()
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def open_usage(self):
        try:
            webbrowser.open(core.USAGE_URL)
        except Exception:
            pass

    # ---------- settings ----------

    def set_style(self, style):
        if style not in core.STYLES:
            return
        self.style = core.set_style(style)
        self.cfg = core.load_config()
        self._build_content()
        self.refresh()
        self._reclamp()  # layout size changes between presets

    def set_ghost(self, value):
        self.ghost = core.set_ghost(value)
        self.cfg = core.load_config()
        self._ghost_var.set(self.ghost)
        self._apply_ghost()
        self._build_content()
        self.refresh()
        self._reclamp()
        self._sync_catcher()

    def set_scale(self, value):
        self.scale = core.set_scale(value)
        self.cfg = core.load_config()
        self._build_content()
        self.refresh()
        self._reclamp()

    def set_folded(self, value):
        """Fold to the header line or back out, keeping the right edge -- and
        so the arrow -- where it was, since the default spot is top-right."""
        w, _h = self._size()
        right = self.root.winfo_x() + w
        self.folded = core.set_folded(value)
        self.cfg = core.load_config()
        self._folded_var.set(self.folded)
        self._build_content()
        self.refresh()
        new_w, _h = self._size()
        x, y = self._clamp(right - new_w, self.root.winfo_y())
        self.root.geometry("+%d+%d" % (x, y))
        self._save_position(x, y)

    def set_alpha(self, value):
        core.set_alpha(value)
        self.cfg = core.load_config()
        self._apply_alpha()

    def set_estimate_for(self, group):
        self.estimate_for = core.set_estimate_for(group)
        self.cfg = core.load_config()
        self._estimate_var.set(self.estimate_for)
        self.refresh()

    def _fill_estimate_menu(self):
        """Rebuilt whenever it opens: the run types are whatever the learner has
        seen so far, which grows over time."""
        menu = self._estimate_menu
        menu.delete(0, "end")
        groups = core.run_types(core.load_model())
        if self.estimate_for not in groups and self.estimate_for != core.ESTIMATE_OFF:
            groups.append(self.estimate_for)  # keep the saved choice visible before it has data
        for group in groups:
            menu.add_radiobutton(label=group, value=group, variable=self._estimate_var,
                                 command=lambda g=group: self.set_estimate_for(g))
        menu.add_separator()
        menu.add_radiobutton(label="Off", value=core.ESTIMATE_OFF, variable=self._estimate_var,
                             command=lambda: self.set_estimate_for(core.ESTIMATE_OFF))

    def _debounced(self, fn, *args):
        """Sliders fire on every pixel; rebuilding that often is wasteful."""
        if self._apply_job is not None:
            try:
                self.root.after_cancel(self._apply_job)
            except Exception:
                pass
        self._apply_job = self.root.after(120, lambda: fn(*args))

    def open_settings(self):
        if self._settings is not None:
            try:
                if self._settings.winfo_exists():
                    self._settings.lift()
                    self._settings.focus_force()
                    return
            except Exception:
                pass

        win = tk.Toplevel(self.root)
        self._settings = win
        win.title("Claude usage - appearance")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.configure(padx=14, pady=12)

        tk.Label(win, text="Size", anchor="w").pack(fill="x")
        size = tk.Scale(win, from_=int(core.SCALE_MIN * 100), to=int(core.SCALE_MAX * 100),
                        orient="horizontal", length=240, resolution=5,
                        command=lambda v: self._debounced(self.set_scale, float(v) / 100.0))
        size.set(int(round(self.scale * 100)))
        size.pack(fill="x")

        tk.Label(win, text="Opacity", anchor="w").pack(fill="x", pady=(8, 0))
        opacity = tk.Scale(win, from_=int(core.ALPHA_MIN * 100), to=100,
                           orient="horizontal", length=240, resolution=5,
                           command=lambda v: self._debounced(self.set_alpha, float(v) / 100.0))
        opacity.set(int(round(core.get_alpha(self.cfg) * 100)))
        opacity.pack(fill="x")

        ghost = tk.BooleanVar(value=self.ghost)
        tk.Checkbutton(win, text="Ghost mode (no background)", variable=ghost, anchor="w",
                       command=lambda: self.set_ghost(ghost.get())).pack(fill="x", pady=(10, 0))

        if not self._ghost_ok:
            tk.Label(win, text="Ghost mode needs Windows; falling back to the dark panel.",
                     fg="#a05020", wraplength=240, justify="left").pack(fill="x")

        tk.Button(win, text="Close", command=win.destroy).pack(anchor="e", pady=(12, 0))

        # Open next to the widget rather than in the screen corner.
        try:
            win.update_idletasks()
            win.geometry("+%d+%d" % (max(0, self.root.winfo_x() - 60),
                                     self.root.winfo_y() + self._size()[1] + 12))
        except Exception:
            pass

    def open_prompts(self):
        """The report's list of recent prompts, in a window. Reading the
        transcripts takes a few seconds, so a thread does it and the window
        polls for the text; Tk is only ever touched from here."""
        if self._prompts is not None:
            try:
                if self._prompts.winfo_exists():
                    self._prompts.destroy()
            except Exception:
                pass

        win = tk.Toplevel(self.root)
        self._prompts = win
        win.title("Claude usage - recent prompts")
        win.attributes("-topmost", True)
        win.configure(padx=10, pady=10)
        mono = "Consolas" if sys.platform.startswith("win") else \
               ("Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono")
        text = tk.Text(win, width=118, height=18, wrap="none", font=(mono, 10),
                       bg=DARK_BG, fg=FG_DIM, relief="flat", padx=8, pady=6)
        text.insert("1.0", "Reading transcripts...")
        text.configure(state="disabled")
        text.pack(fill="both", expand=True)
        buttons = tk.Frame(win)
        buttons.pack(fill="x", pady=(8, 0))
        tk.Button(buttons, text="Close", command=win.destroy).pack(side="right")
        tk.Button(buttons, text="Refresh", command=self.open_prompts).pack(side="right", padx=(0, 6))

        result = []

        def read():
            try:
                import usage_learn as learn
                since = time.time() - learn.transcript_days() * learn.DAY
                result.append(learn.prompts_report(learn.scan_prompts(since),
                                                   core.load_model().get("rates")))
            except Exception:
                result.append("Couldn't read the transcripts.")

        def show():
            try:
                if not win.winfo_exists():
                    return
                if not result:
                    win.after(200, show)
                    return
                text.configure(state="normal")
                text.delete("1.0", "end")
                text.insert("1.0", result[0])
                text.configure(state="disabled")
            except Exception:
                pass

        threading.Thread(target=read, daemon=True).start()
        win.after(200, show)

        # Next to the widget, pulled back in where it would run off the screen.
        try:
            win.update_idletasks()
            x = min(self.root.winfo_x() - 60, win.winfo_screenwidth() - win.winfo_reqwidth() - 24)
            y = min(self.root.winfo_y() + self._size()[1] + 12,
                    win.winfo_screenheight() - win.winfo_reqheight() - 80)
            win.geometry("+%d+%d" % (max(0, x), max(0, y)))
        except Exception:
            pass

    def reset_position(self):
        self.cfg.pop("x", None)
        self.cfg.pop("y", None)
        core.save_config(self.cfg)
        self._restore_position()

    def quit(self):
        # Catch any move that never went through a drag-release (a clamp after a
        # resolution change, say) so the next launch lands in the same spot.
        try:
            self._save_position(self.root.winfo_x(), self.root.winfo_y())
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # ---------- drawing ----------

    def _line_width(self):
        return max(2, int(round(3 * self.scale)))

    def _draw_bucket(self, pct, colour, projection=None):
        utk.draw_bucket(self.canvas, self.graphic, pct, colour, self._line_width(),
                        projection=projection)

    def _draw_pie(self, pct, colour, projection=None):
        # Ghost mode drops the track ring so only the used arc floats there.
        utk.draw_pie(self.canvas, self.graphic, pct, colour,
                     hole_bg=self.panel_bg,
                     show_track=not (self.ghost and self._ghost_ok),
                     track=TRACK, line_width=self._line_width(),
                     projection=projection)

    # ---------- refresh ----------

    def refresh(self):
        state = core.read_state()
        pace = None
        colour = core.to_hex(core.pick_color(state.five_pct, state.stale))
        pct_text = "--" if state.five_pct is None else "%d%%" % state.five_pct

        if state.has_limits:
            # Clock time first -- it's what you plan around; the countdown in
            # brackets saves working out how long that actually is.
            if state.five_rolled:
                sub = "5h  new window"
            else:
                sub = "5h  %s  (%s)" % (core.fmt_clock(state.five_reset),
                                        core.fmt_short(state.five_reset))
            if state.seven_rolled:
                sub += "\n7d  0%  new window"
            elif state.seven_pct is not None:
                sub += "\n7d  %d%%  %s" % (state.seven_pct, core.fmt_clock(state.seven_reset))
            pace = core.pace(state)
            if pace and pace["short"]:
                # Only when it runs out before the reset: that's the news.
                # "Lasts to the reset" stays in the hover text.
                sub += "\n" + core.pace_text(pace)
            if state.stale:
                sub += "\nas of %s" % core.fmt_age(state.captured_at)
        else:
            sub = "no data\nClaude Code not running?"

        est = None
        if self.estimate_for != core.ESTIMATE_OFF:
            est = core.estimate_run(state, core.load_model(), self.estimate_for)
        run_text = core.estimate_text(est) if est else ""
        run_colour = core.to_hex(core.verdict_color(est["verdict"])) if est else FG_DIM
        projection = None
        if est and est["five_typical"] is not None and state.five_pct is not None:
            # Rounded so a tiny model update doesn't force a redraw every poll.
            projection = (round(state.five_pct + est["five_typical"], 1),
                          round(state.five_pct + est["five_worst"], 1))
        tip_text = core.build_tooltip(state, est, pace)
        if tip_text != self._tip_text:
            self._tip_text = tip_text
            self._tip_update()

        key = (pct_text, sub, colour, run_text, run_colour, projection,
               self.style, self.ghost, self.scale, self.folded)
        if key == self._last_key:
            return
        self._last_key = key

        ghosting = self.ghost and self._ghost_ok
        figure_projection = None
        if projection:
            # The band is the usage colour faded into the background, so it reads
            # as "not used yet"; the worst-case mark takes the verdict colour.
            figure_projection = projection + (utk.blend(colour, self.panel_bg, 0.55), run_colour)

        if self.style == "badge":
            # Normally the whole tile carries the colour. Ghosting has no tile,
            # so the number itself becomes the coloured element.
            bg = self.panel_bg if ghosting else colour
            for w in (self.frame, self.head, self.body, self.lbl_pct, self.lbl_sub,
                      self.lbl_head, self.lbl_mini, self.lbl_fold, self.lbl_run):
                try:
                    w.configure(bg=bg)
                except Exception:
                    pass
            self.lbl_pct.configure(fg=colour if ghosting else FG_MAIN)
            self.lbl_mini.configure(fg=colour if ghosting else FG_MAIN)
            self.lbl_head.configure(fg=FG_HEAD if ghosting else FG_HEAD_ON_COLOUR)
            self.lbl_fold.configure(fg=FG_HEAD if ghosting else FG_HEAD_ON_COLOUR)
            self.lbl_sub.configure(fg=FG_GHOST_SUB if ghosting else FG_DIM)
            # A coloured verdict on the coloured tile would vanish; there the
            # symbol at the start of the line carries it.
            self.lbl_run.configure(fg=run_colour if ghosting else FG_MAIN)
        else:
            if self.style == "bucket":
                self._draw_bucket(state.five_pct, colour, figure_projection)
            else:
                self._draw_pie(state.five_pct, colour, figure_projection)
            self.lbl_pct.configure(fg=colour)
            self.lbl_mini.configure(fg=colour)
            self.lbl_sub.configure(fg=FG_GHOST_SUB if ghosting else FG_DIM)
            self.lbl_run.configure(fg=run_colour)

        self.lbl_pct.configure(text=pct_text)
        self.lbl_sub.configure(text=sub)
        warn = est is not None and est["verdict"] != core.FITS
        # Folded, the run and pace lines are hidden; keep their warning visible.
        warn_folded = warn or bool(pace and pace["short"])
        self.lbl_mini.configure(text=pct_text + ("  ⚠" if warn_folded else ""))
        self.lbl_run.configure(text=run_text, font=(FONT, self._f(8), "bold" if warn else "normal"))
        if bool(run_text) != self._run_shown:
            if run_text:
                self.lbl_run.pack(anchor="w")
            else:
                self.lbl_run.pack_forget()
            self._run_shown = bool(run_text)
            if self._positioned:
                # One line more or less; keep the widget on screen.
                self.root.after_idle(self._reclamp)

    def _tick(self):
        try:
            # Pick up changes made from the tray without a restart.
            cfg = core.load_config()
            if core.get_style(cfg) != self.style:
                self.set_style(core.get_style(cfg))
            elif core.get_ghost(cfg) != self.ghost:
                self.set_ghost(core.get_ghost(cfg))
            else:
                self.estimate_for = core.get_estimate_for(cfg)
                self._estimate_var.set(self.estimate_for)
                self.refresh()
        except Exception:
            pass  # A bad poll must never kill the overlay.
        self.root.after(POLL_MS, self._tick)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    Overlay().run()
