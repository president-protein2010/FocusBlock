#!/usr/bin/env python3
"""
FocusBlock - pick the apps and websites that distract you, choose how long,
and they stay blocked until the time you chose.

  * Apps are closed the moment they try to run.
  * Websites are blocked system-wide through /etc/hosts (asks for your
    password when a session starts, and again only if you stop it by hand).
  * Modes (e.g. Study, Work) each keep their own apps, websites and timer.
  * A timed session is locked: the switch can't be turned off early, closing
    the window doesn't stop it, and it resumes after a log out / reboot.

Requires: Python 3, GTK 4, PyGObject, and polkit (for website blocking)
  Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 policykit-1
  Fedora:        sudo dnf install python3-gobject gtk4 polkit
  Arch:          sudo pacman -S python-gobject gtk4 polkit

Run:  python3 focusblock.py
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

APP_ID = "io.github.focusblock"
CONFIG_DIR = Path(GLib.get_user_config_dir()) / "focusblock"
CONFIG_FILE = CONFIG_DIR / "config.json"
SESSION_FILE = CONFIG_DIR / "session.json"
AUTOSTART_FILE = Path(GLib.get_user_config_dir()) / "autostart" / f"{APP_ID}.desktop"

# Never treat these as "the app" when reading a launcher's Exec line,
# otherwise blocking one app could kill every script/shell you own.
GENERIC_NAMES = {
    "env", "sh", "bash", "dash", "zsh", "fish", "python", "python3", "perl",
    "ruby", "node", "java", "flatpak", "snap", "xdg-open", "gtk-launch",
    "systemd-run", "sudo", "pkexec", "gio",
}
INTERPRETER_RE = re.compile(r"^(python[\d.]*|sh|bash|dash|zsh|node|perl|ruby)$")

DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)

# hosts files can't do wildcards, so list the common subdomains explicitly.
PRESETS = {
    "YouTube": ["youtube.com", "m.youtube.com", "youtu.be"],
    "Reddit": ["reddit.com", "old.reddit.com"],
    "X / Twitter": ["x.com", "twitter.com"],
    "Facebook": ["facebook.com", "m.facebook.com"],
    "Instagram": ["instagram.com"],
    "TikTok": ["tiktok.com"],
    "Netflix": ["netflix.com"],
    "Twitch": ["twitch.tv"],
}

# Runs as root through pkexec (passed with `python3 -c`, so it works even
# when this app lives inside an AppImage mount that root can't read).
# It only ever touches the block between the FOCUSBLOCK markers in /etc/hosts.
HELPER = r'''
import os, re, sys, time, subprocess

HOSTS = "/etc/hosts"
BEGIN = "# FOCUSBLOCK-BEGIN"
END = "# FOCUSBLOCK-END"
DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def read_lines():
    with open(HOSTS) as f:
        return f.read().splitlines()


def strip_block(lines):
    out, skipping = [], False
    for line in lines:
        if line.startswith(BEGIN):
            skipping = True
            continue
        if skipping:
            if line.startswith(END):
                skipping = False
                continue
            if line.startswith(("0.0.0.0 ", ":: ")):
                continue
            skipping = False
        out.append(line)
    return out


def expiry_of(lines):
    for line in lines:
        if line.startswith(BEGIN):
            m = re.search(r"expires=(\d+)", line)
            return int(m.group(1)) if m else 0
    return None


def write_lines(lines):
    while lines and not lines[-1].strip():
        lines.pop()
    with open(HOSTS, "w") as f:
        f.write("\n".join(lines) + "\n")
    try:
        subprocess.run(["resolvectl", "flush-caches"], capture_output=True, timeout=5)
    except Exception:
        pass


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "apply":
        seconds = max(0, int(sys.argv[2]))
        domains = sorted({d for d in sys.argv[3:] if DOMAIN.match(d)})
        expires = int(time.time()) + seconds if seconds else 0
        block = ["%s expires=%d" % (BEGIN, expires)]
        for d in domains:
            for h in ([d] if d.startswith("www.") else [d, "www." + d]):
                block.append("0.0.0.0 " + h)
                block.append(":: " + h)
        block.append(END)
        write_lines(strip_block(read_lines()) + block)
        if seconds and os.fork() == 0:
            # Detached root timer: lifts the block when the session ends,
            # even if the app was closed. Does nothing if a newer session
            # replaced this block in the meantime.
            try:
                os.setsid()
                dn = os.open(os.devnull, os.O_RDWR)
                for fd in (0, 1, 2):
                    os.dup2(dn, fd)
                while time.time() < expires:
                    time.sleep(min(30, max(1, expires - time.time())))
                lines = read_lines()
                exp = expiry_of(lines)
                if exp and time.time() >= exp:
                    write_lines(strip_block(lines))
            finally:
                os._exit(0)
    elif action == "remove":
        write_lines(strip_block(read_lines()))
    else:
        sys.exit(2)


main()
'''


# --------------------------------------------------------------------------
# Config, session and autostart files
# --------------------------------------------------------------------------
def starter_modes():
    def sites(*names):
        return sorted({d for n in names for d in PRESETS[n]})

    return {
        "Study": {"selected": [], "domains": sites(*PRESETS)},
        "Work": {
            "selected": [],
            "domains": sites("Reddit", "X / Twitter", "Facebook", "Instagram", "TikTok"),
        },
    }


def load_config():
    """Config layout: {"modes": {name: {selected, domains, timer}}, "custom": [...], "current": name}"""
    try:
        data = json.loads(CONFIG_FILE.read_text())
        if not isinstance(data, dict):
            raise ValueError
    except (OSError, ValueError):
        data = None
    if data is None:
        data = {"modes": starter_modes(), "custom": [], "current": "Study"}
    elif not isinstance(data.get("modes"), dict) or not data["modes"]:
        # config written before modes existed: keep it as a single mode
        data = {
            "modes": {
                "Default": {
                    "selected": data.get("selected", []),
                    "domains": data.get("domains", []),
                }
            },
            "custom": data.get("custom", []),
            "current": "Default",
        }
    data.setdefault("custom", [])
    if data.get("current") not in data["modes"]:
        data["current"] = next(iter(data["modes"]))
    return data


def save_config(data):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(data, indent=2))
    except OSError:
        pass


def load_session():
    try:
        data = json.loads(SESSION_FILE.read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_session(data):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SESSION_FILE.write_text(json.dumps(data, indent=2))
    except OSError:
        pass


def clear_session():
    try:
        SESSION_FILE.unlink()
    except OSError:
        pass


def exec_quote(arg):
    """Quote one argument for a .desktop Exec= line."""
    arg = (
        arg.replace("\\", "\\\\").replace('"', '\\"')
        .replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    )
    return f'"{arg}"'


def launcher_command():
    appimage = os.environ.get("APPIMAGE")  # set by the AppImage runtime
    if appimage:
        return exec_quote(appimage)
    return f"{exec_quote(sys.executable)} {exec_quote(os.path.abspath(__file__))}"


def set_autostart(enabled):
    """While a session runs, restart it in the background after a log in."""
    try:
        if enabled:
            AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
            AUTOSTART_FILE.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=FocusBlock (resume session)\n"
                f"Exec={launcher_command()} --background\n"
                "NoDisplay=true\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
        else:
            AUTOSTART_FILE.unlink()
    except OSError:
        pass


def hosts_block_expiry():
    """None if /etc/hosts has no FocusBlock block, else its expiry (0 = manual)."""
    try:
        with open("/etc/hosts") as f:
            for line in f:
                if line.startswith("# FOCUSBLOCK-BEGIN"):
                    m = re.search(r"expires=(\d+)", line)
                    return int(m.group(1)) if m else 0
    except OSError:
        pass
    return None


def normalize_domain(text):
    """'https://www.YouTube.com/watch?v=1' -> 'youtube.com' (or None)."""
    t = text.strip().lower()
    t = re.sub(r"^[a-z][a-z0-9+.-]*://", "", t)
    t = t.split("/")[0].split("?")[0].split("#")[0].split("@")[-1].split(":")[0]
    if t.startswith("www."):
        t = t[4:]
    return t if DOMAIN_RE.match(t) else None


def fmt_until(ts):
    dt = datetime.fromtimestamp(ts)
    if dt.date() == datetime.now().date():
        return dt.strftime("%H:%M")
    return dt.strftime("%a %H:%M")


def fmt_left(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# --------------------------------------------------------------------------
# Working out which processes belong to an installed app
# --------------------------------------------------------------------------
def match_info(app_info):
    """Return (process_names, flatpak_id) for a .desktop launcher."""
    cmd = app_info.get_commandline() or ""
    try:
        parts = shlex.split(cmd)
    except ValueError:
        parts = cmd.split()
    parts = [p for p in parts if not p.startswith("%")]

    # skip "env FOO=bar" style prefixes (common for snaps)
    while parts and (parts[0] == "env" or "=" in parts[0]):
        parts.pop(0)
    if not parts:
        return set(), None

    exe = os.path.basename(parts[0])

    if exe == "flatpak":
        if "run" in parts:
            for p in parts[parts.index("run") + 1:]:
                if not p.startswith("-") and "." in p:
                    return set(), p
        return set(), None

    if exe in GENERIC_NAMES or INTERPRETER_RE.match(exe):
        return set(), None
    return {exe}, None


def process_names(args, comm):
    names = {comm}
    if args:
        base = os.path.basename(args[0])
        names.add(base)
        # "python3 /path/to/script.py" -> also match "script.py"
        if INTERPRETER_RE.match(base) and len(args) > 1 and not args[1].startswith("-"):
            names.add(os.path.basename(args[1]))
    return names


def scan_processes(uid):
    """Yield (pid, names) for each process owned by this user."""
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            pid = int(entry.name)
            with open(f"/proc/{pid}/comm") as f:
                comm = f.read().strip()
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            continue
        args = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
        yield pid, process_names(args, comm)


def run_helper(args, callback):
    """Run the root helper via pkexec in a thread; callback(ok, code, err) on the UI thread."""
    python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else (
        shutil.which("python3") or "python3"
    )
    cmd = ["pkexec", python, "-c", HELPER, *args]

    def work():
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            ok, code, err = r.returncode == 0, r.returncode, (r.stderr or "").strip()[-200:]
        except FileNotFoundError:
            ok, code, err = False, 127, "pkexec not found (install polkit)"
        except subprocess.TimeoutExpired:
            ok, code, err = False, 124, "timed out waiting for permission"
        GLib.idle_add(lambda: (callback(ok, code, err), False)[1])

    threading.Thread(target=work, daemon=True).start()


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------
def two_digits(spin):
    spin.set_text("%02d" % spin.get_value())
    return True


class AppRow(Gtk.ListBoxRow):
    def __init__(self, key, title, icon, checked, on_toggle):
        super().__init__()
        self.key = key
        self.title_lc = title.lower()

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(12)
        box.set_margin_end(12)

        self.check = Gtk.CheckButton()
        self.check.set_active(checked)
        self.check.connect("toggled", lambda b: on_toggle(key, b.get_active()))
        box.append(self.check)

        image = Gtk.Image.new_from_gicon(icon) if icon else Gtk.Image.new_from_icon_name(
            "application-x-executable"
        )
        image.set_pixel_size(32)
        box.append(image)

        label = Gtk.Label(label=title, xalign=0, hexpand=True)
        box.append(label)

        self.set_child(box)
        self.set_activatable(True)

    def toggle(self):
        self.check.set_active(not self.check.get_active())


class FocusBlockWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="FocusBlock")
        self.set_default_size(480, 760)
        self.set_hide_on_close(True)
        self.connect("close-request", self.on_close_request)

        self._loading = True       # ignore widget signals while (re)loading a mode
        self.config = load_config()
        self.mode = self.config["current"]
        mode_data = self.config["modes"][self.mode]
        self.selected = set(mode_data.get("selected", []))
        self.custom = set(self.config.get("custom", []))
        self.domains = set(d for d in mode_data.get("domains", []) if DOMAIN_RE.match(d))
        self.app_rows = {}         # key -> AppRow
        self.session_mode = None   # name of the mode the running session uses

        self.entries = {}          # key -> {"names": set, "flatpak": str|None}
        self.site_rows = {}        # domain -> ListBoxRow
        self.targets_names = set()
        self.targets_flatpak = set()
        self.active_domains = []   # sites in the running session
        self.active = False
        self.sites_active = False
        self.held = False
        self.cleaning = False
        self.until = None          # epoch seconds, or None for "until I stop it"
        self.kill_count = 0
        self.tick_count = 0
        self.notice = ""
        self.pending_kill = {}     # pid -> time first seen (escalate to SIGKILL)
        self._reverting = False
        self.uid = os.getuid()

        self.build_ui()
        self.load_timer(mode_data.get("timer"))
        self.load_apps()
        for d in sorted(self.domains):
            self.add_site_row(d)
        self.rebuild_targets()

        self.resume_session()
        if not self.active and hosts_block_expiry() is not None:
            # a website block from a finished/crashed session is still in /etc/hosts
            self.cleaning = True
            self.status.set_text("Clearing an old website block…")
            run_helper(["remove"], self.on_sites_removed)

        self._loading = False
        GLib.timeout_add(1000, self.tick)

    # ---- layout ----------------------------------------------------------
    def build_ui(self):
        header = Gtk.HeaderBar()
        self.switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.switch.connect("notify::active", self.on_switch)
        header.pack_end(self.switch)
        header.pack_end(Gtk.Label(label="Blocking"))

        self.stack = Gtk.Stack(vexpand=True)
        header.set_title_widget(Gtk.StackSwitcher(stack=self.stack))
        self.set_titlebar(header)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_margin_top(8)
        root.set_margin_bottom(8)
        root.set_margin_start(8)
        root.set_margin_end(8)
        self.set_child(root)

        self.mode_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.mode_bar.append(Gtk.Label(label="Mode"))
        names = list(self.config["modes"])
        self.mode_model = Gtk.StringList.new(names)
        self.mode_dropdown = Gtk.DropDown(model=self.mode_model, hexpand=True)
        self.mode_dropdown.set_selected(names.index(self.mode))
        self.mode_dropdown.connect("notify::selected", self.on_mode_changed)
        self.mode_bar.append(self.mode_dropdown)
        for label, handler in (
            ("New", self.on_new_mode),
            ("Rename", self.on_rename_mode),
            ("Delete", self.on_delete_mode),
        ):
            button = Gtk.Button(label=label)
            button.connect("clicked", handler)
            self.mode_bar.append(button)
        root.append(self.mode_bar)

        self.stack.add_titled(self.build_apps_page(), "apps", "Apps")
        self.stack.add_titled(self.build_sites_page(), "sites", "Websites")
        root.append(self.stack)

        self.timer_box = self.build_timer_box()
        root.append(self.timer_box)

        self.status = Gtk.Label(
            label="Pick what to block, choose how long, then flip the switch.", xalign=0
        )
        self.status.add_css_class("dim-label")
        self.status.set_wrap(True)
        root.append(self.status)

    def build_timer_box(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(Gtk.Label(label="How long?", xalign=0))

        self.mode_manual = Gtk.CheckButton(label="Until I switch it off")
        box.append(self.mode_manual)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.mode_duration = Gtk.CheckButton(label="For")
        self.mode_duration.set_group(self.mode_manual)
        self.minutes = Gtk.SpinButton.new_with_range(1, 1440, 5)
        self.minutes.set_value(60)
        row.append(self.mode_duration)
        row.append(self.minutes)
        row.append(Gtk.Label(label="minutes"))
        box.append(row)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.mode_until = Gtk.CheckButton(label="Until")
        self.mode_until.set_group(self.mode_manual)
        self.hour = Gtk.SpinButton.new_with_range(0, 23, 1)
        self.minute = Gtk.SpinButton.new_with_range(0, 59, 5)
        self.hour.set_value((datetime.now() + timedelta(hours=1)).hour)
        self.minute.set_value(0)
        for spin in (self.hour, self.minute):
            spin.connect("output", two_digits)
        row.append(self.mode_until)
        row.append(self.hour)
        row.append(Gtk.Label(label=":"))
        row.append(self.minute)
        row.append(Gtk.Label(label="(tomorrow if that time has passed)"))
        box.append(row)

        for widget in (self.mode_manual, self.mode_duration, self.mode_until):
            widget.connect("toggled", self.on_timer_changed)
        for widget in (self.minutes, self.hour, self.minute):
            widget.connect("value-changed", self.on_timer_changed)

        self.mode_duration.set_active(True)
        return box

    def build_apps_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        self.search = Gtk.SearchEntry(placeholder_text="Search apps…")
        self.search.connect("search-changed", lambda *_: self.listbox.invalidate_filter())
        page.append(self.search)

        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.add_css_class("card")
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.set_filter_func(self.filter_row)
        self.listbox.connect("row-activated", lambda _lb, row: row.toggle())
        scroller.set_child(self.listbox)
        page.append(scroller)

        custom_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.custom_entry = Gtk.Entry(
            placeholder_text="Add a process name (e.g. discord)", hexpand=True
        )
        self.custom_entry.connect("activate", self.on_add_custom)
        add_btn = Gtk.Button(label="Add")
        add_btn.connect("clicked", self.on_add_custom)
        custom_box.append(self.custom_entry)
        custom_box.append(add_btn)
        page.append(custom_box)
        return page

    def build_sites_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        entry_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.site_entry = Gtk.Entry(
            placeholder_text="Add a website (e.g. youtube.com)", hexpand=True
        )
        self.site_entry.connect("activate", self.on_add_site)
        add_btn = Gtk.Button(label="Add")
        add_btn.connect("clicked", self.on_add_site)
        entry_box.append(self.site_entry)
        entry_box.append(add_btn)
        page.append(entry_box)

        page.append(Gtk.Label(label="Quick add", xalign=0))
        presets = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            max_children_per_line=4,
            column_spacing=6,
            row_spacing=6,
        )
        for name, doms in PRESETS.items():
            btn = Gtk.Button(label=name)
            btn.connect("clicked", lambda _b, d=doms: self.add_domains(d))
            presets.append(btn)
        page.append(presets)

        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.add_css_class("card")
        self.site_list = Gtk.ListBox()
        self.site_list.set_selection_mode(Gtk.SelectionMode.NONE)
        scroller.set_child(self.site_list)
        page.append(scroller)

        note = Gtk.Label(
            label=(
                "Every site in this list is blocked while blocking is on. This edits "
                "/etc/hosts, so you'll be asked for your password when a session "
                "starts. Restart your browser after starting, and turn off its "
                "“Secure DNS” setting if a site still loads."
            ),
            xalign=0,
            wrap=True,
        )
        note.add_css_class("dim-label")
        page.append(note)
        return page

    def load_apps(self):
        infos = [a for a in Gio.AppInfo.get_all() if a.should_show()]
        infos.sort(key=lambda a: (a.get_display_name() or "").lower())
        seen = set()
        for info in infos:
            name = info.get_display_name() or info.get_id()
            key = "app:" + (info.get_id() or name)
            if key in seen:
                continue
            seen.add(key)
            names, flatpak_id = match_info(info)
            self.entries[key] = {"names": names, "flatpak": flatpak_id}
            row = AppRow(key, name, info.get_icon(), key in self.selected, self.on_toggle)
            self.app_rows[key] = row
            self.listbox.append(row)
        for proc in sorted(self.custom):
            self.add_custom_row(proc, checked=("proc:" + proc) in self.selected)

    def add_custom_row(self, proc, checked):
        key = "proc:" + proc
        self.entries[key] = {"names": {proc}, "flatpak": None}
        row = AppRow(key, f"{proc}  (process)", None, checked, self.on_toggle)
        self.app_rows[key] = row
        self.listbox.prepend(row)

    def add_site_row(self, domain):
        row = Gtk.ListBoxRow()
        row.set_activatable(False)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(12)
        box.set_margin_end(6)
        box.append(Gtk.Label(label=domain, xalign=0, hexpand=True))
        remove = Gtk.Button.new_from_icon_name("user-trash-symbolic")
        remove.add_css_class("flat")
        remove.connect("clicked", lambda _b, d=domain: self.remove_domain(d))
        box.append(remove)
        row.set_child(box)
        self.site_list.append(row)
        self.site_rows[domain] = row

    def filter_row(self, row):
        text = self.search.get_text().strip().lower()
        return (not text) or text in row.title_lc

    # ---- modes ------------------------------------------------------------
    def save(self):
        """Write the current screen into the current mode and store everything."""
        self.config["modes"][self.mode] = {
            "selected": sorted(self.selected),
            "domains": sorted(self.domains),
            "timer": self.timer_settings(),
        }
        self.config["custom"] = sorted(self.custom)
        self.config["current"] = self.mode
        save_config(self.config)

    def timer_settings(self):
        if self.mode_manual.get_active():
            kind = "manual"
        elif self.mode_until.get_active():
            kind = "until"
        else:
            kind = "duration"
        return {
            "kind": kind,
            "minutes": self.minutes.get_value_as_int(),
            "hour": self.hour.get_value_as_int(),
            "minute": self.minute.get_value_as_int(),
        }

    def load_timer(self, timer):
        timer = timer if isinstance(timer, dict) else {}
        was_loading, self._loading = self._loading, True
        self.minutes.set_value(timer.get("minutes", 60))
        self.hour.set_value(timer.get("hour", (datetime.now() + timedelta(hours=1)).hour))
        self.minute.set_value(timer.get("minute", 0))
        {"manual": self.mode_manual, "until": self.mode_until}.get(
            timer.get("kind"), self.mode_duration
        ).set_active(True)
        self._loading = was_loading

    def on_timer_changed(self, *_):
        if not self._loading:
            self.save()

    def refresh_mode_list(self):
        names = list(self.config["modes"])
        self._loading = True
        self.mode_model.splice(0, self.mode_model.get_n_items(), names)
        self.mode_dropdown.set_selected(names.index(self.mode))
        self._loading = False

    def apply_mode_to_ui(self):
        """Show the current mode's apps, websites and timer."""
        data = self.config["modes"][self.mode]
        self.selected = set(data.get("selected", []))
        self.domains = set(d for d in data.get("domains", []) if DOMAIN_RE.match(d))
        self._loading = True
        for key, row in self.app_rows.items():
            row.check.set_active(key in self.selected)
        for domain in list(self.site_rows):
            self.site_list.remove(self.site_rows.pop(domain))
        for domain in sorted(self.domains):
            self.add_site_row(domain)
        self.load_timer(data.get("timer"))
        self._loading = False
        self.rebuild_targets()

    def switch_mode(self, name):
        if name == self.mode or name not in self.config["modes"]:
            return
        self.save()                  # keep what was changed in the old mode
        self.mode = name
        self.apply_mode_to_ui()
        self.save()                  # remember this as the current mode
        self.status.set_text(f"Switched to “{name}”.")

    def on_mode_changed(self, dropdown, _param):
        if self._loading or self.active:
            return
        index = dropdown.get_selected()
        if index < self.mode_model.get_n_items():
            self.switch_mode(self.mode_model.get_string(index))

    def on_new_mode(self, *_):
        self.ask_name("New mode", "", self.create_mode)

    def create_mode(self, name):
        if name in self.config["modes"]:
            self.status.set_text(f"A mode called “{name}” already exists.")
            return
        self.save()
        self.config["modes"][name] = {
            "selected": [], "domains": [], "timer": self.timer_settings(),
        }
        self.mode = name
        self.refresh_mode_list()
        self.apply_mode_to_ui()
        self.save()
        self.status.set_text(f"Created “{name}”. Pick what to block in it.")

    def on_rename_mode(self, *_):
        self.ask_name("Rename mode", self.mode, self.rename_mode)

    def rename_mode(self, new_name):
        if new_name == self.mode:
            return
        if new_name in self.config["modes"]:
            self.status.set_text(f"A mode called “{new_name}” already exists.")
            return
        self.save()
        self.config["modes"] = {
            (new_name if key == self.mode else key): value
            for key, value in self.config["modes"].items()
        }
        self.mode = new_name
        self.save()
        self.refresh_mode_list()

    def on_delete_mode(self, *_):
        if len(self.config["modes"]) <= 1:
            self.status.set_text("You need at least one mode.")
            return
        self.confirm_dialog(
            f"Delete “{self.mode}”?",
            "Its app and website lists will be lost.",
            "Delete",
            self.delete_mode,
        )

    def delete_mode(self):
        names = list(self.config["modes"])
        index = names.index(self.mode)
        del self.config["modes"][self.mode]
        self.mode = list(self.config["modes"])[max(0, index - 1)]
        self.refresh_mode_list()
        self.apply_mode_to_ui()
        self.save()

    def ask_name(self, title, initial, callback):
        win = Gtk.Window(
            transient_for=self, modal=True, title=title,
            default_width=320, resizable=False,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for margin in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{margin}")(16)
        entry = Gtk.Entry(text=initial, max_length=30, placeholder_text="e.g. Study")
        buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6, halign=Gtk.Align.END
        )
        cancel = Gtk.Button(label="Cancel")
        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")

        def done(*_):
            name = entry.get_text().strip()
            win.destroy()
            if name:
                callback(name)

        entry.connect("activate", done)
        save.connect("clicked", done)
        cancel.connect("clicked", lambda _b: win.destroy())
        buttons.append(cancel)
        buttons.append(save)
        box.append(entry)
        box.append(buttons)
        win.set_child(box)
        win.present()

    def confirm_dialog(self, message, detail, ok_label, on_ok, on_cancel=None):
        def cancelled():
            if on_cancel:
                on_cancel()

        if hasattr(Gtk, "AlertDialog"):
            dialog = Gtk.AlertDialog()
            dialog.set_message(message)
            dialog.set_detail(detail)
            dialog.set_buttons(["Cancel", ok_label])
            dialog.set_cancel_button(0)
            dialog.set_default_button(1)

            def done(dlg, result):
                try:
                    choice = dlg.choose_finish(result)
                except GLib.Error:
                    choice = 0
                on_ok() if choice == 1 else cancelled()

            dialog.choose(self, None, done)
        else:  # older GTK 4 releases
            dialog = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.NONE,
                text=message, secondary_text=detail,
            )
            dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dialog.add_button(ok_label, Gtk.ResponseType.OK)

            def on_response(dlg, response):
                dlg.destroy()
                on_ok() if response == Gtk.ResponseType.OK else cancelled()

            dialog.connect("response", on_response)
            dialog.present()

    # ---- editing the block lists ----------------------------------------
    def on_toggle(self, key, checked):
        if self._loading:
            return
        if checked:
            self.selected.add(key)
        else:
            self.selected.discard(key)
        self.save()
        self.rebuild_targets()

    def on_add_custom(self, *_):
        proc = self.custom_entry.get_text().strip()
        if not proc or proc in self.custom:
            return
        self.custom.add(proc)
        self.selected.add("proc:" + proc)
        self.add_custom_row(proc, checked=True)
        self.custom_entry.set_text("")
        self.save()
        self.rebuild_targets()

    def on_add_site(self, *_):
        text = self.site_entry.get_text()
        if not text.strip():
            return
        if not normalize_domain(text):
            self.status.set_text("That doesn't look like a website address.")
            return
        self.add_domains([text])
        self.site_entry.set_text("")

    def add_domains(self, items):
        added = 0
        for item in items:
            domain = normalize_domain(item)
            if domain and domain not in self.domains:
                self.domains.add(domain)
                self.add_site_row(domain)
                added += 1
        if added:
            self.save()

    def remove_domain(self, domain):
        self.domains.discard(domain)
        row = self.site_rows.pop(domain, None)
        if row is not None:
            self.site_list.remove(row)
        self.save()

    # ---- starting and stopping -------------------------------------------
    def compute_until(self):
        if self.mode_manual.get_active():
            return None
        if self.mode_duration.get_active():
            return time.time() + self.minutes.get_value_as_int() * 60
        now = datetime.now()
        target = now.replace(
            hour=self.hour.get_value_as_int(),
            minute=self.minute.get_value_as_int(),
            second=0, microsecond=0,
        )
        if target <= now:
            target += timedelta(days=1)
        return target.timestamp()

    def on_switch(self, switch, _param):
        if self._reverting:
            return
        if not switch.get_active():
            self.stop_blocking()
            return

        self.rebuild_targets()
        has_apps = bool(self.targets_names or self.targets_flatpak)
        if not has_apps and not self.domains:
            self.status.set_text("Select at least one app or website first.")
            self._set_switch(False)
            return
        until = self.compute_until()
        if until:
            self.confirm_lock(until)
        else:
            self.begin_session(None)

    def confirm_lock(self, until):
        self.confirm_dialog(
            f"Lock blocking until {fmt_until(until)}?",
            "You won't be able to turn it off before then, even if you close "
            "and reopen FocusBlock.",
            "Start blocking",
            lambda: self.begin_session(until),
            lambda: self._set_switch(False),
        )

    def begin_session(self, until):
        self.session_mode = self.mode
        self.active = True
        self.until = until
        self.kill_count = 0
        self.notice = ""
        self.active_domains = sorted(self.domains)
        self.persist_session()
        set_autostart(True)
        self.hold_app()
        self.refresh_lock_ui()
        if self.active_domains:
            self.status.set_text("Waiting for permission to block websites…")
            seconds = max(1, int(until - time.time())) if until else 0
            run_helper(["apply", str(seconds), *self.active_domains], self.on_sites_applied)
        self.tick()

    def persist_session(self):
        save_session({
            "mode": self.session_mode,
            "until": self.until or 0,
            "names": sorted(self.targets_names),
            "flatpak": sorted(self.targets_flatpak),
            "domains": self.active_domains,
        })

    def resume_session(self):
        """Pick up a session that was running before the app was (re)started."""
        data = load_session()
        if not data:
            return
        until = float(data.get("until") or 0) or None
        if until and time.time() >= until:
            clear_session()
            set_autostart(False)
            return
        self.targets_names = set(data.get("names", []))
        self.targets_flatpak = set(data.get("flatpak", []))
        self.active_domains = [d for d in data.get("domains", []) if DOMAIN_RE.match(d)]
        self.sites_active = bool(self.active_domains)
        self.session_mode = data.get("mode")
        self.until = until
        self.active = True
        self.hold_app()
        self.refresh_lock_ui()
        self.update_status()

    def hold_app(self):
        if not self.held:
            self.get_application().hold()   # keep running with no window open
            self.held = True

    def release_app(self):
        if self.held:
            self.get_application().release()
            self.held = False

    def refresh_lock_ui(self):
        self.stack.set_sensitive(not self.active)
        self.mode_bar.set_sensitive(not self.active)
        self.timer_box.set_sensitive(not self.active)
        self.switch.set_sensitive(not (self.active and self.until))
        self._set_switch(self.active)

    def _set_switch(self, value):
        self._reverting = True
        self.switch.set_active(value)
        self._reverting = False

    def stop_blocking(self, timed_out=False, remove_sites=True, message="Blocking is off."):
        had_sites = self.sites_active
        if self.active:
            self.active = False
            self.until = None
            self.notice = ""
            self.pending_kill.clear()
            self.active_domains = []
            self.session_mode = None
            clear_session()
            set_autostart(False)
            self.release_app()
            self.rebuild_targets()
            self.refresh_lock_ui()
        self.sites_active = False

        if had_sites and remove_sites:
            if timed_out:
                # the root-side timer lifts the block itself; double-check shortly
                GLib.timeout_add_seconds(5, self.verify_sites_cleared)
                self.status.set_text(message)
            else:
                self.status.set_text("Unblocking websites…")
                run_helper(["remove"], self.on_sites_removed)
        else:
            self.status.set_text(message)

    def verify_sites_cleared(self):
        if not self.active and hosts_block_expiry() is not None:
            run_helper(["remove"], self.on_sites_removed)
        return False

    # ---- results from the privileged helper ------------------------------
    def on_sites_applied(self, ok, code, err):
        if not self.active:
            # session was stopped while the password prompt was open
            if ok:
                run_helper(["remove"], self.on_sites_removed)
            return
        if ok:
            self.sites_active = True
            self.update_status()
            return
        reason = "permission was cancelled" if code in (126, 127) and not err else (
            err or f"error {code}"
        )
        self.active_domains = []
        if self.targets_names or self.targets_flatpak:
            self.persist_session()
            self.notice = f"websites NOT blocked ({reason})"
        else:
            self.stop_blocking(
                remove_sites=False, message=f"Couldn't block websites: {reason}."
            )

    def on_sites_removed(self, ok, code, err):
        self.cleaning = False
        if ok:
            if not self.active:
                self.status.set_text("Blocking is off.")
        else:
            self.status.set_text(
                "Couldn't lift the website block "
                f"({err or f'error {code}'}). Delete the FOCUSBLOCK lines from "
                "/etc/hosts, or reopen FocusBlock to try again."
            )
        app = self.get_application()
        if getattr(app, "quit_when_idle", False) and not self.active:
            app.quit()

    def notify(self, title, body):
        try:
            note = Gio.Notification.new(title)
            note.set_body(body)
            self.get_application().send_notification(None, note)
        except Exception:
            pass

    def on_close_request(self, _win):
        if not self.active:
            if self.cleaning:
                self.get_application().quit_when_idle = True
                return False
            self.get_application().quit()
        else:
            if self.until:
                body = f"Still blocking in the background until {fmt_until(self.until)}."
            else:
                body = "Still blocking in the background. Open FocusBlock to stop it."
            self.notify("FocusBlock is running", body)
        return False  # window just hides while blocking continues

    # ---- blocking engine -------------------------------------------------
    def rebuild_targets(self):
        if self.active:
            return  # the running session keeps its own snapshot
        names, flat = set(), set()
        for key in self.selected:
            entry = self.entries.get(key)
            if not entry:
                continue
            names |= entry["names"]
            if entry["flatpak"]:
                flat.add(entry["flatpak"])
        self.targets_names, self.targets_flatpak = names, flat

    def matches(self, proc_names):
        if proc_names & self.targets_names:
            return True
        # /proc/<pid>/comm is cut to 15 characters
        return any(len(t) > 15 and t[:15] in proc_names for t in self.targets_names)

    def tick(self):
        if not self.active:
            return True
        self.tick_count += 1

        if self.until and time.time() >= self.until:
            self._set_switch(False)
            self.notify("FocusBlock", "Time's up. Everything is unblocked.")
            self.stop_blocking(timed_out=True, message="Session finished. Nice focus!")
            return True

        if self.targets_names:
            me = {os.getpid(), os.getppid()}
            now = time.monotonic()
            for pid, names in scan_processes(self.uid):
                if pid in me or not self.matches(names):
                    continue
                try:
                    if pid in self.pending_kill and now - self.pending_kill[pid] > 2:
                        os.kill(pid, signal.SIGKILL)
                        self.pending_kill.pop(pid, None)
                    elif pid not in self.pending_kill:
                        os.kill(pid, signal.SIGTERM)
                        self.pending_kill[pid] = now
                        self.kill_count += 1
                except ProcessLookupError:
                    self.pending_kill.pop(pid, None)
                except PermissionError:
                    pass

        if self.targets_flatpak and self.tick_count % 3 == 0:
            for app_id in self.targets_flatpak:
                try:
                    subprocess.run(
                        ["flatpak", "kill", app_id],
                        capture_output=True, timeout=3, check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass

        self.update_status()
        return True

    def update_status(self):
        parts = []
        n_apps = len(self.targets_names) + len(self.targets_flatpak)
        if n_apps:
            parts.append(f"{n_apps} app{'s' if n_apps != 1 else ''}")
        if self.sites_active:
            n = len(self.active_domains)
            parts.append(f"{n} site{'s' if n != 1 else ''}")
        label = f"{self.session_mode} · " if self.session_mode else ""
        text = label + "Blocking " + (" + ".join(parts) if parts else "…")
        if self.until:
            text += f" · locked until {fmt_until(self.until)} ({fmt_left(self.until - time.time())} left)"
        if n_apps:
            text += f" · closed {self.kill_count} time{'s' if self.kill_count != 1 else ''}"
        if self.notice:
            text += f" · {self.notice}"
        self.status.set_text(text)


class FocusBlockApp(Gtk.Application):
    def __init__(self, background=False):
        super().__init__(application_id=APP_ID)
        self.win = None
        self.background = background
        self.quit_when_idle = False

    def do_activate(self):
        first = self.win is None
        if first:
            self.win = FocusBlockWindow(self)
        if first and self.background:
            # started at login to resume a session: stay hidden, or leave
            if not self.win.active:
                if self.win.cleaning:
                    self.quit_when_idle = True
                else:
                    self.quit()
            return
        self.win.present()


if __name__ == "__main__":
    background = "--background" in sys.argv
    argv = [a for a in sys.argv if a != "--background"]
    sys.exit(FocusBlockApp(background=background).run(argv))
