"""GENIbus Diagnostics window (tkinter)."""
import datetime
import json
import os
import queue
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

from . import detect
from . import protocol as P
from .engine import PROFILE_DIR, Session

C = {  # dark theme
    "bg": "#0f1013", "side": "#15161a", "card": "#1b1c21", "card2": "#202127",
    "line": "#2b2d34", "text": "#e7e8ea", "muted": "#8c909a", "dim": "#5f636c",
    "accent": "#3b82f6", "accent2": "#2563eb", "good": "#22c55e", "bad": "#ef4444",
    "warn": "#f59e0b", "spark": "#60a5fa", "sel": "#262a33",
}
UNIT_SHOW = {"degC": "°C", "degF": "°F", "m3": "m³", "m3/h": "m³/h", "m3/s": "m³/s",
             "ohm": "Ω", "kWh/m3": "kWh/m³", "Wh/m3": "Wh/m³", "m2": "m²"}
INTERVALS = [("every 1 s", 1.0), ("every 2 s", 2.0), ("every 5 s", 5.0),
             ("every 10 s", 10.0), ("every 30 s", 30.0)]


def fmt(v, unit):
    """(value text, unit text) for a reading."""
    if v is None:
        return "—", ""
    if v is P.NA:
        return "n/a", ""
    u = unit or ""
    if u == "ohm" and isinstance(v, float):
        for lim, pre in ((1e6, "MΩ"), (1e3, "kΩ")):
            if abs(v) >= lim:
                return fmt_num(v / lim), pre
    return fmt_num(v), UNIT_SHOW.get(u, u)


def fmt_num(v):
    if isinstance(v, int):
        return f"{v:,}"
    a = abs(v)
    if a >= 1000:
        s = f"{v:,.1f}"
    elif a >= 100:
        s = f"{v:.1f}"
    elif a >= 10:
        s = f"{v:.2f}"
    else:
        s = f"{v:.3f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


class Scrollable(tk.Frame):
    def __init__(self, parent, bg):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                 style="Dark.Vertical.TScrollbar")
        self.inner = tk.Frame(self.canvas, bg=bg)
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            self._win, width=e.width))
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.bar.pack(side="right", fill="y")
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.bind_all(seq, self._wheel, add="+")

    def _wheel(self, e):
        w = self.winfo_containing(e.x_root, e.y_root)
        while w is not None and w is not self:
            w = w.master
        if w is None:
            return
        step = -1 if (getattr(e, "num", 0) == 4 or getattr(e, "delta", 0) > 0) else 1
        self.canvas.yview_scroll(step * 3, "units")


