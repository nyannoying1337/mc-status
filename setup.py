#!/usr/bin/env python3
"""mc-status setup: everything between "I made my own copy" and "it's live".

    python setup.py                 guided setup; safe to run again
    python setup.py invite          new invite key and link (old links stop working)
    python setup.py token           new push token for the agent
    python setup.py deploy          deploy the Worker from this machine
    python setup.py worker-config   write worker/wrangler.generated.toml (used by CI)
    python setup.py autostart       start the agent when you log in
    python setup.py restart         restart the agent after pulling changes
    python setup.py mod             put the newest mod jar into your instances, or update it there
    python setup.py demo-assets     fill site/demo/ from your frame archive, for ?demo
    python setup.py server          optional server tool: keys, and the server mod's config file

Secrets are generated here and handed straight to wrangler (and to GitHub if
the gh CLI is installed). They're never printed; the push token is also kept in
agent/config.toml, which is gitignored.

Needs Python 3.11+. Deploying from this machine also needs Node.js (for npx).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
AGENT = ROOT / "agent"
WORKER = ROOT / "worker"
CONFIG = AGENT / "config.toml"
EXAMPLE = AGENT / "config.example.toml"
WRANGLER = ["npx", "--yes", "wrangler@4"]
TASK_NAME = "mc-status agent"
SYSTEMD_UNIT = "mc-status-agent.service"

DRY_RUN = False
ASSUME_YES = False
NO_TRAY = False

# never crash on a console that can't show a character
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")


# ---------------------------------------------------------------- terminal helpers

def say(text: str = "") -> None:
    print(text, flush=True)


def step(title: str) -> None:
    say(f"\n== {title}")


def ask(question: str, default: str = "") -> str:
    if ASSUME_YES:
        return default
    suffix = f" [{default}]" if default else ""
    answer = input(f"{question}{suffix}: ").strip()
    return answer or default


def confirm(question: str, default: bool = True) -> bool:
    if ASSUME_YES:
        return default
    answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not answer else answer.startswith("y")


class MissingProgram(FileNotFoundError):
    """A program setup needs isn't installed. Said in a sentence rather than a traceback."""


# Where the programs setup starts come from, for the ones a fresh machine lacks.
NODE_PACKAGES = (
    ("apt", "sudo apt install nodejs npm"),
    ("dnf", "sudo dnf install nodejs npm"),
    ("pacman", "sudo pacman -S nodejs npm"),
    ("zypper", "sudo zypper install nodejs npm"),
    ("brew", "brew install node"),
    ("winget", "winget install OpenJS.NodeJS.LTS"),
)


def missing_program_help(name: str) -> list[str]:
    if name in ("npx", "npm", "node"):
        lines = [f"`{name}` isn't installed. It comes with Node.js (20 or newer), which the Cloudflare",
                 "tool wrangler runs on: setup uses it to deploy the Worker and to store its secrets."]
        for tool, command in NODE_PACKAGES:
            if shutil.which(tool):
                lines.append(f"  {command}")
                break
        else:
            lines.append("  https://nodejs.org/en/download")
        lines.append("Install it, open a new terminal, and run the same command again: setup is safe to run twice.")
        return lines
    return [f"`{name}` isn't installed or isn't on PATH. Install it and run the same command again."]


def run(command: list[str], *, cwd: Path | None = None, input_text: str | None = None, capture: bool = False):
    if DRY_RUN:
        say(f"  (dry run) would run: {' '.join(command)}")
        return subprocess.CompletedProcess(command, 0, "", "")
    executable = shutil.which(command[0])
    if not executable:
        raise MissingProgram(command[0])
    # wrangler prints UTF-8 (emoji, box drawing); the console's code page can't decode that
    return subprocess.run([executable, *command[1:]], cwd=cwd, input=input_text, text=True,
                          encoding="utf-8", errors="replace", capture_output=capture)


