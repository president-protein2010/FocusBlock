# FocusBlock

A native Linux (GTK 4) app that blocks distracting **apps** and **websites** until a time you choose.

- Pick any installed app (or type a process name) and any website to block.
- **Modes**: save different setups, like *Study* or *Work*, each with its own apps, websites and
  usual timer, and switch between them in one click.
- Block **for N minutes**, **until a clock time**, or until you switch it off.
- Timed sessions are **locked**: the switch can't be turned off early, closing the window doesn't stop
  it, and it resumes after a log out or reboot.
- Apps are closed the moment they start. Websites are blocked system-wide through `/etc/hosts`.

## Download

Get **`FocusBlock-x86_64.AppImage`** from the [latest release](../../releases/latest), then:

```bash
chmod +x FocusBlock-x86_64.AppImage
./FocusBlock-x86_64.AppImage
```

The AppImage uses your system's Python and GTK 4, so install these once if you don't have them:

| Distro | Command |
|---|---|
| Debian / Ubuntu / Mint | `sudo apt install python3-gi gir1.2-gtk-4.0 policykit-1` |
| Fedora | `sudo dnf install python3-gobject gtk4 polkit` |
| Arch / CachyOS / Manjaro | `sudo pacman -S python-gobject gtk4 polkit` |

Optionally verify the download with the `.sha256` file: `sha256sum -c FocusBlock-x86_64.AppImage.sha256`.

### Add it to your app menu

Move the AppImage somewhere permanent (e.g. `~/Applications`) and use
[AppImageLauncher](https://github.com/TheAssassin/AppImageLauncher), or create
`~/.local/share/applications/io.github.focusblock.desktop`:

```ini
[Desktop Entry]
Type=Application
Name=FocusBlock
Comment=Block distracting apps and websites
Exec=/home/YOU/Applications/FocusBlock-x86_64.AppImage
Terminal=false
Categories=Utility;
```

Don't move the file afterwards: resuming a session after reboot remembers its location.

## Modes

Use the **Mode** drop-down at the top to switch setups, and **New / Rename / Delete** to manage them.
Whatever you tick, add or set the timer to is saved into the current mode automatically.
FocusBlock starts with two example modes (*Study* blocks social media and video sites, *Work* blocks
social media); edit them or make your own, for example *Study*: Steam, Discord, YouTube and
*Deep work*: everything. A running session is locked to its mode, so you can't switch modes to dodge it.

Settings live in `~/.config/focusblock/config.json`.

## Run from source

```bash
python3 focusblock.py
```

## Build the AppImage yourself

```bash
./build-appimage.sh      # needs internet once, to fetch appimagetool
```

Releases are built automatically by GitHub Actions whenever a tag like `v1.0.0` is pushed.

## How it works, and its limits

- **Website blocking** adds a clearly marked block (`# FOCUSBLOCK-BEGIN` … `# FOCUSBLOCK-END`) to
  `/etc/hosts` through `pkexec`, so you get a normal password prompt. The small helper is the `HELPER`
  string in `focusblock.py`; it only touches that block and validates every domain.
  Restart your browser after starting, and disable its "Secure DNS" setting if a site still loads.
- **App blocking** runs as your user and closes matching processes. It is a self-control tool, not a
  security boundary: you can still kill it from a terminal. Websites stay blocked until the time ends
  because lifting them needs your password.
- Some apps start through wrapper scripts; if one slips through, add its real process name
  (`ps aux | grep -i name`) in the Apps tab.
- If a website block is ever left behind (e.g. after a crash), reopen FocusBlock and it clears it, or
  delete the `FOCUSBLOCK` lines from `/etc/hosts`.

## License

MIT, see [LICENSE](LICENSE).