class App(tk.Tk):
    def __init__(self, port=None, demo=False):
        super().__init__()
        self.title("GENIbus Diagnostics")
        self.geometry("1320x840")
        self.minsize(980, 620)
        self.configure(bg=C["bg"])
        self.q = queue.Queue()
        self.session = Session(lambda kind, **d: self.q.put((kind, d)))
        self.sim = None
        self.addr = None
        self.items = []
        self.rows = {}
        self.unit_rows = {}
        self.units = []
        self.profile = None
        self.source = None
        self.unit = None
        self.trace_on = tk.BooleanVar(value=False)
        self.recording = None
        self._fonts()
        self._style()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(50, self._pump)
        if demo:
            self.after(200, self.start_demo)
        else:
            self.after(200, lambda: self.find(port))

    # ----------------------------------------------------------- look
    def _fonts(self):
        fam = tkfont.nametofont("TkDefaultFont").actual("family")
        for pref in ("Inter", "Segoe UI", "SF Pro Text", "Helvetica Neue", "Cantarell",
                     "Ubuntu", "DejaVu Sans"):
            if pref in tkfont.families():
                fam = pref
                break
        mono = "Consolas" if "Consolas" in tkfont.families() else "DejaVu Sans Mono"
        self.f = {
            "h1": (fam, 15, "bold"), "h2": (fam, 11, "bold"), "b": (fam, 10),
            "bb": (fam, 10, "bold"), "s": (fam, 9), "val": (fam, 12, "bold"),
            "mono": (mono, 9), "big": (fam, 13),
        }

    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        for name in ("Vertical.TScrollbar", "Dark.Vertical.TScrollbar"):
            s.configure(name, background=C["card2"], troughcolor=C["bg"], gripcount=0,
                        bordercolor=C["bg"], arrowcolor=C["muted"], lightcolor=C["card2"],
                        darkcolor=C["card2"], relief="flat")
            s.map(name, background=[("active", C["line"]), ("disabled", C["bg"])])
        s.configure("Dark.TCombobox", fieldbackground=C["card2"], background=C["card2"],
                    foreground=C["text"], arrowcolor=C["muted"], bordercolor=C["line"],
                    lightcolor=C["card2"], darkcolor=C["card2"])
        s.map("Dark.TCombobox", fieldbackground=[("readonly", C["card2"])],
              foreground=[("readonly", C["text"])],
              selectbackground=[("readonly", C["card2"])],
              selectforeground=[("readonly", C["text"])])
        self.option_add("*TCombobox*Listbox.background", C["card2"])
        self.option_add("*TCombobox*Listbox.foreground", C["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", C["accent2"])
        s.configure("Dark.Treeview", background=C["card"], fieldbackground=C["card"],
                    foreground=C["text"], bordercolor=C["line"], lightcolor=C["line"],
                    darkcolor=C["line"], rowheight=24, font=self.f["b"])
        s.configure("Dark.Treeview.Heading", background=C["card2"], foreground=C["muted"],
                    bordercolor=C["line"], relief="flat", font=self.f["s"])
        s.map("Dark.Treeview", background=[("selected", C["sel"])])
        s.map("Dark.Treeview.Heading", background=[("active", C["card2"])])
        s.configure("Dark.Horizontal.TProgressbar", background=C["accent"],
                    troughcolor=C["card2"], bordercolor=C["side"], lightcolor=C["accent"],
                    darkcolor=C["accent"])

    def button(self, parent, text, cmd, kind="ghost", **kw):
        bg = {"primary": C["accent"], "ghost": C["card2"], "danger": "#3a1d1f"}[kind]
        hover = {"primary": C["accent2"], "ghost": C["line"], "danger": "#4a2224"}[kind]
        b = tk.Label(parent, text=text, bg=bg, fg=C["text"], font=self.f["b"],
                     padx=12, pady=5, cursor="hand2", **kw)
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.configure(bg=hover))
        b.bind("<Leave>", lambda e: b.configure(bg=bg))
        return b

    def label(self, parent, text="", font="b", fg="text", bg="bg", **kw):
        return tk.Label(parent, text=text, font=self.f[font], fg=C[fg], bg=C.get(bg, bg),
                        **kw)

    # ----------------------------------------------------------- layout
    def _build(self):
        side = tk.Frame(self, bg=C["side"], width=250)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        brand = tk.Frame(side, bg=C["side"])
        brand.pack(fill="x", padx=16, pady=(16, 18))
        logo = tk.Canvas(brand, width=18, height=18, bg=C["side"], highlightthickness=0)
        logo.create_oval(2, 2, 16, 16, outline=C["accent"], width=2)
        logo.create_oval(7, 7, 11, 11, fill=C["accent"], outline="")
        logo.pack(side="left")
        self.label(brand, " GENIbus Diagnostics", "bb", bg="side").pack(side="left")

        self.dev_box = tk.Frame(side, bg=C["side"])
        self.dev_box.pack(fill="x")
        self.find_btn = self.button(side, "+  Find devices", self.find, "ghost")
        self.find_btn.configure(bg=C["side"], fg=C["muted"], anchor="w")
        self.find_btn.bind("<Leave>", lambda e: self.find_btn.configure(bg=C["side"]))
        self.find_btn.pack(fill="x", padx=8, pady=(6, 0))
        self.deep_btn = self.button(side, "⌕  Deep scan (all addresses)",
                                    lambda: self.session.scan(deep=True), "ghost")
        self.deep_btn.configure(bg=C["side"], fg=C["muted"], anchor="w")
        self.deep_btn.bind("<Leave>", lambda e: self.deep_btn.configure(bg=C["side"]))
        self.deep_btn.pack(fill="x", padx=8)

        bottom = tk.Frame(side, bg=C["side"])
        bottom.pack(side="bottom", fill="x", padx=12, pady=12)
        self.conn_lbl = self.label(bottom, "Not connected", "s", "muted", "side",
                                   justify="left", wraplength=220, anchor="w")
        self.conn_lbl.pack(fill="x")
        row = tk.Frame(bottom, bg=C["side"])
        row.pack(fill="x", pady=(8, 0))
        self.button(row, "Port…", self.choose_port).pack(side="left")
        self.demo_btn = self.button(row, "Simulator", self.start_demo)
        self.demo_btn.pack(side="left", padx=6)

        main = tk.Frame(self, bg=C["bg"])
        main.pack(side="left", fill="both", expand=True)
        head = tk.Frame(main, bg=C["bg"])
        head.pack(fill="x", padx=22, pady=(16, 6))
        self.title_lbl = self.label(head, "Looking for devices…", "h1")
        self.title_lbl.pack(side="left")
        self.badge = self.label(head, "", "s", "good")
        self.badge.pack(side="left", padx=12)
        self.disc_btn = self.button(head, "Disconnect", self.disconnect)
        self.disc_btn.pack(side="right")

        tabs = tk.Frame(main, bg=C["bg"])
        tabs.pack(fill="x", padx=22)
        self.tab_btns = {}
        self.pages = {}
        body = tk.Frame(main, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=22, pady=(8, 0))
        for name in ("Live", "Registers", "Log", "Diagnostics"):
            b = tk.Label(tabs, text=name, font=self.f["b"], bg=C["bg"], fg=C["muted"],
                         padx=10, pady=6, cursor="hand2")
            b.pack(side="left")
            b.bind("<Button-1>", lambda e, n=name: self.show_tab(n))
            self.tab_btns[name] = b
            self.pages[name] = tk.Frame(body, bg=C["bg"])
        tk.Frame(main, bg=C["line"], height=1).place(in_=tabs, relx=0, rely=1, relwidth=1)

        status = tk.Frame(main, bg=C["side"], height=26)
        status.pack(side="bottom", fill="x")
        self.status_lbl = self.label(status, "", "s", "muted", "side", anchor="w")
        self.status_lbl.pack(side="left", padx=12, pady=3)
        self.progress = ttk.Progressbar(status, style="Dark.Horizontal.TProgressbar",
                                        length=160, mode="indeterminate")
        self.stat_right = self.label(status, "", "s", "dim", "side")
        self.stat_right.pack(side="right", padx=12)

        self._build_live()
        self._build_registers()
        self._build_log()
        self._build_diag()
        self.show_tab("Live")

    def show_tab(self, name):
        for n, b in self.tab_btns.items():
            on = n == name
            b.configure(fg=C["text"] if on else C["muted"],
                        font=self.f["bb"] if on else self.f["b"])
            self.pages[n].pack_forget()
        self.pages[name].pack(fill="both", expand=True)

    # ------------------------------------------------------------- Live
    def _build_live(self):
        p = self.pages["Live"]
        bar = tk.Frame(p, bg=C["bg"])
        bar.pack(fill="x", pady=(4, 8))
        self.rec_btn = self.button(bar, "● Record CSV", self.toggle_record)
        self.rec_btn.pack(side="right")
        self.pause_btn = self.button(bar, "Pause", self.toggle_pause)
        self.pause_btn.pack(side="right", padx=6)
        self.interval = ttk.Combobox(bar, values=[n for n, _ in INTERVALS], width=11,
                                     state="readonly", style="Dark.TCombobox")
        self.interval.set("every 2 s")
        self.interval.bind("<<ComboboxSelected>>", self._interval)
        self.interval.pack(side="right")
        self.label(bar, "Device type", "s", "muted").pack(side="left")
        self.type_box = ttk.Combobox(bar, width=38, state="readonly", style="Dark.TCombobox")
        self.type_box.bind("<<ComboboxSelected>>", self._type_chosen)
        self.type_box.pack(side="left", padx=8)

        self.banner = tk.Frame(p, bg=C["card"], highlightbackground=C["line"],
                               highlightthickness=1)
        self.banner_lbl = self.label(self.banner, "", "b", "text", "card", anchor="w",
                                     justify="left", wraplength=820)
        self.banner_lbl.pack(side="left", padx=12, pady=9, fill="x", expand=True)
        self.save_btn = self.button(self.banner, "Save as draft profile", self.save_draft)

        self.alert = tk.Frame(p, bg="#2a1416", highlightbackground="#5b2326",
                              highlightthickness=1)
        self.alert_lbl = self.label(self.alert, "", "bb", "bad", "#2a1416", anchor="w")
        self.alert_lbl.pack(fill="x", padx=12, pady=8)

        self.cards = Scrollable(p, C["bg"])
        self.cards.pack(fill="both", expand=True)
        self.empty = tk.Frame(self.cards.inner, bg=C["bg"])
        self.empty_lbl = self.label(self.empty, "", "big", "muted", justify="left",
                                    wraplength=760)
        self.empty_lbl.pack(anchor="w", pady=(30, 12))
        self.empty_btns = tk.Frame(self.empty, bg=C["bg"])
        self.empty_btns.pack(anchor="w")
        self.button(self.empty_btns, "Try again", self.find, "primary").pack(side="left")
        self.button(self.empty_btns, "Open the simulator", self.start_demo).pack(
            side="left", padx=8)
        self.show_empty("Plug in a USB-RS485 cable (or the FlowHub board) wired to "
                        "the unit's A, B and Y.\nThe app finds the port, the units and "
                        "their addresses by itself.")

    def show_empty(self, text):
        for w in self.cards.inner.winfo_children():
            if w is not self.empty:
                w.destroy()
        self.rows.clear()
        self.type_box.set("")
        self.banner.pack_forget()
        self.alert.pack_forget()
        self.empty_lbl.configure(text=text)
        self.empty.pack(fill="x")

    def build_cards(self, items):
        for w in self.cards.inner.winfo_children():
            if w is not self.empty:
                w.destroy()
        self.empty.pack_forget()
        self.rows.clear()
        groups = {}
        for it in items:
            groups.setdefault(it["group"], []).append(it)
        order = ["Status", "Voltage", "Current", "Power", "Frequency & speed", "Hydraulics",
                 "Temperature", "Energy", "Percent", "Time & counters", "Insulation", "Other"]
        names = sorted(groups, key=lambda g: order.index(g) if g in order else 99)
        grid = tk.Frame(self.cards.inner, bg=C["bg"])
        grid.pack(fill="both", expand=True)
        grid.columnconfigure(0, weight=1, uniform="c")
        grid.columnconfigure(1, weight=1, uniform="c")
        cols = [tk.Frame(grid, bg=C["bg"]) for _ in range(2)]
        cols[0].grid(row=0, column=0, sticky="new", padx=(0, 8))
        cols[1].grid(row=0, column=1, sticky="new", padx=(8, 0))
        heights = [0, 0]
        for g in names:
            col = 0 if heights[0] <= heights[1] else 1
            heights[col] += sum(max(1, len(i["fieldnames"])) for i in groups[g]) + 2
            card = tk.Frame(cols[col], bg=C["card"], highlightbackground=C["line"],
                            highlightthickness=1)
            card.pack(fill="x", pady=(0, 14))
            self.label(card, g, "s", "muted", "card", anchor="w").pack(
                fill="x", padx=14, pady=(10, 4))
            for it in groups[g]:
                if it["fieldnames"]:
                    for fname in it["fieldnames"]:
                        self._row(card, it, fname)
                else:
                    self._row(card, it)

    def _row(self, card, it, field=None):
        r = tk.Frame(card, bg=C["card"])
        r.pack(fill="x", padx=14, pady=1)
        text = field[:1].upper() + field[1:] if field else it["label"]
        name = self.label(r, text, "b", "text", "card", anchor="w")
        name.pack(side="left")
        unit = self.label(r, "", "s", "muted", "card", width=5, anchor="w")
        unit.pack(side="right")
        val = self.label(r, "—", "val", "text", "card", anchor="e")
        val.pack(side="right", padx=(6, 4))
        spark = None
        if not it["decoded"] and it["unit"]:
            spark = tk.Canvas(r, width=96, height=22, bg=C["card"], highlightthickness=0)
            spark.pack(side="right", padx=8)
        elif it["decoded"]:
            val.configure(font=self.f["bb"])
        tip = f"class {it['cls']} / ID {it['id']}" + \
              (f" ({it['size'] * 8}-bit)" if it["size"] > 1 else "")
        name.bind("<Enter>", lambda e: self.status(tip))
        self.rows[(it["name"], field)] = (val, unit, spark)
        if field is None or field == it["fieldnames"][-1]:
            tk.Frame(card, bg=C["card"], height=4).pack()

    BAD = ("TRIPPED", "OPEN", "DISABLED", "FAULT", "OVERLOAD", "UNDERLOAD", "ASYMMETRY")

    def update_cards(self, items):
        for it in items:
            for fname in it["fieldnames"]:
                w = self.rows.get((it["name"], fname))
                if not w:
                    continue
                v = (it["fields"] or {}).get(fname, "—") if not it["unknown"] else "not on this unit"
                w[0].configure(text=v, fg=C["bad"] if any(k in v for k in self.BAD) else C["text"])
            if it["fieldnames"]:
                continue
            w = self.rows.get((it["name"], None))
            if not w:
                continue
            val, unit, spark = w
            if it["unknown"]:
                val.configure(text="not on this unit", fg=C["dim"], font=self.f["s"])
                unit.configure(text="")
                continue
            if it["decoded"]:
                text = it["text"] or "—"
                bad = any(k in text for k in self.BAD)
                val.configure(text=text, fg=C["bad"] if bad else C["text"])
                unit.configure(text="")
                continue
            vt, ut = fmt(it["value"], it["unit"])
            val.configure(text=vt, fg=C["dim"] if it["value"] is None or it["value"] is P.NA
                          else C["text"])
            unit.configure(text=ut)
            if spark is not None:
                self._spark(spark, [v for _, v in it["history"]])

    def _spark(self, c, ys):
        c.delete("all")
        if len(ys) < 2:
            return
        w, h = int(c["width"]), int(c["height"])
        lo, hi = min(ys), max(ys)
        span = (hi - lo) or (abs(hi) or 1.0)
        pts = []
        for i, y in enumerate(ys):
            pts += [2 + i * (w - 4) / (len(ys) - 1),
                    h - 3 - (y - lo) / span * (h - 6) if hi != lo else h / 2]
        c.create_line(*pts, fill=C["spark"], width=1.5, smooth=True)

    def show_banner(self, title, source, unit, n):
        fam = f"family {unit.family}, type {unit.type}" if unit.family is not None \
            else "family/type not reported"
        if source == "library":
            text = (f"Recognised automatically as {title} — address {unit.addr}, {fam} · "
                    f"{n} readings")
            col = C["text"]
        elif source == "chosen":
            text = (f"Profile chosen by hand: {title}. This unit reports {fam}, which does "
                    "not match: values may mean something else.")
            col = C["warn"]
        else:
            text = (f"Read from the unit itself: address {unit.addr}, {fam}. These are the "
                    f"{n} values it reports with a physical unit (from its own INFO scaling). "
                    "Their names are unknown: take them from the product's GENIbus "
                    "functional profile, or save a draft and rename them.")
            col = C["warn"]
        self.banner_lbl.configure(text=text, fg=col)
        if source == "explored":
            self.save_btn.pack(side="right", padx=10, before=self.banner_lbl)
        else:
            self.save_btn.pack_forget()
        opts = [p.get("name", p["_file"]) for p in self.session.profiles
                if p.get("family") is not None] + ["Read from the unit (explore)"]
        self.type_box.configure(values=opts)
        self.type_box.set(title if source != "explored" else opts[-1])
        self.banner.pack(fill="x", pady=(0, 10), before=self.cards)

    def _type_chosen(self, _e):
        if self.addr is None:
            return
        name = self.type_box.get()
        file = next((p["_file"] for p in self.session.profiles
                     if p.get("name", p["_file"]) == name), None)
        self.session.use_profile(self.addr, file)

    def check_alert(self, items):
        p = self.profile or {}
        a = p.get("alert")
        if not a:
            self.alert.pack_forget()
            return
        by = {i["name"]: i for i in items}
        it = by.get(a["item"])
        fields = (it or {}).get("fields") or {}
        now = fields.get(a["field"])
        if now and now != a["normal"]:
            cause = by.get(a.get("cause_item"), {}).get("text")
            self.alert_lbl.configure(text=f"⚠  {now}" + (f"   ·   alarm: {cause}" if cause else ""))
            self.alert.pack(fill="x", pady=(0, 10), before=self.cards)
        else:
            self.alert.pack_forget()

    def _interval(self, _e):
        self.session.interval = dict(INTERVALS)[self.interval.get()]

    def toggle_pause(self):
        self.session.paused = not self.session.paused
        self.pause_btn.configure(text="Resume" if self.session.paused else "Pause")

    def toggle_record(self):
        self.session.set_record(self.recording is None)

    def save_draft(self):
        if self.addr is None:
            return
        d = self.session.draft_profile(self.addr)
        f = filedialog.asksaveasfilename(
            initialdir=os.path.abspath(PROFILE_DIR), defaultextension=".json",
            initialfile=f"family{d['family']}_type{d['type']}_draft.json",
            filetypes=[("Profile", "*.json")])
        if not f:
            return
        with open(f, "w") as fh:
            json.dump(d, fh, indent=1)
        self.log_line(f"draft profile saved: {f}", "good")
        self.session.reload_profiles()

    # -------------------------------------------------------- Registers
    def _build_registers(self):
        p = self.pages["Registers"]
        top = tk.Frame(p, bg=C["bg"])
        top.pack(fill="x", pady=(4, 8))
        self.label(top, "Read any item (read-only):  class", "b", "muted").pack(side="left")
        self.r_cls = ttk.Combobox(top, values=["0", "2", "4", "5", "7"], width=3,
                                  state="readonly", style="Dark.TCombobox")
        self.r_cls.set("2")
        self.r_cls.pack(side="left", padx=4)
        self.label(top, "ID", "b", "muted").pack(side="left", padx=(8, 0))
        self.r_id = tk.Entry(top, width=5, bg=C["card2"], fg=C["text"],
                             insertbackground=C["text"], relief="flat", font=self.f["b"])
        self.r_id.insert(0, "148")
        self.r_id.pack(side="left", padx=4, ipady=3)
        self.label(top, "bytes", "b", "muted").pack(side="left", padx=(8, 0))
        self.r_n = ttk.Combobox(top, values=["1", "2", "3", "4"], width=2, state="readonly",
                                style="Dark.TCombobox")
        self.r_n.set("1")
        self.r_n.pack(side="left", padx=4)
        self.button(top, "Read", self.read_one, "primary").pack(side="left", padx=8)
        self.r_out = self.label(top, "", "mono", "text")
        self.r_out.pack(side="left", padx=8)

        cols = ("item", "where", "raw", "scaling", "value")
        self.tree = ttk.Treeview(p, columns=cols, show="headings", style="Dark.Treeview")
        for c, t, w in (("item", "Item", 260), ("where", "Class / ID", 110),
                        ("raw", "Raw bytes", 140), ("scaling", "INFO scaling", 300),
                        ("value", "Value", 160)):
            self.tree.heading(c, text=t, anchor="w")
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True)

    def update_tree(self, items, rebuild=False):
        if rebuild:
            self.tree.delete(*self.tree.get_children())
        for it in items:
            inf = it["info"]
            if inf is None:
                sc = "rejected by unit" if it["unknown"] else "none"
            elif inf.sif >= P.SIF_STANDARD:
                kind = "standard" if inf.sif == P.SIF_STANDARD else "extended"
                z = inf.zero if inf.sif == P.SIF_STANDARD else inf.zero * 256 + inf.range
                sc = (f"{kind}, unit #{inf.unit_index} ({inf.unit_name or '?'}), "
                      f"zero {'-' if inf.unit & 0x80 else ''}{z}" +
                      (f", range {inf.range}" if inf.sif == P.SIF_STANDARD else ""))
            else:
                sc = "bits" if inf.sif == P.SIF_BITWISE else "no scaling"
            if it["decoded"]:
                v = it["text"] or "—"
            else:
                v = " ".join(fmt(it["value"], it["unit"])).strip()
            raw = it["raw"].hex(" ").upper() if it["raw"] else "—"
            vals = (it["label"], f"{it['cls']} / {it['id']}"
                    + (f"+{it['size'] - 1}" if it["size"] > 1 else ""), raw, sc, v)
            iid = f"{it['cls']}/{it['id']}/{it['name']}"
            if self.tree.exists(iid):
                self.tree.item(iid, values=vals)
            else:
                self.tree.insert("", "end", iid=iid, values=vals)

    def read_one(self):
        if self.addr is None:
            return
        try:
            i = int(self.r_id.get())
            n = int(self.r_n.get())
            if not 0 <= i <= 255 or i + n > 256:
                raise ValueError
        except ValueError:
            self.r_out.configure(text="ID must be 0..255", fg=C["bad"])
            return
        self.r_out.configure(text="reading…", fg=C["muted"])
        self.session.read_item(self.addr, int(self.r_cls.get()), i, n)

    # -------------------------------------------------------------- Log
    def _build_log(self):
        p = self.pages["Log"]
        bar = tk.Frame(p, bg=C["bg"])
        bar.pack(fill="x", pady=(4, 8))
        self.button(bar, "Save…", self.save_log).pack(side="right")
        self.button(bar, "Clear", lambda: self.log.delete("1.0", "end")).pack(
            side="right", padx=6)
        self.label(bar, "Events, power failures and scans. Saved CSVs go to logs/.",
                   "s", "muted").pack(side="left")
        self.log = tk.Text(p, bg=C["card"], fg=C["text"], relief="flat", font=self.f["mono"],
                           insertbackground=C["text"], wrap="word", padx=10, pady=8,
                           highlightthickness=1, highlightbackground=C["line"])
        self.log.pack(fill="both", expand=True)
        for tag, col in (("good", C["good"]), ("bad", C["bad"]), ("warn", C["warn"]),
                         ("event", C["warn"]), ("error", C["bad"]), ("time", C["dim"])):
            self.log.tag_configure(tag, foreground=col)

    def log_line(self, text, level="info"):
        t = datetime.datetime.now().strftime("%H:%M:%S")
        self.log.insert("end", t + "  ", "time")
        self.log.insert("end", text + "\n", level)
        self.log.see("end")

    def save_log(self):
        f = filedialog.asksaveasfilename(defaultextension=".txt",
                                         initialfile="genibus_log.txt")
        if f:
            with open(f, "w") as fh:
                fh.write(self.log.get("1.0", "end"))

    # ------------------------------------------------------ Diagnostics
    def _build_diag(self):
        p = self.pages["Diagnostics"]
        self.diag_link = self.label(p, "Not connected", "b", "text", anchor="w",
                                    justify="left", wraplength=900)
        self.diag_link.pack(fill="x", pady=(6, 10))
        grid = tk.Frame(p, bg=C["bg"])
        grid.pack(fill="x")
        self.diag_vals = {}
        for k, (key, title) in enumerate((
                ("requests", "Requests"), ("ok", "Good replies"), ("nack", "Rejected IDs"),
                ("timeout", "No reply"), ("crc", "CRC errors"), ("truncated", "Truncated"),
                ("other", "Other errors"), ("rate", "Success"), ("cycle", "Poll cycle"))):
            card = tk.Frame(grid, bg=C["card"], highlightbackground=C["line"],
                            highlightthickness=1)
            card.grid(row=k // 5, column=k % 5, sticky="ew", padx=(0, 10), pady=(0, 10))
            grid.columnconfigure(k % 5, weight=1, uniform="d")
            self.label(card, title, "s", "muted", "card", anchor="w").pack(
                fill="x", padx=12, pady=(8, 0))
            v = self.label(card, "—", "h1", "text", "card", anchor="w")
            v.pack(fill="x", padx=12, pady=(0, 8))
            self.diag_vals[key] = v
        self.diag_hint = self.label(p, "", "b", "warn", anchor="w", justify="left",
                                    wraplength=900)
        self.diag_hint.pack(fill="x", pady=(4, 8))
        bar = tk.Frame(p, bg=C["bg"])
        bar.pack(fill="x")
        tk.Checkbutton(bar, text="Show raw telegrams", variable=self.trace_on,
                       bg=C["bg"], fg=C["text"], selectcolor=C["card2"],
                       activebackground=C["bg"], activeforeground=C["text"],
                       font=self.f["b"], highlightthickness=0).pack(side="left")
        self.trace = tk.Text(p, bg=C["card"], fg=C["muted"], relief="flat",
                             font=self.f["mono"], height=12, padx=10, pady=8,
                             highlightthickness=1, highlightbackground=C["line"])
        self.trace.pack(fill="both", expand=True, pady=(6, 10))
        self.trace.tag_configure("tx", foreground=C["spark"])
        self.trace.tag_configure("rx", foreground=C["good"])

    def update_diag(self, stats, cycle_ms):
        req = stats["requests"]
        for k in ("requests", "ok", "nack", "timeout", "crc", "truncated", "other"):
            self.diag_vals[k].configure(text=f"{stats[k]:,}")
        good = stats["ok"] + stats["nack"]
        rate = good / req * 100 if req else None
        self.diag_vals["rate"].configure(
            text="—" if rate is None else f"{rate:.1f} %",
            fg=C["good"] if rate and rate > 99 else C["warn"] if rate and rate > 90 else C["text"])
        self.diag_vals["cycle"].configure(text=f"{cycle_ms:.0f} ms" if cycle_ms else "—")
        hints = []
        if stats["crc"] + stats["truncated"]:
            hints.append("Damaged replies: check the Y (GND reference) wire, A/B polarity, "
                         "cable length/termination, and that no two units share an address.")
        if stats["timeout"] and req and stats["timeout"] / req > 0.05:
            hints.append("Units not answering: check power to the unit and the A/B wiring.")
        if stats.get("last_error"):
            t, kind, detail = stats["last_error"]
            hints.append(f"Last error {datetime.datetime.fromtimestamp(t):%H:%M:%S}: {kind}"
                         + (f" ({detail})" if detail and detail != kind else ""))
        self.diag_hint.configure(text="\n".join(hints))
        self.stat_right.configure(text=f"{req:,} requests · "
                                  + ("—" if rate is None else f"{rate:.1f} % good"))

    # ------------------------------------------------------- sidebar
    def update_units(self, units):
        if units == self.units:
            return
        self.units = units
        for w in self.dev_box.winfo_children():
            w.destroy()
        self.unit_rows = {}
        for addr, title, online, source in units:
            row = tk.Frame(self.dev_box, bg=C["side"], cursor="hand2")
            row.pack(fill="x", padx=8, pady=1)
            dot = tk.Canvas(row, width=10, height=10, bg=C["side"], highlightthickness=0)
            col = C["good"] if online else C["bad"] if online is False else C["dim"]
            dot.create_oval(2, 2, 8, 8, fill=col, outline="")
            dot.pack(side="left", padx=(8, 6), pady=8)
            txt = tk.Frame(row, bg=C["side"])
            txt.pack(side="left", fill="x", expand=True)
            short = title if len(title) <= 27 else title[:26].rstrip() + "…"
            t1 = self.label(txt, short, "b", "text", "side", anchor="w")
            t1.pack(fill="x")
            t2 = self.label(txt, f"address {addr}" + (" · not in library"
                                                       if source in ("none", "explored") else ""),
                            "s", "muted", "side", anchor="w")
            t2.pack(fill="x")
            for w in (row, dot, txt, t1, t2):
                w.bind("<Button-1>", lambda e, a=addr: self.pick(a))
            self.unit_rows[addr] = [row, dot, txt, t1, t2]
        self._mark_selected()

    def _mark_selected(self):
        for a, ws in self.unit_rows.items():
            bg = C["sel"] if a == self.addr else C["side"]
            for w in ws:
                w.configure(bg=bg)

    def pick(self, addr):
        if addr == self.addr:
            return
        self.addr = addr
        self._mark_selected()
        self.title_lbl.configure(text="Loading…")
        self.session.select(addr)

    # ------------------------------------------------------- actions
    def status(self, text, busy=None, progress=None):
        self.status_lbl.configure(text=text)
        if busy:
            if not self.progress.winfo_ismapped():
                self.progress.pack(side="left", padx=8)
                self.progress.start(12)
        elif busy is False:
            self.progress.stop()
            self.progress.pack_forget()

    def find(self, port=None):
        self._stop_demo()
        self.addr = None
        self.units = []
        self.update_units([])
        self.title_lbl.configure(text="Looking for devices…")
        self.badge.configure(text="")
        self.show_empty("Looking for the adapter and the units on it…")
        self.session.connect(port)

    def choose_port(self):
        ports = detect.candidate_ports()
        win = tk.Toplevel(self, bg=C["side"])
        win.title("Choose port")
        win.transient(self)
        self.label(win, "Port (leave on Automatic to let the app find it)", "b", "text",
                   "side").pack(padx=16, pady=(14, 6), anchor="w")
        opts = ["Automatic"] + [f"{d} — {lab}" for d, lab in ports]
        box = ttk.Combobox(win, values=opts, width=48, state="readonly", style="Dark.TCombobox")
        box.set(opts[0])
        box.pack(padx=16)
        self.label(win, "Adapter", "b", "text", "side").pack(padx=16, pady=(10, 4), anchor="w")
        kind = ttk.Combobox(win, values=["Detect", "USB-RS485 cable", "FlowHub board"],
                            width=48, state="readonly", style="Dark.TCombobox")
        kind.set("Detect")
        kind.pack(padx=16)

        def go():
            sel = box.get()
            port = None if sel == "Automatic" else sel.split(" — ")[0]
            k = {"Detect": None, "USB-RS485 cable": "rs485", "FlowHub board": "flowhub"}[kind.get()]
            win.destroy()
            self._stop_demo()
            self.show_empty(f"Connecting to {port or 'the first adapter found'}…")
            self.session.connect(port, k if port else None)
        self.button(win, "Connect", go, "primary").pack(padx=16, pady=14, anchor="e")

    def start_demo(self):
        if os.name == "nt":
            messagebox.showinfo("Simulator", "The simulator needs Linux or macOS.")
            return
        from . import sim
        self._stop_demo()
        self.sim = sim.RS485Bus([sim.make_mp204(), sim.make_cue()])
        self.log_line(f"simulator: MP 204 at 231 and CUE at 32 on {self.sim.port} "
                      "(made-up values)", "warn")
        self.show_empty("Starting the simulator…")
        self.session.connect(self.sim.port, "rs485")

    def _stop_demo(self):
        if self.sim:
            self.session.disconnect()
            s = self.sim
            self.sim = None
            self.after(500, s.close)

    def disconnect(self):
        self._stop_demo()
        self.session.disconnect()

    def close(self):
        try:
            self.session.shutdown()
        finally:
            if self.sim:
                self.sim.close()
            self.destroy()

    # --------------------------------------------------- event pump
    def _pump(self):
        n = 0
        try:
            while n < 300:
                kind, d = self.q.get_nowait()
                n += 1
                getattr(self, "on_" + kind, lambda **_: None)(**d)
        except queue.Empty:
            pass
        self.after(50, self._pump)

    def on_status(self, text, busy=None, progress=None):
        self.status(text, busy, progress)

    def on_log(self, text, level="info"):
        self.log_line(text, level)

    def on_trace(self, direction, data):
        if not self.trace_on.get():
            return
        t = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.trace.insert("end", f"{t} {'→' if direction == 'tx' else '←'} {data}\n", direction)
        if int(self.trace.index("end-1c").split(".")[0]) > 400:
            self.trace.delete("1.0", "100.0")
        self.trace.see("end")

    def on_connected(self, link, port, description, firmware=None):
        sim = " (simulator)" if self.sim and port == self.sim.port else ""
        self.conn_lbl.configure(text=f"{'FlowHub board' if link == 'flowhub' else 'USB-RS485 cable'}"
                                     f"{sim}\n{port}\n" + ("GENIbus 9600 8N1" if link == "rs485"
                                                          else f"firmware {firmware or '?'}"),
                                fg=C["text"])
        self.diag_link.configure(text=description + (f" · firmware {firmware}" if firmware else ""))

    def on_detect_failed(self, found):
        self.title_lbl.configure(text="No GENIbus unit found")
        self.badge.configure(text="")
        if not found:
            msg = ("No USB serial port found.\n\nPlug in the USB-RS485 cable or the FlowHub "
                   "board. On Linux, your user must be in the 'dialout' group.")
        else:
            lines = []
            for f in found:
                what = {"busy": "busy / no permission", "silent": "no answer"}.get(f.kind, f.kind)
                lines.append(f"•  {f.port} {('(' + f.label + ')') if f.label else ''}: {what}"
                             f"\n    {f.note}")
            msg = "Checked every port:\n\n" + "\n".join(lines)
        self.show_empty(msg)

    def on_units(self, units):
        self.update_units(units)
        if self.addr is not None:
            u = next((u for u in units if u[0] == self.addr), None)
            if u and u[2] is not None:
                self.badge.configure(text="●  Connected" if u[2] else "●  Not answering",
                                     fg=C["good"] if u[2] else C["bad"])

    def on_selected(self, addr, title, source, unit, profile, items):
        self.addr, self.profile, self.source, self.unit = addr, profile, source, unit
        self.items = items
        self._mark_selected()
        self.title_lbl.configure(text=title)
        self.badge.configure(text="")
        if not items:
            self.show_empty(f"Address {addr} answers, but reports no values with a unit.")
        else:
            self.build_cards(items)
            self.show_banner(title, source, unit, len(items))
        self.update_tree(items, rebuild=True)
        self.alert.pack_forget()

    def on_values(self, addr, items, t, online, cycle_ms, stats):
        self.update_diag(stats, cycle_ms)
        if addr != self.addr:
            return
        self.items = items
        self.update_cards(items)
        if self.tab_btns and self.pages["Registers"].winfo_ismapped():
            self.update_tree(items)
        self.check_alert(items)
        self.badge.configure(text="●  Connected" if online else "●  Not answering",
                             fg=C["good"] if online else C["bad"])

    def on_event(self, addr, text, level="info"):
        self.status(f"address {addr}: {text}")

    def on_read_result(self, addr, cls, id, n, raw=None, error=None, info=None, value=None):
        if error:
            self.r_out.configure(text=f"{cls}/{id}: {error}", fg=C["bad"])
            return
        s = f"{cls}/{id}: {raw.hex(' ').upper()}  = {int.from_bytes(raw, 'big')}"
        if value:
            vt, ut = fmt(*value)
            s += f"  →  {vt} {ut}"
        self.r_out.configure(text=s, fg=C["text"])

    def on_recording(self, path):
        self.recording = path
        self.rec_btn.configure(text="■ Stop recording" if path else "● Record CSV",
                               fg=C["bad"] if path else C["text"])
        if path:
            self.status(f"recording to {path}")

    def on_disconnected(self):
        self.addr = None
        self.update_units([])
        self.title_lbl.configure(text="Disconnected")
        self.badge.configure(text="")
        self.conn_lbl.configure(text="Not connected", fg=C["muted"])
        self.show_empty("Disconnected. Find devices again, or pick a port.")