def copy_to_clipboard(text: str) -> bool:
    for command in (["clip"], ["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(command[0]):
            try:
                subprocess.run(command, input=text, text=True, check=True)
                return True
            except (OSError, subprocess.CalledProcessError):
                continue
    return False


# ---------------------------------------------------------------- config.toml

def load_config() -> dict:
    if not CONFIG.is_file():
        return {}
    with CONFIG.open("rb") as handle:
        return tomllib.load(handle)


def set_config_value(section: str, key: str, value: str) -> None:
    """Change one `key = "value"` line inside [section], keeping every comment."""
    if DRY_RUN and CONFIG.is_file():
        say(f"  (dry run) would set [{section}] {key} in {CONFIG.relative_to(ROOT)}")
        return
    if not CONFIG.is_file():
        shutil.copyfile(EXAMPLE, CONFIG)
    text = CONFIG.read_text(encoding="utf-8")
    pattern = re.compile(rf'(^\[{re.escape(section)}\][^\[]*?^{re.escape(key)}\s*=\s*)"[^"]*"', re.M | re.S)
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    if pattern.search(text):
        text = pattern.sub(lambda match: f'{match.group(1)}"{escaped}"', text, count=1)
    elif re.search(rf"^\[{re.escape(section)}\]", text, re.M):
        text = re.sub(rf"(^\[{re.escape(section)}\]\n)", lambda m: f'{m.group(1)}{key} = "{escaped}"\n', text, count=1, flags=re.M)
    else:
        text = f'[{section}]\n{key} = "{escaped}"\n\n' + text
    CONFIG.write_text(text, encoding="utf-8")


def placeholder(value: str | None) -> bool:
    return not value or "change-me" in value or "your-" in value or "example" in value


def configured(config: dict) -> bool:
    """Has setup finished here before? Then its secrets are live and replacing one costs something."""
    worker = config.get("worker", {})
    return not placeholder(worker.get("url")) and not placeholder(worker.get("token"))


# ---------------------------------------------------------------- GitHub

def repo_slug() -> str | None:
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    except OSError:
        return None
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    return match.group(1) if match else None


def gh_ready() -> bool:
    if DRY_RUN or not shutil.which("gh"):
        return False
    return subprocess.run([shutil.which("gh"), "auth", "status"], capture_output=True).returncode == 0


def github_secret(name: str, value: str) -> bool:
    if not gh_ready():
        return False
    return run(["gh", "secret", "set", name], cwd=ROOT, input_text=value, capture=True).returncode == 0


def github_variable(name: str, value: str) -> bool:
    if not gh_ready():
        return False
    return run(["gh", "variable", "set", name, "--body", value], cwd=ROOT, capture=True).returncode == 0


# ---------------------------------------------------------------- the Worker

def worker_domain(api_url: str) -> str | None:
    """A custom domain gets a route; *.workers.dev needs none."""
    host = urlparse(api_url).hostname or ""
    return None if not host or host.endswith(".workers.dev") or placeholder(api_url) else host


def write_worker_config(api_url: str) -> Path:
    base = (WORKER / "wrangler.toml").read_text(encoding="utf-8")
    domain = worker_domain(api_url)
    if domain:
        route = f'routes = [{{ pattern = "{domain}", custom_domain = true }}]\n'
        base = re.sub(r"^(compatibility_date = .*\n)", lambda m: m.group(1) + route, base, count=1, flags=re.M)
    target = WORKER / "wrangler.generated.toml"
    target.write_text("# Generated by setup.py from wrangler.toml; don't edit.\n" + base, encoding="utf-8")
    return target


def deploy_worker(api_url: str) -> str | None:
    """Deploy with wrangler (it opens a browser to log in the first time).
    Returns the workers.dev URL wrangler reports, if any."""
    generated = write_worker_config(api_url)
    say(f"Deploying the Worker{' to ' + worker_domain(api_url) if worker_domain(api_url) else ''}...")
    result = run([*WRANGLER, "deploy", "-c", generated.name], cwd=WORKER, capture=True)
    output = (result.stdout or "") + (result.stderr or "")
    say(output.strip()[-1500:])
    if result.returncode:
        raise SystemExit("wrangler deploy failed; see the output above")
    match = re.search(r"https://[\w.-]+\.workers\.dev", output)
    return match.group(0) if match else None


def worker_secret(name: str, value: str) -> None:
    """Store a Worker secret without it touching the command line or the screen."""
    say(f"Storing {name} as a Worker secret...")
    generated = write_worker_config(load_config().get("worker", {}).get("url", ""))
    result = run([*WRANGLER, "secret", "put", name, "-c", generated.name], cwd=WORKER, input_text=value, capture=True)
    if result.returncode == 0:
        return
    # With its input piped, wrangler counts as non-interactive: it won't open the
    # browser to log in, and on some terminals it won't read the value either. So
    # the second go hands the value over in a file only this user can read, and
    # leaves the terminal to wrangler, which can then ask you to log in.
    say("wrangler didn't take it that way (not logged in to Cloudflare yet, most likely); trying again.")
    say("If a browser opens, log in to Cloudflare there.")
    handle, temp = tempfile.mkstemp(prefix="mc-status-secret-", suffix=".json")  # created 0600
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump({name: value}, file)
        if run([*WRANGLER, "secret", "bulk", temp, "-c", generated.name], cwd=WORKER).returncode == 0:
            return
    finally:
        Path(temp).unlink(missing_ok=True)
    # Last resort: wrangler asks, and you paste from the clipboard.
    if not copy_to_clipboard(value):
        said = ((result.stderr or "") + (result.stdout or "")).strip()
        if said:
            say("\nWhat wrangler said the first time:")
            say(said[-1500:])
        raise SystemExit(f"Couldn't store {name}. Running `npx wrangler@4 login` in {WORKER} and then this "
                         "command again usually does it.")
    say(f"\n{name} is on your clipboard. When wrangler asks for the secret value: paste (Ctrl+V / Cmd+V), then Enter.")
    try:
        if run([*WRANGLER, "secret", "put", name, "-c", generated.name], cwd=WORKER).returncode:
            raise SystemExit(f"wrangler secret put {name} failed")
    finally:
        copy_to_clipboard(" ")
        say("Clipboard cleared.")


def check_worker(api_url: str, token: str) -> bool:
    """A harmless keyed read: 401 means the Worker isn't set up with these secrets yet."""
    if DRY_RUN:
        return True
    request = urllib.request.Request(f"{api_url.rstrip('/')}/status", method="POST", data=b"not json",
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(request, timeout=15)
    except urllib.error.HTTPError as err:
        return err.code == 400  # token accepted, body refused: nothing was changed
    except OSError:
        return False
    return True


# ---------------------------------------------------------------- the mod and the agent

def install_agent_requirements() -> None:
    venv = AGENT / ".venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.exists():
        say("Creating agent/.venv...")
        run([sys.executable, "-m", "venv", str(venv)])
    run([str(python), "-m", "pip", "install", "--quiet", "--upgrade", "-r", str(AGENT / "requirements.txt")])
    if os.name == "nt":
        # The tray icon. On Windows the agent runs with no console at all, and
        # pystray needs nothing but ctypes. The agent runs fine without it, so a
        # failure here is worth a line and no more.
        tray = run([str(python), "-m", "pip", "install", "--quiet", "--upgrade",
                    "-r", str(AGENT / "requirements-tray.txt")], capture=True)
        if tray.returncode:
            say("Couldn't install the tray icon's package — the agent will run without an icon.")
    elif sys.platform.startswith("linux") and not NO_TRAY:
        install_linux_tray(venv, python)


# What pystray draws the icon with on Linux. PyGObject and the indicator library
# come from the distribution: built from pip they need a compiler and a page of
# headers, and every desktop that has a tray has these packaged.
LINUX_TRAY_CHECK = """
import gi
gi.require_version("Gtk", "3.0")
for name in ("AyatanaAppIndicator3", "AppIndicator3"):
    try:
        gi.require_version(name, "0.1")
        break
    except ValueError:
        pass
else:
    raise SystemExit("no AppIndicator library")
# found, not imported: importing pystray opens the display, and setup may well be
# run over SSH
import importlib.util
if importlib.util.find_spec("pystray") is None:
    raise SystemExit("no pystray")
"""
LINUX_TRAY_PACKAGES = (
    ("apt", "sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1"),
    ("dnf", "sudo dnf install python3-gobject libayatana-appindicator-gtk3"),
    ("pacman", "sudo pacman -S python-gobject libayatana-appindicator"),
    ("zypper", "sudo zypper install python3-gobject typelib-1_0-AyatanaAppIndicator3-0_1"),
)


def linux_tray_works() -> bool:
    """Whether agent/.venv can draw a tray icon."""
    python = agent_python()
    if DRY_RUN or not python.exists():
        return False
    return subprocess.run([str(python), "-c", LINUX_TRAY_CHECK], capture_output=True).returncode == 0


def install_linux_tray(venv: Path, python: Path) -> None:
    tray = run([str(python), "-m", "pip", "install", "--quiet", "--upgrade",
                "-r", str(AGENT / "requirements-tray.txt")], capture=True)
    if tray.returncode:
        say("Couldn't install the tray icon's package — the agent will run without an icon.")
        return
    if DRY_RUN or linux_tray_works():
        return
    # The distribution's PyGObject is installed for the system Python, and a venv
    # doesn't look there unless told to. Packages in the venv still come first.
    settings = venv / "pyvenv.cfg"
    try:
        text = settings.read_text(encoding="utf-8")
        opened = re.sub(r"(?m)^include-system-site-packages\s*=.*$", "include-system-site-packages = true", text)
        if opened != text:
            settings.write_text(opened, encoding="utf-8")
            if linux_tray_works():
                return
            settings.write_text(text, encoding="utf-8")  # didn't help: leave the venv as it was
    except OSError:
        pass
    say("No tray icon yet: it needs GTK and AppIndicator for Python, from your distribution.")
    for tool, command in LINUX_TRAY_PACKAGES:
        if shutil.which(tool):
            say(f"  {command}")
            break
    else:
        say("  Install PyGObject (python3-gi) and libayatana-appindicator with your package manager.")
    say("  Then run `python setup.py autostart` again. Until then the agent runs without an icon.")


def linux_desktop_session() -> bool:
    """Whether a unit bound to the graphical session would actually be started:
    a desktop is running, and it tells systemd so. Plain window managers often
    don't, and a unit waiting for a session that never comes is no agent at all."""
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        return False
    try:
        done = subprocess.run(["systemctl", "--user", "is-active", "graphical-session.target"],
                              capture_output=True, text=True)
    except OSError:
        return False
    return done.stdout.strip() == "active"


def systemd_unit(tray: bool) -> str:
    """The agent's user service. With the tray icon it belongs to the desktop
    session: started once there is a panel to sit in and a display to draw on,
    stopped at logout. Without, it starts at login and needs no desktop."""
    agent, log = AGENT / "agent.py", AGENT / "agent.log"
    session = "graphical-session.target"
    after = f"network-online.target {session}" if tray else "network-online.target"
    part_of = f"PartOf={session}\n" if tray else ""
    flag = " --tray" if tray else ""
    # The icon has a Quit, and it should mean it: only a crash brings the agent back.
    restart = "on-failure" if tray else "always"
    return f"""[Unit]
Description=mc-status agent
After={after}
Wants=network-online.target
{part_of}
[Service]
WorkingDirectory={AGENT}
ExecStart={agent_python()} {agent} --config {CONFIG} --log-file {log}{flag}
Restart={restart}
RestartSec=10

[Install]
WantedBy={session if tray else "default.target"}
"""


def agent_python(windowless: bool = False) -> Path:
    venv = AGENT / ".venv"
    if os.name == "nt":
        return venv / "Scripts" / ("pythonw.exe" if windowless else "python.exe")
    return venv / "bin" / "python"


def install_autostart() -> None:
    if sys.platform == "win32":
        run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(AGENT / "install-windows.ps1")]
            + (["-NoTray"] if NO_TRAY else []))
        return
    agent = AGENT / "agent.py"
    log = AGENT / "agent.log"
    if sys.platform == "darwin":
        plist = Path.home() / "Library/LaunchAgents/io.github.mc-status.agent.plist"
        body = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>io.github.mc-status.agent</string>
  <key>ProgramArguments</key><array>
    <string>{agent_python()}</string><string>{agent}</string><string>--config</string><string>{CONFIG}</string>
    <string>--log-file</string><string>{log}</string>
  </array>
  <key>WorkingDirectory</key><string>{AGENT}</string>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
</dict></plist>
"""
        if DRY_RUN:
            say(f"  (dry run) would write {plist}")
            return
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(body, encoding="utf-8")
        run(["launchctl", "unload", str(plist)], capture=True)
        run(["launchctl", "load", str(plist)])
        say(f"Installed {plist}")
        return
    unit = Path.home() / ".config/systemd/user" / SYSTEMD_UNIT
    if DRY_RUN:
        say(f"  (dry run) would write {unit}")
        return
    tray = False
    if not NO_TRAY and linux_tray_works():
        tray = linux_desktop_session()
        if not tray:
            say("No tray icon: this desktop doesn't start systemd's graphical-session.target, which is")
            say("what would bring the icon up with it. The agent starts at login without one; for the")
            say(f"icon, start `{agent_python()} {agent} --tray` from your window manager's autostart instead.")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(systemd_unit(tray), encoding="utf-8")
    run(["systemctl", "--user", "daemon-reload"])
    # reenable, not enable: going between the two targets must take the old link away
    run(["systemctl", "--user", "reenable", SYSTEMD_UNIT])
    run(["systemctl", "--user", "restart", SYSTEMD_UNIT])
    say(f"Installed {unit}" + (", with the tray icon" if tray else ""))
    if tray and "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper():
        say("GNOME only shows tray icons with the AppIndicator extension (Ubuntu has it built in):")
        say("  https://extensions.gnome.org/extension/615/appindicator-support/")


DEMO_DIR = ROOT / "site" / "demo"
DEMO_FRAMES = 8
DEMO_FULL_WIDTH, DEMO_THUMB_WIDTH = 640, 320
DEMO_PANORAMA_WIDTH = 1536  # a 6:1 strip; panorama.js slices it into six faces
DEMO_BUDGET = 400 * 1024  # keep the branch small; it is force-pushed whole every time
DEMO_BRANCH = "demo"


def _demo_days(root: Path) -> list[Path]:
    return sorted(d for d in root.iterdir()
                  if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name))


def _blank(path: Path) -> bool:
    """A frame with almost no variation: a loading screen, or a capture taken in the dark."""
    from PIL import Image
    try:
        with Image.open(path) as image:
            # draft() lets the JPEG decoder skip most of its work; this only needs to
            # know whether the picture is flat, and the archive can hold hundreds.
            image.draft("L", (32, 32))
            low, high = image.convert("L").getextrema()
    except OSError:
        return True  # unreadable is no more use than blank
    return high - low < 8


def _spread(items: list, count: int) -> list:
    """`count` items spread evenly across the list, ends included.

    The newest frames are minutes apart and look nearly identical; a demo wants the
    scrubber to show the day going by.
    """
    if len(items) <= count:
        return items
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def build_demo_assets() -> None:
    """Fill site/demo/ from your own frame archive, so ?demo showcases a real world.

    Images only. The demo page keeps its own invented coordinates and timestamps, so
    what lands here can't say where you actually play — the archive's day.json, which
    is the file that holds positions, is never read.
    """
    try:
        from PIL import Image
    except ImportError:
        # Pillow lives in the agent's venv, not necessarily in whatever python you
        # typed. Re-run there rather than making you work out the path — which is
        # Scripts\python.exe on Windows and bin/python everywhere else.
        python = agent_python()
        # sys.prefix, not the executable path: a venv's python is usually a symlink to
        # the system one, so comparing resolved paths would say we are already inside
        # it and skip the re-run. sys.prefix is the venv directory when we really are.
        inside = Path(sys.prefix).resolve() == (AGENT / ".venv").resolve()
        if python.is_file() and not inside:
            say(f"Pillow isn't in this Python; re-running with {python}")
            arguments = [str(python), __file__, "demo-assets"]
            if DRY_RUN:
                arguments.append("--dry-run")
            raise SystemExit(subprocess.run(arguments, cwd=ROOT).returncode)
        say("Pillow isn't installed, and agent/.venv can't supply it.")
        say("Run `python setup.py` and say yes at step 5, which installs the agent's packages.")
        return

    config = load_config()
    raw = config.get("shots", {}).get("directory")
    root = Path(os.path.expandvars(raw)).expanduser() if raw else AGENT / "shots"
    if not root.is_dir():
        say(f"No frame archive at {root}.")
        say("Set [shots] keep = true in agent/config.toml, restart the agent, and play a while.")
        return

    found = sorted(path for day in _demo_days(root)
                   for path in day.glob("*.jpg") if not path.name.endswith(".t.jpg"))
    # The first capture of a session is often taken before the world has drawn, so it
    # is solid black — and being the oldest, it lands at the head of the strip where
    # it is the first thing anyone sees.
    frames = [path for path in found if not _blank(path)]
    if len(found) - len(frames):
        say(f"Skipped {len(found) - len(frames)} blank frame(s) — captured before the world drew.")
    if len(frames) < DEMO_FRAMES:
        say(f"Only {len(frames)} usable frame(s) in {root}; the demo scrubber wants {DEMO_FRAMES}.")
        say("[shots] every_seconds defaults to 300, so ten minutes is two frames. Set it to")
        say("60, run `python setup.py restart`, and play for ten minutes.")
        return
    chosen = _spread(frames, DEMO_FRAMES)

    panoramas = sorted((root / "pano").glob("*.jpg")) if (root / "pano").is_dir() else []
    if not panoramas:
        say("No panorama in the archive yet — one is written when you Save & Quit a")
        say("singleplayer world. ?demo=offline will keep the old one until then.")

    def write(image, path: Path, width: int) -> int:
        if image.width > width:
            image = image.resize((width, round(image.height * width / image.width)), Image.LANCZOS)
        if DRY_RUN:
            return 0
        image.convert("RGB").save(path, format="WEBP", quality=80, method=6)
        return path.stat().st_size

    if not DRY_RUN:
        DEMO_DIR.mkdir(parents=True, exist_ok=True)
    total = 0
    for index, source in enumerate(chosen):
        with Image.open(source) as image:
            total += write(image, DEMO_DIR / f"frame-{index}.webp", DEMO_FULL_WIDTH)
            total += write(image, DEMO_DIR / f"frame-{index}.t.webp", DEMO_THUMB_WIDTH)
    if panoramas:
        with Image.open(panoramas[-1]) as image:
            total += write(image, DEMO_DIR / "panorama.webp", DEMO_PANORAMA_WIDTH)

    if DRY_RUN:
        say(f"  (dry run) would write {len(chosen)} frames + thumbnails"
            + (" and a panorama" if panoramas else "") + f" to {DEMO_DIR.relative_to(ROOT)}")
        return
    say(f"Wrote {len(chosen) * 2 + len(panoramas[-1:])} files to "
        f"{DEMO_DIR.relative_to(ROOT)} ({total // 1024} KB).")
    if total > DEMO_BUDGET:
        say(f"That's over the {DEMO_BUDGET // 1024} KB this is meant to stay under.")
        say("The branch is force-pushed whole each time, so trim them first.")
    publish_demo_assets()


def publish_demo_assets(remote: str = "origin") -> None:
    """Force-push site/demo/ to the `demo` branch, the way archive.py publishes frames.

    These are pictures of your world. Keeping them off main means someone who forks
    this to run their own page gets a clean checkout instead of your screenshots, and
    pages.yml skips the branch entirely on a fork so their site never serves them.
    """
    try:
        url = subprocess.run(["git", "remote", "get-url", remote], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as err:
        say(f"No git remote to publish to ({err}); site/demo/ is written but not pushed.")
        return
    if DRY_RUN:
        say(f"  (dry run) would force-push site/demo/ to the {DEMO_BRANCH} branch")
        return

    work = DEMO_DIR.parent / ".demo-publish"
    shutil.rmtree(work, ignore_errors=True)
    try:
        shutil.copytree(DEMO_DIR, work)
        (work / ".nojekyll").touch()
        # GitHub only runs workflows that exist in the branch that was pushed, so the
        # branch carries a copy of the deploy — same reason the shots branch does.
        workflow = ROOT / ".github" / "workflows" / "pages.yml"
        if workflow.is_file():
            (work / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
            shutil.copy2(workflow, work / ".github" / "workflows" / "pages.yml")
        for command in (
                ["git", "init", "-q", "-b", DEMO_BRANCH, "."],
                ["git", "add", "-A"],
                ["git", "-c", "user.name=mc-status", "-c", "user.email=mc-status@localhost",
                 "commit", "-q", "-m", "demo imagery"],
                ["git", "push", "--force", url, f"{DEMO_BRANCH}:{DEMO_BRANCH}"]):
            subprocess.run(command, cwd=work, check=True, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError, shutil.Error) as err:
        say(f"Couldn't push the {DEMO_BRANCH} branch: {err}")
        return
    finally:
        shutil.rmtree(work, ignore_errors=True)
    say(f"Pushed them to the {DEMO_BRANCH} branch. The deploy picks them up; nothing to commit.")


WINDOWS_TASK = "mc-status agent"
LAUNCHD_LABEL = "io.github.mc-status.agent"


def restart_agent() -> None:
    """Restart the agent, however this machine starts it.

    A running agent keeps executing the code it started with, so pulling changes
    does nothing until it is restarted — which is its own quiet class of bug: the
    page looks broken while every file on disk is correct.
    """
    try:
        if sys.platform == "win32":
            run(["schtasks", "/End", "/TN", WINDOWS_TASK], capture=True)  # not running is fine
            done = run(["schtasks", "/Run", "/TN", WINDOWS_TASK], capture=True)
        elif sys.platform == "darwin":
            done = run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], capture=True)
        else:
            done = run(["systemctl", "--user", "restart", SYSTEMD_UNIT], capture=True)
    except FileNotFoundError as err:
        say(f"Couldn't restart the agent: {err} isn't on PATH. Stop and start it by hand.")
        return
    if DRY_RUN:
        return
    if done.returncode == 0:
        say("Restarted the agent. It's now running the code that's on disk.")
        say(f"Check {AGENT / 'agent.log'} if a card still looks wrong — an out-of-date mod jar is logged there.")
    else:
        say("Couldn't restart the agent — it may not be set to start automatically.")
        say("Run `python setup.py autostart` to set that up, or start agent.py by hand.")
        if (done.stderr or done.stdout or "").strip():
            say((done.stderr or done.stdout).strip().splitlines()[0])


def game_folders() -> list[Path]:
    """Every game folder the agent would read from: the configured ones, and the
    instances of other launchers that exist on this machine."""
    sys.path.insert(0, str(AGENT))
    from common import candidate_game_dirs, game_dir  # the agent's own idea of where the game is
    config = load_config()
    folders = [game_dir(config)]
    for folder in candidate_game_dirs(config):
        if folder.is_dir() and folder not in folders:
            folders.append(folder)
    return folders


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def instance_info(folder: Path) -> tuple[str | None, str | None]:
    """An instance's Minecraft version and mod loader, as far as its launcher
    wrote them down where they can be read. (None, None) when it didn't."""
    # Prism (and MultiMC): mmc-pack.json beside the game folder
    pack = _read_json(folder.parent / "mmc-pack.json")
    if isinstance(pack, dict):
        version = loader = None
        for part in pack.get("components") or []:
            uid = str(part.get("uid", "")) if isinstance(part, dict) else ""
            if uid == "net.minecraft":
                version = part.get("version")
            elif uid in PRISM_LOADERS:
                loader = PRISM_LOADERS[uid]
        return version, loader or "no mod loader"
    # CurseForge
    curse = _read_json(folder / "minecraftinstance.json")
    if isinstance(curse, dict):
        loader = (curse.get("baseModLoader") or {}).get("name") if isinstance(curse.get("baseModLoader"), dict) else None
        return curse.get("gameVersion"), _loader_name(loader)
    # the FTB App
    ftb = _read_json(folder / "instance.json")
    if isinstance(ftb, dict) and ("mcVersion" in ftb or "modLoader" in ftb):
        return ftb.get("mcVersion"), _loader_name(ftb.get("modLoader"))
    # the Modrinth App, while it kept a file per profile
    modrinth = _read_json(folder / "profile.json")
    if isinstance(modrinth, dict) and isinstance(modrinth.get("metadata"), dict):
        return modrinth["metadata"].get("game_version"), _loader_name(modrinth["metadata"].get("loader"))
    return None, None


PRISM_LOADERS = {
    "net.fabricmc.fabric-loader": "Fabric", "net.minecraftforge": "Forge",
    "net.neoforged": "NeoForge", "org.quiltmc.quilt-loader": "Quilt",
}


def _loader_name(raw) -> str | None:
    """"forge-47.2.0", "1.20.1-neoforge-…", "fabric": the loader in there."""
    text = str(raw or "").lower()
    for key, name in (("neoforge", "NeoForge"), ("forge", "Forge"), ("fabric", "Fabric"), ("quilt", "Quilt")):
        if key in text:
            return name
    return None


def mod_game_version(jar: Path) -> str | None:
    """The Minecraft version a mod jar asks for, "26.4" out of "~26.4"."""
    import zipfile
    try:
        with zipfile.ZipFile(jar) as archive:
            wanted = json.loads(archive.read("fabric.mod.json")).get("depends", {}).get("minecraft")
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None
    match = re.search(r"\d+(?:\.\d+)*", wanted) if isinstance(wanted, str) else None
    return match.group(0) if match else None


def mod_fits(folder: Path, wanted: str | None) -> bool | None:
    """Whether the mod can load in this instance: Fabric, on the Minecraft version
    the jar was built for. None when the launcher left nothing to tell by."""
    version, loader = instance_info(folder)
    if loader is not None and loader != "Fabric":
        return False
    if version and wanted:
        return version == wanted or str(version).startswith(wanted + ".")
    return None


def choose_mod_folders(folders: list[Path], wanted: str | None) -> list[Path]:
    """Which game folders get the jar. Every instance has a mods folder of its
    own, so the jar is copied into each one it should load in. Asked again on an
    update, the ones that already have it are the default."""
    if len(folders) == 1:
        return folders
    fits = {folder: mod_fits(folder, wanted) for folder in folders}
    installed = {folder: sorted(path.name for path in (folder / "mods").glob("mc-status-*.jar")) for folder in folders}
    default = [folder for folder in folders if installed[folder] and fits[folder] is not False]
    if not default:
        usable = [folder for folder in folders if folder.is_dir() and fits[folder] is not False]
        default = usable[:1] or folders[:1]

    say("The mod goes into the mods folder of every instance you want on the page. Found:")
    for number, folder in enumerate(folders, 1):
        version, loader = instance_info(folder)
        notes = [" ".join(filter(None, ("Minecraft " + str(version) if version else None, loader)))]
        if not folder.is_dir():
            notes.append("doesn't exist yet")
        if installed[folder]:
            notes.append("has " + ", ".join(installed[folder]))
        if fits[folder] is False:
            notes.append(f"the mod won't load here: it needs Fabric on Minecraft {wanted or 'its own version'}")
        notes = [note for note in notes if note]
        say(f"  {number}. {folder}" + (f"  ({'; '.join(notes)})" if notes else ""))
    numbers = ",".join(str(folders.index(folder) + 1) for folder in default)
    answer = ask("Which ones? Numbers separated by commas, or `all`", numbers).strip().lower()
    if answer == "all":
        return [folder for folder in folders if fits[folder] is not False]
    chosen = []
    for part in re.split(r"[,\s]+", answer):
        if part.isdigit() and 1 <= int(part) <= len(folders) and folders[int(part) - 1] not in chosen:
            chosen.append(folders[int(part) - 1])
    return chosen or default


def install_mod_jar(jar: Path, name: str, folders: list[Path]) -> None:
    for folder in folders:
        mods = folder / "mods"
        mods.mkdir(parents=True, exist_ok=True)
        for old in mods.glob("mc-status-*.jar"):
            if old.name != name:
                say(f"Replacing {old.name} in {mods} (close Minecraft first if it's running)")
            old.unlink()
        shutil.copyfile(jar, mods / name)
        say(f"Saved {mods / name}")


def download_mod(slug: str) -> None:
    """The newest mc-status jar from this repo's GitHub Releases, into every
    instance that should have it."""
    with urllib.request.urlopen(f"https://api.github.com/repos/{slug}/releases/latest", timeout=20) as response:
        release = json.load(response)
    jars = [asset for asset in release.get("assets", []) if asset["name"].endswith(".jar")]
    if not jars:
        say(f"The latest release ({release.get('tag_name')}) has no jar attached yet.")
        return
    jar = jars[0]
    if not confirm(f"Download {jar['name']} ({jar['size'] // 1024} kB) from github.com/{slug}?"):
        return
    if DRY_RUN:
        say("  (dry run) skipped the download")
        return
    with tempfile.TemporaryDirectory() as work:
        fetched = Path(work) / jar["name"]
        urllib.request.urlretrieve(jar["browser_download_url"], fetched)
        wanted = mod_game_version(fetched)
        install_mod_jar(fetched, jar["name"], choose_mod_folders(game_folders(), wanted))
    say(f"Needs Minecraft {wanted or 'of the matching version'} with Fabric Loader and Fabric API in each of them.")
    say("After a new release, `python setup.py mod` brings every instance that has the jar up to date.")


# ---------------------------------------------------------------- commands

def new_token(api_url: str, push_to_github: bool = True) -> None:
    token = secrets.token_hex(32)
    worker_secret("PUSH_TOKEN", token)
    set_config_value("worker", "token", token)
    if push_to_github and github_secret("PUSH_TOKEN", token):
        say("Also stored PUSH_TOKEN as a GitHub secret, for the Deploy Worker workflow.")
    say("Wrote the token into agent/config.toml.")
    say("The Worker accepted it." if check_worker(api_url, token) else
        "The Worker didn't accept it yet; secrets can take a minute. Check with: python agent/agent.py --once")


def new_invite(site_url: str, push_to_github: bool = True) -> None:
    key = secrets.token_urlsafe(18)
    worker_secret("VIEW_KEY", key)
    if push_to_github and github_secret("VIEW_KEY", key):
        say("Also stored VIEW_KEY as a GitHub secret, for the Deploy Worker workflow.")
    link = f"{site_url.rstrip('/')}/#key={key}"
    say("\nInvite link. Share it only with people who may watch; running `setup.py invite` again replaces it:")
    say(f"  {link}")


def new_server(api_url: str, site_url: str, server_name: str | None = None) -> None:
    """The optional server tool: its four Worker secrets, and the mod's config file for the server."""
    if not api_url:
        raise SystemExit("No Worker URL: run the guided setup first, or pass --worker-url")
    say("This creates new server tool keys. Running it again replaces them: the server needs the new")
    say("config file, and every admin and player link stops working.")
    if not confirm("Continue?"):
        return
    name = server_name or ask("Server name shown on the admin page", "Minecraft server")
    push_token = secrets.token_hex(32)
    for secret, value in (("SERVER_PUSH_TOKEN", push_token),
                          ("ADMIN_KEY", secrets.token_urlsafe(24)),
                          ("CONTROL_KEY", secrets.token_urlsafe(32)),
                          ("PLAYER_LINK_SECRET", secrets.token_urlsafe(32))):
        worker_secret(secret, value)
        if github_secret(secret, value):
            say(f"Also stored {secret} as a GitHub secret, for the Deploy Worker workflow.")
    page = f"{site_url.rstrip('/')}/server.html" if site_url else ""
    target = ROOT / "server" / "mc-status-server.properties"
    if DRY_RUN:
        say(f"  (dry run) would write {target.relative_to(ROOT)} for {page or 'the server page'}")
        return
    target.parent.mkdir(exist_ok=True)
    target.write_text(
        "# mc-status server tool. Copy into the server's config/ folder. Contains a secret: don't share it.\n"
        f"worker_url={api_url}\n"
        f"push_token={push_token}\n"
        f"site_url={page}\n"
        f"server_name={name}\n"
        "interval_seconds=30\n"
        "share_item_names=false\n"
        "# A player's view of the world on the admin page: off, control (only the\n"
        "# control key) or admin (every admin key). Only players who have the mod and\n"
        "# turned share_screen_with_server on ever send one; vanilla clients never can.\n"
        "player_screens=off\n"
        "player_screen_interval_seconds=30\n"
        "player_screen_width=480\n",
        encoding="utf-8")
    say(f"\nWrote {target.relative_to(ROOT)} (gitignored).")
    say("On the server (Fabric Loader + Fabric API, Minecraft matching the mod):")
    say("  1. put the mc-status jar in mods/")
    say(f"  2. copy {target.name} into config/")
    say("  3. start it, then in game as an op: /mcstatus admin (view) or /mcstatus control (actions, op level 4)")
    if not page:
        say("No site URL in agent/config.toml: fill in site_url yourself (<your site>/server.html).")


def guided(args) -> None:
    say(__doc__.split("\n\n")[0])
    if sys.version_info < (3, 11):
        raise SystemExit("Python 3.11 or newer is needed")
    config = load_config()
    slug = repo_slug()
    # Decide this before step 1 writes anything: from here on the config looks configured
    # whether or not it did when you started.
    returning = configured(config)
    if returning:
        say("\nThis is the full setup and it re-runs all seven steps. For one thing on its own:")
        for command, what in (
                ("invite", "a new invite link — replaces the one you've shared"),
                ("token", "a new push token for the agent"),
                ("deploy", "redeploy the Worker from this machine"),
                ("restart", "restart the agent so it picks up pulled changes"),
                ("demo-assets", "fill site/demo/ from your frame archive, for ?demo"),
                ("server", "keys for the optional server tool")):
            say(f"  python setup.py {command:<12} {what}")

    step("1/7  Your site")
    owner, _, repo = (slug or "your-name/mc-status").partition("/")
    default_site = config.get("site", {}).get("url")
    if placeholder(default_site):
        default_site = f"https://{owner.lower()}.github.io/{repo}/"
    site_url = args.site_url or ask("Status page URL (GitHub Pages address, or your own domain)", default_site)
    # Default to the name already in use. It used to default to the repo owner, so
    # running setup again and pressing Enter quietly renamed the page.
    site_name = args.site_name or ask("Name shown on the page",
                                      config.get("site", {}).get("name") or owner)
    set_config_value("site", "url", site_url)
    set_config_value("site", "name", site_name)

    step("2/7  The Worker")
    api_url = config.get("worker", {}).get("url", "")
    say("It runs on Cloudflare's free plan: either at mc-status.<your-account>.workers.dev, or at a")
    say("subdomain of a domain whose DNS is on Cloudflare (e.g. status-api.example.com).")
    answer = args.worker_url or ask("Worker URL (leave empty for workers.dev)", "" if placeholder(api_url) else api_url)
    api_url = answer.rstrip("/")
    if api_url and not api_url.startswith("http"):
        api_url = f"https://{api_url}"
    if (shutil.which("npx") or DRY_RUN) and confirm("Deploy the Worker from this machine now? (opens a browser to log in to Cloudflare)"):
        reported = deploy_worker(api_url)
        if not api_url and reported:
            api_url = reported
    elif not api_url:
        say("Deploy it once (python setup.py deploy, or the Deploy Worker workflow) and run setup again with its URL.")
    if api_url:
        set_config_value("worker", "url", api_url)

    step("3/7  Secrets")
    config = load_config()
    token = config.get("worker", {}).get("token")
    if api_url and (placeholder(token) or args.rotate or not check_worker(api_url, token)):
        new_token(api_url)
    elif api_url:
        say("The push token in agent/config.toml already works; keeping it (use --rotate to replace it).")
    # Saying yes here throws away the key every existing link uses. On a first run
    # there is nothing to lose; on a re-run the safe answer is the default one.
    invite_needed = api_url and (args.rotate or confirm(
        "Replace the invite key? Every link you have already shared stops working"
        if returning else "Create an invite key and link now?", default=not returning))

    step("4/7  GitHub")
    if slug:
        say(f"Repository: github.com/{slug}")
    pages = f"https://github.com/{slug}/settings" if slug else "your repository's settings"
    variables = {"MCS_API_URL": api_url, "MCS_SITE_NAME": site_name}
    if all(github_variable(name, value) for name, value in variables.items() if value):
        say("Set the MCS_API_URL and MCS_SITE_NAME repository variables.")
    else:
        say("Set these under Settings -> Secrets and variables -> Actions -> Variables:")
        for name, value in variables.items():
            say(f"  {name} = {value or '(the Worker URL, once deployed)'}")
    say(f"Then, in {pages}:")
    say("  Pages -> Source: GitHub Actions")
    # Every branch that publishes content into the site deploys from itself, and the
    # environment refuses a deployment from a branch that isn't on this list. Leaving
    # one off fails the run before a single step, which reads like a broken workflow.
    say("  Environments -> github-pages -> Deployment branches: add `map`, `shots` and `demo`")
    say("    (logout maps, the frame archive, and the ?demo imagery)")
    say("Optional, to deploy the Worker from GitHub: add the secrets CLOUDFLARE_API_TOKEN")
    say("(template \"Edit Cloudflare Workers\") and CLOUDFLARE_ACCOUNT_ID.")

    step("5/7  The agent")
    if confirm("Install the agent's Python packages into agent/.venv?"):
        install_agent_requirements()
    if confirm("Start the agent automatically when you log in?"):
        install_autostart()

    step("6/7  The mod")
    say("Needs Minecraft with Fabric Loader and Fabric API. The mc-status jar comes from this")
    say("repository's Releases (the Release workflow builds it when you push a tag like v1.0.4).")
    if slug and not DRY_RUN and confirm("Look for the latest release now?"):
        try:
            download_mod(slug)
        except OSError as err:
            say(f"Couldn't fetch the release: {err}")

    step("7/7  Invite")
    if invite_needed:
        new_invite(site_url)
    else:
        say("Create one any time with: python setup.py invite")
    say("\nDone. Push to main to deploy the page.")


def main() -> int:
    global DRY_RUN, ASSUME_YES, NO_TRAY
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="guided",
                        choices=["guided", "invite", "token", "deploy", "worker-config", "autostart", "restart", "mod", "server", "demo-assets"])
    parser.add_argument("--site-url")
    parser.add_argument("--site-name")
    parser.add_argument("--server-name", help="for `server`: the name shown on the admin page")
    parser.add_argument("--worker-url")
    parser.add_argument("--rotate", action="store_true", help="replace the push token and invite key")
    parser.add_argument("--yes", action="store_true", help="accept every default (for scripts)")
    parser.add_argument("--dry-run", action="store_true", help="write local files only; run nothing, contact nothing")
    parser.add_argument("--no-tray", action="store_true", help="start the agent without its tray icon")
    args = parser.parse_args()
    DRY_RUN, ASSUME_YES, NO_TRAY = args.dry_run, args.yes, args.no_tray

    api_url = (args.worker_url or os.environ.get("MCS_API_URL") or load_config().get("worker", {}).get("url", "")).rstrip("/")
    if args.command == "guided":
        guided(args)
    elif args.command == "worker-config":
        say(f"wrote {write_worker_config(api_url).relative_to(ROOT)}"
            + (f" with the route {worker_domain(api_url)}" if worker_domain(api_url) else " (workers.dev, no route)"))
    elif args.command == "deploy":
        deploy_worker(api_url)
    elif args.command == "token":
        new_token(api_url)
    elif args.command == "invite":
        new_invite(args.site_url or load_config().get("site", {}).get("url", ""))
    elif args.command == "autostart":
        install_autostart()
    elif args.command == "restart":
        restart_agent()
    elif args.command == "mod":
        slug = repo_slug()
        if not slug:
            say("Couldn't tell which GitHub repository this is (no `origin` remote on github.com).")
            return 1
        try:
            download_mod(slug)
        except OSError as err:
            say(f"Couldn't fetch the release: {err}")
            return 1
    elif args.command == "demo-assets":
        build_demo_assets()
    elif args.command == "server":
        new_server(api_url, args.site_url or load_config().get("site", {}).get("url", ""), args.server_name)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except MissingProgram as err:
        for line in missing_program_help(str(err)):
            say(line)
        sys.exit(1)
