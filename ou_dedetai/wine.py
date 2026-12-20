import codecs
import functools
import re
import tarfile
from dataclasses import dataclass
import logging
import os
import shutil
import subprocess
from pathlib import Path
from packaging.version import Version
import tempfile
from typing import IO, Optional

from ou_dedetai import constants
from ou_dedetai.app import App

from ou_dedetai import network
from ou_dedetai import system
from ou_dedetai import utils


# Registry writes are safe to repeat. A rare Wine start-up crash (a new process jumping
# to a bad entry address before it has run anything; seen once on Bazzite with
# reg.exe, exit code 5) shouldn't stop an install, so these get one retry.
_IDEMPOTENT_TOOLS = ("reg", "regedit.exe")


def leftover_wine(prefix: str | None) -> list[int]:
    """PIDs of Wine processes still running in this prefix."""
    import psutil  # type: ignore[import-untyped]
    if not prefix:
        return []
    want = str(Path(prefix).resolve())
    pids = []
    for process in psutil.process_iter(["pid", "name"]):
        try:
            name = (process.info["name"] or "").lower()
            if not (name.startswith("wine") or name.endswith(".exe")):
                continue
            env_prefix = process.environ().get("WINEPREFIX")
            if env_prefix and str(Path(env_prefix).resolve()) == want:
                pids.append(process.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            pass
    return pids


def wineserver_kill(app: App):
    """Stops the prefix's wineserver and every Wine process in it, if one is running."""
    try:
        run_wine_during_install(app, app.conf.wineserver_binary, exe_args=["-k"])
    except subprocess.CalledProcessError:
        # Exit code 1: no wineserver was running in this prefix; nothing to stop.
        logging.debug("No wineserver running to kill.")


def wineserver_wait(app: App):
    """Waits until every Wine process in the prefix has exited.

    "wineserver -w" returns at once when no wineserver is running. Don't start one
    first (a bare "wineserver"): a server no process has connected to never shuts
    down by itself, so "-w" would then wait forever."""
    try:
        run_wine_during_install(app, app.conf.wineserver_binary, exe_args=["-w"])
    except subprocess.CalledProcessError as e:
        logging.debug(f"wineserver -w failed: {e}")


@dataclass
class WineRelease:
    major: int
    minor: int
    release: Optional[str]


def get_devel_or_stable(version: str) -> str:
    # Wine versioning states that x.0 is always stable branch, while x.y is devel.
    # Ref: https://gitlab.winehq.org/wine/wine/-/wikis/Wine-User's-Guide#wine-from-winehq
    if version.split('.')[1].startswith('0'):
        return 'stable'
    else:
        return 'devel'


def appimage_env(binary: str | Path, env: dict[str, str]) -> dict[str, str]:
    """A Wine AppImage that can't mount itself (no FUSE) runs by unpacking itself."""
    if str(binary).lower().endswith(".appimage") and system.appimage_needs_extract(str(binary)):
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    return env


def _wine_version_output(binary: str) -> str:
    env = appimage_env(binary, system.fix_ld_library_path(None))
    return subprocess.check_output([binary, "--version"], encoding='utf-8', env=env).strip()


@functools.lru_cache(maxsize=16)
def _cached_wine_version_output(binary: str, _mtime: float) -> str:
    return _wine_version_output(binary)


# FIXME: consider raising exceptions on error
def get_wine_release(binary: str) -> tuple[Optional[WineRelease], str]:
    try:
        # The window asks on every refresh; running an AppImage's --version means mounting it.
        # A build that's replaced in place gets a new mtime, so it's asked again.
        try:
            mtime = os.stat(binary).st_mtime
        except OSError:
            version_string = _wine_version_output(binary)
        else:
            version_string = _cached_wine_version_output(os.path.realpath(binary), mtime)
        logging.debug(f"Version string: {str(version_string)}")
        branch: Optional[str]
        try:
            wine_version, branch = version_string.split()  # release = (Staging)
            branch = branch.lstrip('(').rstrip(')').lower()  # remove parens
        except ValueError:
            # Neither "Devel" nor "Stable" release is noted in version output
            wine_version = version_string
            branch = get_devel_or_stable(wine_version)
        version = wine_version.lstrip('wine-')
        logging.debug(f"Wine branch of {binary}: {branch}")

        ver_major = int(version.split('.')[0].lstrip('wine-'))  # remove 'wine-'
        ver_minor_str = version.split('.')[1]
        # In the case the version is an rc like wine-10.0-rc5
        if '-' in ver_minor_str:
            ver_minor_str = ver_minor_str.split("-")[0]
        ver_minor = int(ver_minor_str)

        wine_release = WineRelease(ver_major, ver_minor, branch)
        logging.debug(f"Wine release of {binary}: {str(wine_release)}")
        if ver_major == 0:
            return None, "Couldn't determine wine version."
        else:
            return wine_release, "yes"

    except subprocess.CalledProcessError as e:
        return None, f"Error running command: {e}"

    except ValueError as e:
        return None, f"Error parsing version: {e}"

    except Exception as e:
        return None, f"Error: {e}"


# Our own Wine builds (FaithLife-Community/wine, "oinos") say so in `wine --version`,
# e.g. "wine-11.21 (oinos)". Every such build carries the fixes that make Logos's own
# application updates safe and possible under Wine:
#   - msi sets UPGRADINGPRODUCTCODE while an upgrade removes the old version, so Logos's
#     uninstall clean-up action doesn't delete the user's Data folder (Wine bug 49767);
#   - msi can treat custom actions named in HKCU\Software\Wine\MSI\IgnoreFailedActions
#     as "continue on error", so the MSIX registration Wine can't do doesn't roll the
#     update back.
OINOS_WINE_BRANCH = "oinos"
# Custom actions in Logos's installer that fail under Wine and are safe to skip.
LOGOS_IGNORED_MSI_ACTIONS = ["RegisterStubMsixPackage"]


def wine_supports_logos_updates(wine_release: Optional[WineRelease]) -> bool:
    """Whether Logos may update itself under this Wine (see OINOS_WINE_BRANCH)."""
    return wine_release is not None and wine_release.release == OINOS_WINE_BRANCH


def reg_add(app: App, wine_binary: str | Path, key: str, name: str, kind: str, data: str | list[str]) -> bool:
    """Set one registry value with Wine's reg.exe (waits for it); False if it couldn't run.

    A list is written as REG_MULTI_SZ: reg.exe splits its data on a literal `\\0`."""
    if isinstance(data, list):
        data = "\\0".join(data)
    process = run_wine_during_install(app, wine_binary, exe='reg',
                                      exe_args=['add', key, '/v', name, '/t', kind, '/d', data, '/f'])
    return process is not None


def allow_logos_updates(app: App, wine_binary: str):
    """Lets Logos's own updates finish under an oinos Wine build."""
    reg_add(app, wine_binary, f"HKCU\\{constants.REG_WINE_MSI}", 'IgnoreFailedActions', 'REG_MULTI_SZ',
            LOGOS_IGNORED_MSI_ACTIONS)
    use_ffmpeg_media(app, wine_binary)


def use_ffmpeg_media(app: App, wine_binary: str):
    """Video and audio through our builds' FFmpeg media source (oinos only).

    Otherwise Wine uses GStreamer, which needs the system's H.264/AAC plugins
    (gstreamer1.0-libav etc.), and Ou Dedetai doesn't install system packages, so on
    Kubuntu, for example, Logos's videos wouldn't play."""
    reg_add(app, wine_binary, f"HKCU\\{constants.REG_WINE_MEDIA_FOUNDATION}", 'DisableGstByteStreamHandler',
            'REG_DWORD', '1')


@dataclass
class WineRule:
    major: int
    proton: bool
    minor_bad: list[int]
    allowed_releases: list[str]
    devel_allowed: Optional[int] = None


def check_wine_rules(
    wine_release: Optional[WineRelease],
    release_version: Optional[str],
    faithlife_product_version: str
):
    # Does not check for Staging. Will not implement: expecting merging of
    # commits in time.
    logging.debug(f"Checking {wine_release} for {release_version}.")
    if faithlife_product_version == "10":
        if release_version is not None and Version(release_version) < Version("30.0.0.0"): 
            required_wine_minimum = [7, 18]
        else:
            required_wine_minimum = [9, 10]
    elif faithlife_product_version == "9":
        required_wine_minimum = [7, 0]
    else:
        raise ValueError(
            "Invalid target version, expecting 9 or 10 but got: "
            f"{faithlife_product_version} ({type(faithlife_product_version)})"
        )

    rules: list[WineRule] = [
        # Proton release tend to use the x.0 release, but can include changes found in devel/staging
        # exceptions to minimum
        WineRule(major=7, proton=True, minor_bad=[], allowed_releases=["staging"]),
        # devel permissible at this point
        WineRule(major=8, proton=False, minor_bad=[0], allowed_releases=["staging"], devel_allowed=16), 
        WineRule(major=9, proton=False, minor_bad=[], allowed_releases=["devel", "staging"]),  
        WineRule(major=10, proton=False, minor_bad=[], allowed_releases=["stable", "devel", "staging"]) 
    ]

    major_min, minor_min = required_wine_minimum
    if wine_release:
        major = wine_release.major
        minor = wine_release.minor
        release_type = wine_release.release
        result = True, "None"  # Whether the release is allowed; error message
        for rule in rules:
            if major == rule.major:
                # Verify release is allowed
                if release_type not in rule.allowed_releases:
                    if minor >= (rule.devel_allowed or float('inf')):
                        if release_type not in ["staging", "devel"]:
                            result = (
                                False,
                                (
                                    f"Wine release needs to be devel or staging. "
                                    f"Current release: {release_type}."
                                )
                            )
                            break
                    else:
                        result = (
                            False,
                            (
                                f"Wine release needs to be {rule.allowed_releases}. "
                                f"Current release: {release_type}."
                            )
                        )
                        break
                # Verify version is allowed
                if minor in rule.minor_bad:
                    result = False, f"Wine version {major}.{minor} will not work."
                    break
                if major < major_min:
                    result = (
                        False,
                        (
                            f"Wine version {major}.{minor} is "
                            f"below minimum required ({major_min}.{minor_min}).")
                    )
                    break
                elif major == major_min and minor < minor_min:
                    if not rule.proton:
                        result = (
                            False,
                            (
                                f"Wine version {major}.{minor} is "
                                f"below minimum required ({major_min}.{minor_min}).")
                        )
                        break
        logging.debug(f"Result: {result}")
        return result
    else:
        return True, "Default to trusting user override"


def check_wine_version_and_branch(release_version: Optional[str], test_binary,
                                  faithlife_product_version):
    if not os.path.exists(test_binary):
        reason = "Binary does not exist."
        return False, reason

    if not os.access(test_binary, os.X_OK):
        reason = "Binary is not executable."
        return False, reason

    wine_release, error_message = get_wine_release(test_binary)

    if wine_release is None:
        return False, error_message

    result, message = check_wine_rules(
        wine_release,
        release_version,
        faithlife_product_version
    )
    if not result:
        return result, message

    if wine_release.major > 9:
        pass

    return True, "None"


def prepare_prefix(app: App, wine64_binary: Optional[str] = None, init: bool = False) -> None:
    """Create (init) or update the prefix without Wine's pop-ups.

    Run with no display, so wineboot's "The Wine configuration is being updated" window
    can't appear; if that fails (some Wine builds need a display), run normally."""
    binary = wine64_binary or app.conf.wine64_binary
    command = [binary, "wineboot", "--init" if init else "--update"]
    # If Wine is already running here (Logos open), don't wait for it to exit.
    busy = bool(leftover_wine(app.conf.wine_prefix))
    env = get_wine_env(app, constants.NO_MONO_GECKO)
    headless = {k: v for k, v in env.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    headless["WINEDLLOVERRIDES"] = f"{headless.get('WINEDLLOVERRIDES', '')};{constants.NO_DISPLAY_DRIVERS}"
    for attempt in (headless, env):
        logging.debug(f"Running: {' '.join(command)} (headless: {attempt is headless})")
        try:
            result = subprocess.run(command, env=attempt, capture_output=True, text=True, errors="replace", timeout=900)
        except (OSError, subprocess.SubprocessError) as error:
            logging.warning(f"wineboot failed: {error}")
            continue
        logging.debug(f"wineboot exited {result.returncode}: {result.stderr[-2000:]}")
        # Let the prefix's processes (explorer started without a display) finish.
        if not busy:
            wineserver_wait(app)
        if result.returncode == 0:
            return
    if init:
        raise subprocess.CalledProcessError(1, command)


def update_prefix_for_new_wine(app: App) -> None:
    """After switching to another Wine build: an existing prefix is updated now, quietly.

    Left to Wine, the update happens when Logos next starts, with Wine's
    "configuration is being updated" window and its offer to install Wine Mono."""
    if (Path(app.conf.wine_prefix) / "system.reg").is_file():
        app.status("Updating the Wine prefix for this Wine build…")
        prepare_prefix(app)


def initializeWineBottle(wine64_binary: str, app: App):
    app.status("Initializing wine bottle…")
    logging.debug(f"{wine64_binary=}")
    prepare_prefix(app, wine64_binary, init=True)


# A .reg file section: "[key]" at the start of a line (key = everything up to "]"), then its
# body: every line up to the next "[" at the start of a line, or the end of the file.
_SECTION_RE = re.compile(r"^\[(?P<key>[^\]]+)\][^\n]*\n(?P<body>.*?)(?=^\[|\Z)", re.MULTILINE | re.DOTALL)
# One value line in a section body: "name"=value. The name may contain escaped characters
# (\" or \\); the value is the rest of the line, as Wine wrote it (e.g. dword:00000001).
_VALUE_RE = re.compile(r'^"(?P<name>(?:[^"\\]|\\.)*)"=(?P<value>.*)$', re.MULTILINE)


def parse_reg_file(path: Path) -> dict[str, dict[str, str]]:
    """Parse a Wine registry file into {lower-case key: {lower-case value name: raw value}}.

    Keys are as Wine writes them in the file (relative to the hive, single backslashes).
    The result is shared between callers, so don't change it."""
    # The window reads the registry on every refresh, and a Logos prefix's system.reg runs
    # to megabytes. Wine rewrites the whole file when it saves, so a changed file has a new
    # mtime or size and is parsed again.
    try:
        stat = path.stat()
    except OSError:
        return {}
    return _cached_reg_file(str(path.resolve()), stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=4)  # user.reg and system.reg, plus the copies they replace
def _cached_reg_file(path: str, _mtime_ns: int, _size: int) -> dict[str, dict[str, str]]:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    result: dict[str, dict[str, str]] = {}
    for section in _SECTION_RE.finditer(text):
        key = section.group("key").replace("\\\\", "\\").lower()
        values = result.setdefault(key, {})
        for match in _VALUE_RE.finditer(section.group("body")):
            name = match.group("name").replace("\\\\", "\\").lower()
            values[name] = match.group("value")
    return result


def read_registry(app: App, hive: str = "user") -> dict[str, dict[str, str]]:
    """The prefix's user.reg (or system.reg) read straight from the file: no Wine process
    is started, so it's quick and safe while Logos is running."""
    return parse_reg_file(Path(app.conf.wine_prefix) / f"{hive}.reg")


def reg_string(raw: Optional[str]) -> Optional[str]:
    """A REG_SZ value as parse_reg_file returns it ('"gl"') without its quotes; None if absent."""
    if raw is None or not (raw.startswith('"') and raw.endswith('"')):
        return None
    return raw[1:-1].replace("\\\\", "\\")


@dataclass(frozen=True)
class RelevantWineRegistrySettings:
    renderer: Optional[str]
    windows_version: Optional[str]
    indexer_version: Optional[str]


def read_wine_config(app: App) -> RelevantWineRegistrySettings:
    sections = read_registry(app)
    windows_version = reg_string(sections.get(r"software\wine", {}).get("version"))
    indexer_key = f"{constants.REG_WINE_APP_DEFAULTS}\\{app.conf.faithlife_product}Indexer.exe".lower()
    indexer_version = reg_string(sections.get(indexer_key, {}).get("version"))
    return RelevantWineRegistrySettings(
        renderer=get_renderer(app),
        windows_version=windows_version,
        indexer_version=indexer_version or windows_version,
    )


def get_win_version(app: App, exe: str) -> Optional[str]:
    settings = read_wine_config(app)
    if exe == "logos":
        return settings.windows_version
    if exe == "indexer":
        return settings.indexer_version
    raise ValueError(f"Unknown executable: {exe}")


def set_win_version(app: App, exe: str, windows_version: str):
    if exe == "logos":
        # This operation is equivalent to f"winetricks -q settings {windows_version}"
        # but faster
        run_wine_during_install(
            app,
            app.conf.wine_binary,
            exe_args=('winecfg', '/v', windows_version)
        )

    elif exe == "indexer":
        key = f"HKCU\\{constants.REG_WINE_APP_DEFAULTS}\\{app.conf.faithlife_product}Indexer.exe"
        if not reg_add(app, app.conf.wine_binary, key, "Version", "REG_SZ", windows_version):
            app.exit("Failed to spawn command to set windows version for indexer")


def wine_reg_query(app: App, key_name: str, value_name: str) -> Optional[str]:
    """Query the registry

    Example command and output:

    ```    
    $ wine reg query "HKEY_LOCAL_MACHINE\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Fonts" /v "Arial (TrueType)"

    HKEY_LOCAL_MACHINE\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Fonts
        Arial (TrueType)    REG_SZ    Z:\\usr\\share\\fonts\\truetype\\msttcorefonts\\Arial.ttf

    ```
    """
    process = run_wine_completed_process(
        app=app,
        wine_binary=app.conf.wine64_binary,
        exe="reg.exe",
        exe_args=[
            "query",
            key_name,
            "/v",
            value_name
        ]
    )
    if process.returncode == 1:
        # Key not found
        return None
    elif process.returncode == 0:
        # Parse output?
        for line in process.stdout.rstrip().splitlines():
            # If line is empty that's not what we're looking for
            if not line:
                continue
            if line.strip() == key_name:
                continue
            if line.lstrip().startswith(value_name) and "REG_SZ" in line:
                # This is the line in question
                return line.split(value_name)[1].split("REG_SZ")[1].strip()
        logging.warning(f"Failed to parse the registry query: {process.stdout.rstrip()}") 
        return None
    else:
        # Unknown exit code
        failed = f"Failed to query the registry: Unknown Exit code {process.returncode}"
        logging.debug(f"{failed}. {process=}")
        app.exit(f"{failed}: {key_name} {value_name}")


def wine_reg_install(app: App, name: str, reg_text: str, wine64_binary: str):
    with tempfile.TemporaryDirectory() as tempdir:
        reg_file = Path(tempdir) / name
        reg_file.write_text(reg_text)
        app.status(f"Installing registry file: {reg_file}")  
        try:
            process = run_wine_during_install(
                app=app,
                wine_binary=wine64_binary,
                exe="regedit.exe",
                exe_args=[str(reg_file)]
            )
            if process is None:
                app.exit("Failed to spawn command to install reg file")
            logging.info(f"{reg_file} installed.")
            wineserver_wait(app)
        except subprocess.CalledProcessError:
            failed = "Failed to install reg file"
            logging.exception(f"{failed}")
            app.exit(f"{failed}: {reg_file}")
        finally:
            reg_file.unlink()


def disable_winemenubuilder(app: App, wine64_binary: str):
    name='disable-winemenubuilder.reg'
    reg_text = r'''REGEDIT4

[HKEY_CURRENT_USER\Software\Wine\DllOverrides]
"winemenubuilder.exe"=""
'''
    wine_reg_install(app, name, reg_text, wine64_binary)


def get_renderer(app: App) -> Optional[str]:
    """Get the configured Wine Direct3D renderer."""
    renderer = reg_string(read_registry(app).get(constants.REG_WINE_DIRECT3D.lower(), {}).get("renderer"))
    return renderer.lower() if renderer else None


def set_renderer(app: App, wine64_binary: str, value: str):
    name=f'set-renderer-to-{value}.reg'
    reg_text = rf'''REGEDIT4

[HKEY_CURRENT_USER\Software\Wine\Direct3D]
"renderer"="{value}"
'''
    wine_reg_install(app, name, reg_text, wine64_binary)


# Background for the DXVK functions below. Our oinos builds ship FaithLife-Community/dxvk
# (Logos fixes) together with two scripts, run with WINEPREFIX set:
#   dxvk-install    installs DXVK if the GPU has the Vulkan 1.4 DXVK needs and exits 0;
#                   otherwise takes out any DXVK it installed, sets Wine's OpenGL renderer
#                   (renderer=gl) and exits 3
#   dxvk-uninstall  goes back to Wine's own Direct3D
# The AppImage runs them as "<AppImage> dxvk-install"; the tarball has them in bin/ next to wine.
# Wine itself never falls back between renderers: with renderer=vulkan (or DXVK) on a GPU that
# can't do it, Direct3D fails and Logos draws everything in software, with no video picture.


def dxvk_tool_command(app: App, tool: str) -> Optional[list[str]]:
    """Command running the Wine build's dxvk-install or dxvk-uninstall, or None without one."""
    appimage = app.conf.wine_appimage_path
    if appimage is not None:
        return [str(appimage), tool]
    script = Path(app.conf.wine_binary).parent / tool
    if script.is_file():
        return [str(script)]
    return None


def run_dxvk_tool(app: App, tool: str) -> Optional[int]:
    """Runs dxvk-install or dxvk-uninstall; returns its exit code, or None if this Wine has none."""
    command = dxvk_tool_command(app, tool)
    if command is None:
        return None
    try:
        result = subprocess.run(
            command, env=get_wine_env(app), capture_output=True, text=True, errors="replace", timeout=600
        )
    except (OSError, subprocess.SubprocessError) as e:
        logging.warning(f"Failed to run {tool}: {e}")
        return None
    logging.debug(f"{tool} exited with {result.returncode}: {result.stdout.strip()} {result.stderr.strip()}")
    # An AppImage without the tool hands the name to Wine, which fails with another code.
    if tool == "dxvk-install" and result.returncode not in (0, 3):
        return None
    return result.returncode


def dxvk_enabled(app: App) -> bool:
    """Whether the prefix has DXVK's DLLs set to native (as dxvk-install does)."""
    overrides = read_registry(app).get(constants.REG_WINE_DLL_OVERRIDES.lower(), {})
    value = reg_string(overrides.get("d3d9") or overrides.get("*d3d9"))
    return (value or "").lower() == "native"


def get_effective_renderer(app: App) -> Optional[str]:
    """"dxvk" when DXVK is installed in the prefix, otherwise Wine's renderer setting."""
    return "dxvk" if dxvk_enabled(app) else get_renderer(app)


def set_dxvk_or_gl(app: App) -> Optional[str]:
    """DXVK where the GPU supports it, otherwise Wine's OpenGL renderer.

    Returns "dxvk" or "gl", or None if this Wine build doesn't ship dxvk-install."""
    code = run_dxvk_tool(app, "dxvk-install")
    if code is None:
        return None
    wineserver_wait(app)
    return "dxvk" if code == 0 else "gl"


def set_default_renderer(app: App):
    """The renderer a new or repaired prefix gets.

    Our oinos builds fix the menu glitches and popup crashes that Wine's Direct3D renderers
    have with Logos, so with them use DXVK, or OpenGL where the GPU can't run DXVK. Any other
    Wine keeps renderer=gdi."""
    wine_release, _ = get_wine_release(app.conf.wine_binary)
    if wine_supports_logos_updates(wine_release):
        result = set_dxvk_or_gl(app)
        if result is None:
            result = "gl"
            set_renderer(app, app.conf.wine64_binary, "gl")
        logging.info(f"oinos Wine: renderer set to {result}.")
        return
    logging.debug("Setting renderer=gdi in wineprefix registry.")
    set_renderer(app, app.conf.wine64_binary, "gdi")


def select_renderer(app: App, choice: str) -> str:
    """Switches the prefix to gdi, gl, vulkan or dxvk; returns a message for the user."""
    if choice == "dxvk":
        result = set_dxvk_or_gl(app)
        if result is None:
            return "This Wine build doesn't include DXVK; renderer unchanged."
        if result == "gl":
            return "This GPU can't run DXVK (it needs Vulkan 1.4); using Wine's OpenGL renderer instead."
        return "Renderer set to DXVK."
    if dxvk_enabled(app) and run_dxvk_tool(app, "dxvk-uninstall") is not None:
        wineserver_wait(app)
    set_renderer(app, app.conf.wine64_binary, choice)
    return f"Renderer set to {choice}"


def set_fontsmoothing_to_rgb(app: App, wine64_binary: str):
    # Possible registry values:
    # "disable":      FontSmoothing=0; FontSmoothingOrientation=1; FontSmoothingType=0
    # "gray/grey":    FontSmoothing=2; FontSmoothingOrientation=1; FontSmoothingType=1
    # "bgr":          FontSmoothing=2; FontSmoothingOrientation=0; FontSmoothingType=2
    # "rgb":          FontSmoothing=2; FontSmoothingOrientation=1; FontSmoothingType=2
    # https://github.com/Winetricks/winetricks/blob/8cf82b3c08567fff6d3fb440cbbf61ac5cc9f9aa/src/winetricks#L17411

    name='set-fontsmoothing-to-rgb.reg'
    reg_text = r'''REGEDIT4

[HKEY_CURRENT_USER\Control Panel\Desktop]
"FontSmoothing"="2"
"FontSmoothingGamma"=dword:00000578
"FontSmoothingOrientation"=dword:00000001
"FontSmoothingType"=dword:00000002
'''
    wine_reg_install(app, name, reg_text, wine64_binary)


# Font families Logos expects to exist on every Windows install. Its print preview
# crashes when it can't find them (null typeface while building headers/footers).
# Wine's DirectWrite reads HKCU\Software\Wine\Fonts\Replacements and, for each
# missing family, adds one under that name backed by the first listed font that is
# installed. Real fonts with these names (e.g. from ttf-mscorefonts-installer) win.
FONT_REPLACEMENTS: dict[str, list[str]] = {
    # WPF falls back to Arial for any family it can't find, and fails fast
    # ("Unrecoverable system error") if Arial is missing too.
    "Arial": ["Liberation Sans", "Arimo", "DejaVu Sans"],
    "Segoe UI": ["Selawik", "Noto Sans", "Liberation Sans", "DejaVu Sans"],
    "Times New Roman": ["Liberation Serif", "Tinos", "Nimbus Roman"],
    "Courier New": ["Liberation Mono", "Cousine", "Nimbus Mono PS"],
    "Microsoft Sans Serif": ["Liberation Sans", "Arimo", "Nimbus Sans"],
    "Calibri": ["Carlito", "Liberation Sans", "Arimo"],
    # Logos's sermon templates use Georgia and Source Sans Pro. Gelasio and
    # Source Sans 3 are bundled with our Wine builds.
    "Georgia": ["Gelasio", "Liberation Serif", "DejaVu Serif"],
    "Source Sans Pro": ["Source Sans 3"],
}

def set_font_replacements(app: App, wine64_binary: str):
    key = f"HKCU\\{constants.REG_WINE_FONT_REPLACEMENTS}"
    for family, replacements in FONT_REPLACEMENTS.items():
        if not reg_add(app, wine64_binary, key, family, 'REG_MULTI_SZ', replacements):
            app.exit(f"Failed to spawn command to set font replacement for {family}")
    wineserver_wait(app)


def configure_printing(app: App, wine64_binary: str):
    # WPF prints through the XPS Print Document Package API whenever it thinks it is
    # available, which Wine doesn't implement, so printing fails. This WPF switch
    # makes it fall back to GDI (wineps -> CUPS). xpsprint is disabled so WPF doesn't
    # pick the StartXpsPrintJob path either; Wine only has stubs for it.
    name = 'configure-printing.reg'
    reg_text = r'''REGEDIT4

[HKEY_CURRENT_USER\Software\Microsoft\.NETFramework\Windows Presentation Foundation\Printing]
"DisableXPSOMPrinting"=dword:00000001

[HKEY_CURRENT_USER\Software\Wine\DllOverrides]
"xpsprint"=""
'''
    wine_reg_install(app, name, reg_text, wine64_binary)


def msi_licence_text(app: App, msi_path: str) -> Optional[str]:
    """The installer's licence agreement as plain text, or None if it can't be read.

    Read with Windows Installer's own scripting (assets/msi-licence.vbs, run by cscript
    in the prefix): the text Faithlife's installer shows on its licence page."""
    script = constants.APP_ASSETS_DIR / "msi-licence.vbs"
    with tempfile.TemporaryDirectory(prefix="oudedetai-licence-") as tmp:
        out = Path(tmp) / "licence.txt"

        def win(path: Path | str) -> str:
            return "Z:" + str(Path(path).absolute()).replace("/", "\\")
        try:
            run_wine_completed_process(app, app.conf.wine64_binary, exe="cscript",
                                       exe_args=["//nologo", win(script), win(msi_path), win(out)])
            rtf = out.read_text(encoding="utf-16")
        except (OSError, UnicodeError, subprocess.SubprocessError) as error:
            logging.info(f"Couldn't read the licence from the installer: {error}")
            return None
    text = utils.rtf_to_text(rtf).strip()
    return text or None


def install_msi(app: App):
    app.status(f"Running MSI installer: {app.conf.faithlife_installer_name}.")
    # Define the Wine executable and initial arguments for msiexec
    wine_binary = app.conf.wine64_binary
    exe_args = ["/i", f"{app.conf.install_dir}/data/{app.conf.faithlife_installer_name}"]

    # Ensure the user agrees to the EULA. Exit if they don't.
    # This code block tells the MSI installer to run non-interactively.
    # There have been 2 reports in the wild, once on ctrlalt24's computer and on Itsjoe
    # where the installer wouldn't launch interactively.
    # Since the launcher only prompts for EULA, and askes where to install 
    # (which is pointless as it's in it's own wine prefix), we can just skip the interaction
    # entirely once we confirm the user has agreed to EULA (for Faithlife's sake).
    if not app.conf._overrides.agreed_to_faithlife_terms:
        product = app.conf.faithlife_product
        if not app.agree_to_licence(product, msi_licence_text(app, exe_args[1])):
            app.exit(f"{product} can't be installed without accepting its licence agreement.", intended=True)
    exe_args.append("/passive")

    # Add MST transform if needed
    release_version = app.conf.installed_faithlife_product_release or app.conf.faithlife_product_release
    if release_version is not None and Version(release_version) > Version("39.0.0.0"): 
        # Define MST path and transform to windows path.
        mst_path = constants.APP_ASSETS_DIR / "LogosStubFailOK.mst"
        transform_winpath = run_wine_completed_process(
            app=app,
            wine_binary=wine_binary,
            exe_args=['winepath', '-w', mst_path]
        ).stdout.rstrip()
        exe_args.append(f'TRANSFORMS={transform_winpath}')
        logging.debug(f"TRANSFORMS windows path added: {transform_winpath}")

    # Log the msiexec command and run the process
    logging.info(f"Running: {wine_binary} msiexec {' '.join(exe_args)}")
    result = run_wine_during_install(app, wine_binary, exe="msiexec", exe_args=exe_args)
    if result is not None:
        # Wait in order to get the exit status.
        result.wait()
    if result is None or result.returncode != 0:
        app.exit("Logos Installer failed.") 
    return result


def run_winetricks(app: App, *args):
    cmd = [*args]
    if "-q" not in args and app.conf.winetricks_binary:
        cmd.insert(0, "-q")
    logging.info(f"running \"winetricks {' '.join(cmd)}\"")
    try:
        process = run_wine_during_install(app, app.conf.winetricks_binary, exe_args=cmd)
        if process is None:
            app.exit("Failed to spawn winetricks")
    except subprocess.CalledProcessError:
        logging.exception(f"\"winetricks {' '.join(cmd)}\" Failed!")
        app.exit(f"\"winetricks {' '.join(cmd)}\" Failed!")
    logging.info(f"\"winetricks {' '.join(cmd)}\" DONE!")
    logging.debug(f"procs using {app.conf.wine_prefix}:")
    for proc in utils.get_procs_using_file(app.conf.wine_prefix):
        logging.debug(f"winetricks proc: {proc=}")
    else:
        logging.debug('winetricks proc: <None>')


def install_fonts(app: App):
    """Installs all required fonts:
    
    - arial
    """
    fonts_dir = Path(app.conf.wine_prefix) / "drive_c" / "windows" / "Fonts"
    fonts = ["arial"]
    for i, f in enumerate(fonts):
        registry_key = wine_reg_query(
            app,
            "HKEY_LOCAL_MACHINE\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Fonts", 
            f"{f.capitalize()} (TrueType)"
        )
        if registry_key is not None and registry_key != f"{f}.ttf":
            # Can hit this case with the debian package ttf-mscorefonts-installer
            logging.debug(f"Found font {f} already installed by other means, no need to install.") 
            continue
        # This case doesn't happen normally, but still good to check.
        # Now we need to check to see if there is a registry key saying it's in Fonts
        # but in reality it's not.
        if registry_key == f"{f}.ttf" and (fonts_dir / f"{f}.ttf").exists():
            logging.debug(f"Found font {f} already in fonts dir, no need to install.")
            continue
        if shutil.which("cabextract") is None:
            # winetricks needs cabextract to unpack the font. The font replacements
            # (Arial → Liberation Sans) cover Arial, so carry on without it.
            logging.warning(f"cabextract not found: not installing {f}; the font replacements cover it.")
            continue
        # Font isn't installed, continue to install with winetricks.
        app.status(f"Configuring font: {f}…", i / len(fonts))
        args = [f]
        run_winetricks(app, *args)


def get_winecmd_encoding(app: App) -> Optional[str]:
    # Get wine system's cmd.exe encoding for proper decoding to UTF8 later.
    logging.debug("Getting wine system's cmd.exe encoding.")
    registry_value = get_registry_value(
        'HKCU\\Software\\Wine\\Fonts',
        'Codepages',
        app
    )
    if registry_value is not None:
        codepages: str = registry_value.split(',')
        return codepages[-1]
    else:
        m = "wine.wine_proc: wine.get_registry_value returned None."
        logging.error(m)
        return None


def _oem_codec(app: App) -> Optional[str]:
    """The Python codec for the prefix's OEM code page, if Wine says what it is."""
    codepage = app.conf.wine_output_encoding
    if not codepage:
        return None
    for name in (f"cp{codepage}", codepage):
        try:
            return codecs.lookup(name).name
        except LookupError:
            pass
    return None


def decode_wine_output(app: App, data: bytes) -> str:
    """Text written by a Wine process, in any language.

    Wine's own messages are UTF-8, but console programs such as reg and cmd write in the
    prefix's OEM code page when their output goes to a file or pipe: code page 850 for
    Spanish, French or Portuguese, where "ó" is the byte 0xA2, which isn't UTF-8. So each
    line is read as UTF-8 if it can be, otherwise in the OEM code page; nothing here can
    stop an install."""
    oem: Optional[str] = None
    text = []
    for line in data.splitlines(keepends=True):
        try:
            text.append(line.decode("utf-8"))
            continue
        except UnicodeDecodeError:
            pass
        if oem is None:
            oem = _oem_codec(app) or "utf-8"
        text.append(line.decode(oem, errors="replace"))
    return "".join(text)


def run_wine_completed_process(
    app: App,
    wine_binary: str,
    exe=None,
    exe_args=None,
    additional_wine_dll_overrides: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    """Like run_wine_proc but outputs a CompletedProcess
    and sets it's output to text

    Useful when wanting to parse the output for wine commands
    """
    env = get_wine_env(app, additional_wine_dll_overrides)
    command = [wine_binary]
    if exe is not None:
        command.append(exe)
    if exe_args:
        command.extend(exe_args)
    result = subprocess.run(
        command,
        env=system.fix_ld_library_path(env),
        capture_output=True,
    )
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        decode_wine_output(app, result.stdout),
        decode_wine_output(app, result.stderr),
    )


def run_wine_process(
    app: App,
    wine_binary: str | Path,
    stdout: IO[str],
    stderr: IO[str],
    stdin = None,
    exe=None,
    exe_args=None,
    additional_wine_dll_overrides: Optional[str] = None,
) -> Optional[subprocess.Popen[bytes]]:
    """Runs wine directly
    
    Args:
    - app: App
    - stdout: Where to send stdout, must be a file descriptor
    - stderr: Where to send stderr, must be a file descriptor
    - stderr: Where stdin should come from, must be a file descriptor
    - exe: The windows executable to run
    - exe_args: arguments to the aforementioned exe
    - init: whether or not this call is to initialize the bottle
    - additional_wine_dll_overrides: Add to WINEDLLOVERRIDES
    """
    env = get_wine_env(app, additional_wine_dll_overrides)
    if isinstance(wine_binary, Path):
        wine_binary = str(wine_binary)

    command = [wine_binary]
    if exe is not None:
        command.append(exe)
    if exe_args:
        command.extend(exe_args)

    cmd = f"Running wine cmd: '{' '.join(command)}'"
    logging.debug(cmd)
    try:
        stdout.write(f"{utils.get_timestamp()}: {cmd}\n")
        # FIXME: consider calling Popen directly here so we can remove the
        # run_wine_proc_completed_process function - as it is nearly a duplicate
        # of this one, but with a different arg to Popen.
        return system.popen_command(
            command,
            stdout=stdout,
            stderr=stderr,
            stdin=stdin,
            env=env,
            start_new_session=True,
            encoding='utf-8'
        )

    except subprocess.CalledProcessError as e:
        logging.error(f"Exception running '{' '.join(command)}': {e}")
    return None


def run_wine_application(
    app: App,
    wine_binary: str | Path,
    exe=None,
    exe_args=None,
    additional_wine_dll_overrides: Optional[str] = None,
) -> Optional[subprocess.Popen[bytes]]:
    """Run a wine application.
     
    Store the log in a dedicated file, keeping the previous log.
    """
    current_log_path = Path(app.conf.app_wine_log_path)
    previous_log_path = Path(app.conf.app_wine_log_previous_path)
    if current_log_path.exists():
        shutil.move(current_log_path, previous_log_path)
    with open(current_log_path, 'w') as wine_log:
        return run_wine_process(
            app=app,
            wine_binary=wine_binary,
            stdout=wine_log,
            stderr=wine_log,
            exe=exe,
            exe_args=exe_args,
            additional_wine_dll_overrides=additional_wine_dll_overrides
        )


def run_wine_during_install(
    app: App,
    wine_binary: str | Path,
    exe=None,
    exe_args=list(),
    init=False,
    additional_wine_dll_overrides: Optional[str] = None,
) -> Optional[subprocess.Popen[bytes]]:
    try:
        return _run_wine_during_install_once(app, wine_binary, exe, exe_args, init, additional_wine_dll_overrides)
    except subprocess.CalledProcessError as error:
        if exe not in _IDEMPOTENT_TOOLS:
            raise
        logging.warning(f"{exe} failed ({error.returncode}); trying once more.")
        return _run_wine_during_install_once(app, wine_binary, exe, exe_args, init, additional_wine_dll_overrides)


def _run_wine_during_install_once(
    app: App,
    wine_binary: str | Path,
    exe=None,
    exe_args=list(),
    init=False,
    additional_wine_dll_overrides: Optional[str] = None,
) -> Optional[subprocess.Popen[bytes]]:
    """Runs a wine process as part of the install process.
    Waits for wine to complete before returning.
    Checks exit code to ensure it is 0
    
    Logs are dumped in the python logger (subject to their rotation).
    This function also waits on the process to finish.
    
    Raises:
    - subprocess.CalledProcessError if returncode != 0
    """
    with tempfile.NamedTemporaryFile(mode="w+") as temp_file:
        process = run_wine_process(
            app=app,
            wine_binary=wine_binary,
            stdout=temp_file,
            stderr=temp_file,
            exe=exe,
            exe_args=exe_args,
            additional_wine_dll_overrides=additional_wine_dll_overrides
        )
        if process:
            if exe:
                full_command_string = f"{wine_binary} {exe} {" ".join(exe_args)}"
            else:
                full_command_string = f"{wine_binary} {" ".join(exe_args)}"
            logging.debug(f"Waiting on: {full_command_string}")
            process.wait()
            logging.debug(f"Wine process {full_command_string} "
                          f"completed with: {process.returncode}. "
                          "Dumping log:")
            # Now read from the tempfile and echo into our application log.
            with open(temp_file.name, "rb") as temp_log_file:
                output = decode_wine_output(app, temp_log_file.read())
            for line in output.splitlines():
                logging.debug(f"> {line.rstrip()}")
            logging.debug(f"Finished dumping log {full_command_string}")
            if process.returncode != 0:
                raise subprocess.CalledProcessError(
                    process.returncode,
                    cmd=full_command_string,
                )
    return process


# FIXME: Consider when to re-run this if it changes.
# Perhaps we should have a "apply installation updates"
# or similar mechanism to ensure all of our latest methods are installed
# including but not limited to: system packages, icu files, fonts, registry
# edits, etc.
#
# Seems like we want to have a more holistic mechanism for ensuring
# all users use the latest and greatest.
# Sort of like an update, but for wine and all of the bits underneath "Logos" itself
def enforce_icu_data_files(app: App):
    app.status("Downloading ICU files…")
    icu_url = app.conf.icu_latest_version_url
    icu_latest_version = app.conf.icu_latest_version

    icu_filename = os.path.basename(icu_url).removesuffix(".tar.gz")
    # Append the version to the file name so it doesn't collide with previous versions
    icu_filename = f"{icu_filename}-{icu_latest_version}.tar.gz"
    network.logos_reuse_download(
        icu_url,
        icu_filename,
        app.conf.download_dir,
        app=app
    )

    app.status("Copying ICU files…")

    drive_c = f"{app.conf.wine_prefix}/drive_c"
    utils.untar_file(f"{app.conf.download_dir}/{icu_filename}", drive_c)

    # Ensure the target directory exists
    icu_win_dir = f"{drive_c}/icu-win/windows"
    if not os.path.exists(icu_win_dir):
        os.makedirs(icu_win_dir)

    shutil.copytree(icu_win_dir, f"{drive_c}/windows", dirs_exist_ok=True)

    # Use the installed ICU files to avoid culture-enumeration crashes.
    # https://bugs.winehq.org/show_bug.cgi?id=58805#c6
    reg_text = r'''REGEDIT4

[HKEY_CURRENT_USER\Software\Wine\DllOverrides]
"icu"="native"
"icuin"="native"
"icuuc"="native"
'''
    wine_reg_install(app, "set-native-icu.reg", reg_text, app.conf.wine64_binary)
    app.status("ICU files copied.", 100)


def get_registry_value(reg_path, name, app: App):
    logging.debug(f"Get value for: {reg_path=}; {name=}")
    # FIXME: consider breaking run_wine_proc into a helper function before decoding is attempted
    # NOTE: Can't use run_wine_proc here because of infinite recursion while
    # trying to determine wine_output_encoding.
    value = None
    env = get_wine_env(app)

    cmd = [
        app.conf.wine64_binary,
        'reg', 'query', reg_path, '/v', name,
    ]
    err_msg = f"Failed to get registry value: {reg_path}\\{name}"
    encoding = app.conf._wine_output_encoding
    if encoding is None:
        encoding = 'UTF-8'
    try:
        result = system.run_command(
            cmd,
            encoding=encoding,
            errors="replace",  # a translated "value not found" mustn't stop us
            env=env
        )
    except subprocess.CalledProcessError as e:
        if 'non-zero exit status' in str(e):
            logging.warning(err_msg)
            return None
    if result is not None and result.stdout is not None:
        for line in result.stdout.splitlines():
            if line.strip().startswith(name):
                value = line.split()[-1].strip()
                logging.debug(f"Registry value: {value}")
                break
    else:
        logging.critical(err_msg)
    return value


def get_wine_env(app: App, additional_wine_dll_overrides: Optional[str]=None) -> dict[str, str]: 
    logging.debug("Getting wine environment.")
    wine_env = os.environ.copy()
    winepath = Path(app.conf.wine_binary)
    if winepath.name != 'wine64':  # AppImage
        winepath = Path(app.conf.wine64_binary)
    overrides = app.conf.wine_dll_overrides
    wine_env_defaults = {
        'WINE': str(winepath),
        'WINEDEBUG': app.conf.wine_debug,
        'WINEDLLOVERRIDES': overrides,
        'WINELOADER': str(winepath),
        'WINEPREFIX': app.conf.wine_prefix,
        'WINESERVER': app.conf.wineserver_binary,
    }
    for k, v in wine_env_defaults.items():
        wine_env[k] = v

    if additional_wine_dll_overrides is not None:
        wine_env["WINEDLLOVERRIDES"] += ";" + additional_wine_dll_overrides

    appimage_env(app.conf.wine_binary, wine_env)

    updated_env = {k: wine_env.get(k) for k in wine_env_defaults.keys()}

    logging.debug(f"Wine env: {updated_env}")
    # Extra safe calling this here, it should be called run run_command anyways
    return system.fix_ld_library_path(wine_env)


def is_wine_tarball(path: Path) -> bool:
    return path.is_file() and path.name.lower().endswith((".tar.gz", ".tgz", ".tar.xz"))


def _unpacked_wine_build(app: App) -> Optional[Path]:
    """The recommended tarball's build if it's already unpacked here (its folder is named
    after the tarball, as utils.installed_wine_build_name expects), so choosing or
    updating to a build we already have doesn't download and unpack it again."""
    if app.conf.wine_binary != constants.WINE_RECOMMENDED_TARBALL_SIGIL:
        return None
    build = utils.wine_build_name(Path(app.conf.wine_download_file_name).name)
    build_dir = Path(app.conf.wine_distribution_dir) / build
    wine_path = build_dir / "bin" / "wine"
    if wine_path.is_file() and (build_dir / "bin" / "wineserver").is_file():
        return wine_path
    return None


def setup_wine(app: App):
    from ou_dedetai.installer import download_wine, create_wine_symlinks
    unpacked = _unpacked_wine_build(app)
    if unpacked is not None:
        app.status(f"Using {unpacked.parent.parent.name}, already on this computer…")
        app.conf.wine_binary = str(unpacked.absolute())
        app.conf.wine_appimage_path = None
        downloaded_file = None
    else:
        downloaded_file = download_wine(app)
    if downloaded_file is None and is_wine_tarball(Path(app.conf.wine_binary)):
        # A tarball chosen with "Choose File" is unpacked like a downloaded one.
        downloaded_file = Path(app.conf.wine_binary)

    if downloaded_file is not None and downloaded_file.name.lower().endswith(".appimage"):
        # Retain compatibility with existing AppImage-based installations.
        app.conf.wine_binary = str(downloaded_file.absolute())
    elif downloaded_file is not None and downloaded_file.name.lower().endswith((".tar.gz", ".tgz", ".tar.xz")):
        distribution_root = Path(app.conf.wine_distribution_dir)
        distribution_root.mkdir(parents=True, exist_ok=True)
        with tarfile.open(downloaded_file, "r:*") as tarball:
            members = tarball.getmembers()
            top_level_dirs = {
                member.name.split("/", 1)[0]
                for member in members
                if "/" in member.name
            }
            if len(top_level_dirs) != 1:
                raise RuntimeError("Wine tarball must contain exactly one top-level directory")
            distribution_dir = distribution_root / next(iter(top_level_dirs))
            if distribution_dir.exists():
                shutil.rmtree(distribution_dir)
            tarball.extractall(distribution_root, filter="data")
        # The folder just unpacked, not whichever unpacked build glob finds first.
        wine_path = distribution_dir / "bin" / "wine"
        if not wine_path.is_file():
            raise RuntimeError("Downloaded tarball didn't contain the needed Wine binary")
        app.conf.wine_binary = str(wine_path.absolute())
        app.conf.wine_appimage_path = None

    create_wine_symlinks(app)
    if app.conf.wine_appimage_path is not None:
        system.ensure_appimage_runtime(app, str(app.conf.wine_appimage_path))
    update_prefix_for_new_wine(app)
