"""Config access, paths and privacy rules shared by the agent's modules."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

log = logging.getLogger("agent")

# The agent runs without a console of its own: a scheduled task on pythonw.exe,
# launchd, systemd. Windows gives every console program started from such a
# process a console of its own, so git and java each threw up a terminal on the
# desktop — a handful of them at once every time a session ended. CREATE_NO_WINDOW
# keeps them where they belong, in the log. Every subprocess the agent starts goes
# through run_hidden or popen_hidden; map/render.py carries its own copy, because
# it runs standalone and imports nothing from here.
NO_WINDOW = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}

# Minecraft usernames. Anything else is refused before it can be spliced into
# an RCON command.
PLAYER_NAME = re.compile(r"^[A-Za-z0-9_]{3,16}$")


def run_hidden(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run, with no console window on Windows."""
    return subprocess.run(command, **NO_WINDOW, **kwargs)


def popen_hidden(command: list[str], **kwargs) -> subprocess.Popen:
    """subprocess.Popen, with no console window on Windows."""
    return subprocess.Popen(command, **NO_WINDOW, **kwargs)


def load_config(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def source_type(config: dict) -> str:
    """"mod" reads the Fabric mod's files (singleplayer); "rcon" asks a server."""
    return config.get("source", {}).get("type", "mod")


def expand(raw: str) -> Path:
    return Path(os.path.expandvars(raw)).expanduser()


def default_game_dir() -> str:
    if sys.platform == "win32":
        return "%APPDATA%/.minecraft"
    if sys.platform == "darwin":
        return "~/Library/Application Support/minecraft"
    return "~/.minecraft"


def configured_game_dirs(config: dict) -> list[Path]:
    """source.game_dir: one folder, or a list of them. Never empty: an empty
    list or string means the launcher's own folder, like leaving it out."""
    raw = config.get("source", {}).get("game_dir")
    entries = [entry for entry in (raw if isinstance(raw, list) else [raw]) if entry]
    return [expand(str(entry)) for entry in entries or [default_game_dir()]]


def game_dir(config: dict) -> Path:
    """The first configured game folder: where setup puts the mod jar."""
    return configured_game_dirs(config)[0]


def _data_dirs() -> list[Path]:
    """Where launchers keep their data on this platform."""
    home = Path.home()
    if sys.platform == "win32":
        return [expand("%APPDATA%"), expand("%LOCALAPPDATA%"), home]
    if sys.platform == "darwin":
        support = home / "Library" / "Application Support"
        dirs = [support, home]
        # CurseForge keeps its instances in Documents, which macOS guards: looking
        # in there makes it ask whether Python may, or refuse without asking. Only
        # worth it for someone who has CurseForge.
        if (support / "CurseForge").is_dir() or Path("/Applications/CurseForge.app").exists():
            dirs.append(home / "Documents")
        return dirs
    return [Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share"), home, home / "Documents",
            home / ".var" / "app" / "org.prismlauncher.PrismLauncher" / "data",
            home / ".var" / "app" / "com.modrinth.ModrinthApp" / "data"]


# Launchers other than Mojang's give every instance a game folder of its own,
# and the mod writes into whichever one is running. Relative to _data_dirs().
INSTANCE_PATTERNS = (
    "PrismLauncher/instances/*/minecraft",
    "PrismLauncher/instances/*/.minecraft",
    "ModrinthApp/profiles/*",
    "com.modrinth.theseus/profiles/*",
    "curseforge/minecraft/Instances/*",
    "gdlauncher_next/instances/*",
    "gdlauncher_carbon/data/instances/*/instance",
    ".ftba/instances/*",
)


def _prism_instance_dirs(base: Path) -> list[Path]:
    """Prism lets you keep the instances somewhere else; its settings say where."""
    root = base / "PrismLauncher"
    try:
        lines = (root / "prismlauncher.cfg").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "InstanceDir" and value.strip():
            folder = root / expand(value.strip().strip('"'))  # an absolute path replaces root
            return sorted(folder.glob("*/minecraft")) + sorted(folder.glob("*/.minecraft"))
    return []


# An instance that wrote its state this recently is still running. The mod
# rewrites state.json at least every 5 s.
INSTANCE_LIVE_SECONDS = 30

_active_mod_dir: Path | None = None
_pinned_mod_dir: Path | None = None


def candidate_game_dirs(config: dict) -> list[Path]:
    dirs = configured_game_dirs(config)
    if config.get("source", {}).get("find_instances", True):
        for base in _data_dirs():
            for pattern in INSTANCE_PATTERNS:
                try:
                    dirs.extend(sorted(base.glob(pattern)))
                except OSError:
                    continue
            try:
                dirs.extend(_prism_instance_dirs(base))
            except OSError:
                continue
    return list(dict.fromkeys(dirs))


# state.json's (mtime, size) -> when the game wrote it, so a file is only
# opened again after it changed.
_played_at_cache: dict[Path, tuple[tuple[float, int], float]] = {}


def _played_at(path: Path) -> float:
    """When the game last wrote this state.json. The file's own time alone says
    too little: copying an instance or restoring a backup makes an old state look
    new, so the time the mod wrote inside it counts as well. OSError without one."""
    stat = path.stat()
    key = (stat.st_mtime, stat.st_size)
    cached = _played_at_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    played_at = stat.st_mtime
    try:
        written_at = json.loads(path.read_text(encoding="utf-8")).get("written_at")
    except (OSError, ValueError, AttributeError):
        return played_at  # caught mid-swap, or not the mod's: the file's time, and look again next time
    if isinstance(written_at, (int, float)) and not isinstance(written_at, bool):
        played_at = min(played_at, written_at / 1000)
    _played_at_cache[path] = (key, played_at)
    return played_at


def _find_mod_dir(config: dict) -> Path:
    global _active_mod_dir
    written = {}
    for folder in candidate_game_dirs(config):
        try:
            written[folder / "mc-status"] = _played_at(folder / "mc-status" / "state.json")
        except OSError:
            continue
    newest = max(written, key=written.get) if written else None
    # Two instances open at once both keep writing. Stay with the one already
    # being read while it is alive, instead of swapping on every write.
    if _active_mod_dir in written and time.time() - written[_active_mod_dir] < INSTANCE_LIVE_SECONDS:
        newest = _active_mod_dir
    chosen = newest or game_dir(config) / "mc-status"
    if chosen != _active_mod_dir:
        if _active_mod_dir is not None or newest is not None:
            log.info("reading the mod's files from %s", chosen)
        _active_mod_dir = chosen
    return chosen


def mod_dir(config: dict) -> Path:
    """The mc-status folder of the instance played most recently: the one whose
    state.json was written last. The first configured game folder if none has one."""
    return _pinned_mod_dir or _find_mod_dir(config)


@contextlib.contextmanager
def one_instance(config: dict):
    """Choose the instance once for everything inside: a pass that reads the state,
    the frame and the panorama must take all of them from the same game."""
    global _pinned_mod_dir
    if _pinned_mod_dir is not None:
        yield
        return
    _pinned_mod_dir = _find_mod_dir(config)
    try:
        yield
    finally:
        _pinned_mod_dir = None


def hide_coordinates(config: dict) -> bool:
    return bool(config.get("privacy", {}).get("hide_coordinates", False))


def share_server_world(config: dict) -> bool:
    """Publish where you are, and frames of what you see, while on someone
    else's server. Off by default: coordinates on a shared world are a route to
    your base, and a frame can hold other players' builds and nametags."""
    return bool(config.get("privacy", {}).get("share_server_world", False))


def apply_privacy(config: dict, player: dict) -> dict:
    """privacy.hide_coordinates: no position, facing or death spot anywhere."""
    if hide_coordinates(config):
        if "position" in player:
            player["position"] = None
        player.pop("rotation", None)
        player.pop("last_death", None)
    return player


def write_json_atomic(path: Path, data) -> None:
    """Write beside the target and swap it in, so readers never see half a file."""
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def worker_endpoint(config: dict) -> str:
    return config["worker"]["url"].rstrip("/")


def auth_header(config: dict) -> dict:
    return {"Authorization": f"Bearer {config['worker']['token']}"}
