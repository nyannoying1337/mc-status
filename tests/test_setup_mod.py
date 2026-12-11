"""setup.py's mod install: which instances get the jar, and what it does there.

No launcher is needed: each one's instance is a folder with the one file setup
reads from it.
"""
import json, sys, tempfile, zipfile
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "agent"))
import common, setup  # noqa: E402

tmp = Path(tempfile.mkdtemp())
launchers = tmp / "launchers"
vanilla = tmp / ".minecraft"
prism_fabric = launchers / "PrismLauncher" / "instances" / "Performance" / "minecraft"
prism_old = launchers / "PrismLauncher" / "instances" / "Old pack" / "minecraft"
curse = launchers / "curseforge" / "minecraft" / "Instances" / "All the Mods"
ftb = launchers / ".ftba" / "instances" / "3f2a"
unknown = launchers / "ModrinthApp" / "profiles" / "Mystery"
for folder in (prism_fabric, prism_old, curse, ftb, unknown):
    folder.mkdir(parents=True)

def prism_pack(folder, version, loader_uid):
    parts = [{"uid": "net.minecraft", "version": version}]
    if loader_uid:
        parts.append({"uid": loader_uid, "version": "1"})
    (folder.parent / "mmc-pack.json").write_text(json.dumps({"components": parts, "formatVersion": 1}))

prism_pack(prism_fabric, "26.4", "net.fabricmc.fabric-loader")
prism_pack(prism_old, "26.2", "net.fabricmc.fabric-loader")
(curse / "minecraftinstance.json").write_text(json.dumps({"gameVersion": "1.20.1", "baseModLoader": {"name": "forge-47.2.0"}}))
(ftb / "instance.json").write_text(json.dumps({"mcVersion": "1.21.1", "modLoader": "1.21.1-neoforge-21.1.90"}))

# ---- what an instance is
assert setup.instance_info(prism_fabric) == ("26.4", "Fabric")
assert setup.instance_info(curse) == ("1.20.1", "Forge")
assert setup.instance_info(ftb) == ("1.21.1", "NeoForge")          # not "Forge": the longer name is looked for first
assert setup.instance_info(unknown) == (None, None)
(tmp / "x").mkdir()
prism_pack(tmp / "x" / "minecraft", "26.4", None)
assert setup.instance_info(tmp / "x" / "minecraft") == ("26.4", "no mod loader")

# ---- what the jar asks for
jar = tmp / "mc-status-9.9.9.jar"
with zipfile.ZipFile(jar, "w") as archive:
    archive.writestr("fabric.mod.json", json.dumps({"depends": {"minecraft": "~26.4"}}))
assert setup.mod_game_version(jar) == "26.4"
assert setup.mod_game_version(tmp / "missing.jar") is None

assert setup.mod_fits(prism_fabric, "26.4") is True
assert setup.mod_fits(prism_old, "26.4") is False                  # right loader, other game version
assert setup.mod_fits(curse, "26.4") is False and setup.mod_fits(ftb, "26.4") is False
assert setup.mod_fits(tmp / "x" / "minecraft", "26.4") is False    # vanilla instance: nothing loads mods
assert setup.mod_fits(unknown, "26.4") is None                     # can't tell: offered, not ruled out
prism_pack(prism_fabric, "26.4.1", "net.fabricmc.fabric-loader")
assert setup.mod_fits(prism_fabric, "26.4") is True                # a patch release of the same version
prism_pack(prism_fabric, "26.41", "net.fabricmc.fabric-loader")
assert setup.mod_fits(prism_fabric, "26.4") is False
prism_pack(prism_fabric, "26.4", "net.fabricmc.fabric-loader")

# ---- the agent finds all of them, the FTB App's included
common._data_dirs = lambda: [launchers]
setup.load_config = lambda: {"source": {"game_dir": str(vanilla)}}
folders = setup.game_folders()
assert folders[0] == vanilla and {prism_fabric, prism_old, curse, ftb, unknown} <= set(folders)

# ---- which ones get the jar
asked = []
def answer(reply):
    def ask(question, default=""):
        asked.append(default)
        return reply if reply is not None else default
    setup.ask = ask
said = []
setup.say = lambda text="": said.append(text)

answer(None)  # first install, nothing anywhere: the first folder that can load it
assert setup.choose_mod_folders(folders, "26.4") == [prism_fabric], "the launcher's folder doesn't exist; Prism's fits"
assert any("won't load here" in line and "All the Mods" in line for line in said)
assert any("doesn't exist yet" in line for line in said)

answer("all")  # everything that isn't known to be unable to load it
assert setup.choose_mod_folders(folders, "26.4") == [vanilla, prism_fabric, unknown]

index = {folder: str(folders.index(folder) + 1) for folder in folders}
answer(f"{index[prism_fabric]}, {index[unknown]} {index[unknown]} 99 nonsense")
assert setup.choose_mod_folders(folders, "26.4") == [prism_fabric, unknown]
answer(index[curse])  # asked for by number: the warning was shown, the choice is theirs
assert setup.choose_mod_folders(folders, "26.4") == [curse]
assert setup.choose_mod_folders([vanilla], "26.4") == [vanilla]    # one folder: nothing to ask

# ---- installing, and updating
(prism_fabric / "mods").mkdir()
(prism_fabric / "mods" / "mc-status-1.5.0.jar").write_text("old")
(prism_fabric / "mods" / "sodium.jar").write_text("someone else's")
setup.install_mod_jar(jar, jar.name, [prism_fabric, unknown])
assert sorted(path.name for path in (prism_fabric / "mods").iterdir()) == ["mc-status-9.9.9.jar", "sodium.jar"]
assert (unknown / "mods" / "mc-status-9.9.9.jar").read_bytes() == jar.read_bytes()

(curse / "mods").mkdir()
(curse / "mods" / "mc-status-1.0.0.jar").write_text("put there by hand")
asked.clear()
answer(None)  # an update: the default is every instance that has the jar and can load it
assert setup.choose_mod_folders(folders, "26.4") == [prism_fabric, unknown]
assert asked[-1] == f"{index[prism_fabric]},{index[unknown]}"

# ---- a program setup needs is missing: a sentence, not a traceback
import shutil, subprocess  # noqa: E402
real_which, shutil.which = shutil.which, lambda name: None
try:
    setup.run(["npx", "wrangler"])
    raise AssertionError("run() should refuse a program that isn't there")
except setup.MissingProgram as err:
    lines = setup.missing_program_help(str(err))
    assert "Node.js" in lines[0] and "nodejs.org" in " ".join(lines) and "run the same command again" in lines[-1]
shutil.which = lambda name: "/usr/bin/apt" if name == "apt" else None
assert "  sudo apt install nodejs npm" in setup.missing_program_help("npx")
assert setup.missing_program_help("gh") == ["`gh` isn't installed or isn't on PATH. Install it and run the same command again."]
shutil.which = real_which
done = subprocess.run([sys.executable, str(HERE.parent / "setup.py"), "invite", "--site-url", "https://example.org"],
                      capture_output=True, text=True, env={"PATH": "/nonexistent", "HOME": str(tmp)})
assert done.returncode == 1 and "Traceback" not in done.stderr and "Node.js" in done.stdout, done.stdout + done.stderr

# ---- storing a Worker secret when wrangler won't read it from a pipe
calls, seen = [], {}
def fake_run(outcomes):
    def run(command, *, cwd=None, input_text=None, capture=False):
        calls.append(command[3:5])
        if command[3:5] == ["secret", "bulk"]:
            seen["file"] = Path(command[5])
            seen["content"] = json.loads(seen["file"].read_text())
            seen["mode"] = seen["file"].stat().st_mode & 0o777
        return subprocess.CompletedProcess(command, outcomes.pop(0), "", "not logged in")
    return run
setup.write_worker_config = lambda url: Path("wrangler.generated.toml")

setup.run = fake_run([0])
setup.worker_secret("VIEW_KEY", "s3cret")
assert calls == [["secret", "put"]]                                 # the pipe worked: nothing else is tried

calls.clear()
setup.run = fake_run([1, 0])
setup.worker_secret("VIEW_KEY", "s3cret")
assert calls == [["secret", "put"], ["secret", "bulk"]]
assert seen["content"] == {"VIEW_KEY": "s3cret"} and not seen["file"].exists(), "the file is gone afterwards"
assert sys.platform == "win32" or seen["mode"] == 0o600

calls.clear()
said.clear()
setup.run = fake_run([1, 1])
setup.copy_to_clipboard = lambda text: False
try:
    setup.worker_secret("VIEW_KEY", "s3cret")
    raise AssertionError("should have given up")
except SystemExit as err:
    assert "wrangler@4 login" in str(err) and "s3cret" not in str(err)
assert not seen["file"].exists() and any("not logged in" in line for line in said)
assert not any("s3cret" in line for line in said), "the secret is never printed"
print("ALL SETUP MOD TESTS PASSED")
