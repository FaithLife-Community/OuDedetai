import atexit
from datetime import datetime
import enum
import glob
import inspect
import json
import logging
import os
import queue
import psutil
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
from ou_dedetai.app import App
from packaging.version import InvalidVersion, Version
from pathlib import Path
from typing import List, Optional, Tuple

from ou_dedetai import constants
from ou_dedetai import network
from ou_dedetai import system
from ou_dedetai import wine
from ou_dedetai.database import LogosPaths


# FIXME: This function isn't used and should probably be removed.
def get_calling_function_name():
    if 'inspect' in sys.modules:
        stack = inspect.stack()
        caller_frame = stack[1]
        caller_name = caller_frame.function
        return caller_name
    else:
        return "Inspect Not Enabled"


# FIXME: Not good practice to clobber a built-in [list] as a variable name.
def append_unique(list, item):
    if item not in list:
        list.append(item)
    else:
        logging.debug(f"{item} already in {list}.")


def die_if_running(app: App):

    def remove_pid_file():
        if os.path.exists(constants.PID_FILE):
            os.remove(constants.PID_FILE)

    if os.path.isfile(constants.PID_FILE):
        with open(constants.PID_FILE, 'r') as f:
            pid = f.read().strip()
            message = f"The script is already running on PID {pid}. Should it be killed to allow this instance to run?"
            if app.approve(message):
                os.kill(int(pid), signal.SIGKILL)

    atexit.register(remove_pid_file)
    with open(constants.PID_FILE, 'w') as f:
        f.write(str(os.getpid()))


def die(message):
    logging.critical(message)
    sys.exit(1)


def restart_lli():
    logging.debug(f"Restarting {constants.APP_NAME}.")
    pidfile = Path(constants.PID_FILE)
    if pidfile.is_file():
        pidfile.unlink()
    os.execv(sys.executable, [sys.executable])
    sys.exit()


def clean_all():
    logging.info("Cleaning all temp files…")
    # Don't shell out here: os.system() spawns sh with PyInstaller's bundled
    # LD_LIBRARY_PATH, so the system shell can load the bundled (older)
    # libreadline and die with "undefined symbol: rl_trim_arg_from_keyseq".
    for wget_log in Path.cwd().glob("wget-log*"):
        try:
            wget_log.unlink()
        except OSError as e:
            logging.debug(f"Failed to remove {wget_log}: {e}")
    logging.info("done")


def get_user_downloads_dir() -> str:
    home = Path.home()
    downloads_path = str(home / 'Downloads')

    xdg_config = Path(os.getenv('XDG_CONFIG_HOME', home / '.config'))
    user_dirs_file = xdg_config / 'user-dirs.dirs'
    if user_dirs_file.is_file():
        with user_dirs_file.open() as f:
            for line in f.readlines():
                if 'DOWNLOAD' in line:
                    downloads_path = line.rstrip().split('=')[1].replace(
                        '$HOME',
                        str(home)
                    ).strip('"')
                    break
    return downloads_path


def delete_symlink(symlink_path):
    symlink_path = Path(symlink_path)
    if symlink_path.is_symlink():
        try:
            symlink_path.unlink()
            logging.info(f"Symlink at {symlink_path} removed successfully.")
        except Exception as e:
            logging.error(f"Error removing symlink: {e}")


# FIXME: should this be in control?
def install_dependencies(app: App):
    if app.conf.faithlife_product_version:
        targetversion = int(app.conf.faithlife_product_version)
    else:
        targetversion = 10
    app.status(f"Checking {app.conf.faithlife_product} {str(targetversion)} dependencies…") 

    if targetversion == 10:
        system.install_dependencies(app, target_version=10)
    elif targetversion == 9:
        app.status("Logos 9 not supported.", 100)
        app.exit("Logos 9 not supported.", False)
    else:
        logging.error(f"Unknown Target version, expecting 10 but got: {app.conf.faithlife_product_version}.") 

    app.status("Installed dependencies.", 100)


def file_exists(file_path: Optional[str | bytes | Path]) -> bool:
    if file_path is not None:
        expanded_path = os.path.expanduser(file_path)
        return os.path.isfile(expanded_path)
    else:
        return False


# FIXME: Surely the appropriate JSON filename and key name depend on Product
# Name and don't always include "Logos"?
def get_current_logos_version(logos_appdata_dir: Optional[str]) -> Optional[str]:
    if logos_appdata_dir is None:
        return None
    path = f"{logos_appdata_dir}/System/Logos.deps.json"
    logos_version_number: Optional[str] = None
    if Path(path).exists():
        with open(path, 'r') as json_file:
            json_data = json.load(json_file)
        for key in json_data.get('libraries', dict()):
            if key.startswith('Logos') and '/' in key:
                logos_version_number = key.split('/')[1]

        logging.debug(f"{logos_version_number=}")
        if logos_version_number is not None:
            return logos_version_number
        else:
            logging.debug("Couldn't determine installed Logos version.")
            return None
    return None


def get_wine_options(app: App) -> List[str]:
    appimages = app.conf.wine_app_image_files
    binaries = app.conf.wine_binary_files
    logging.debug(f"{appimages=}")
    logging.debug(f"{binaries=}")
    wine_binary_options = [constants.WINE_RECOMMENDED_TARBALL_SIGIL]

    # Add AppImages to list
    os_name, _ = system.get_os()
    if os_name != "alpine":
        wine_binary_options.extend([
            constants.WINE_RECOMMENDED_APPIMAGE_SIGIL,
            constants.WINE_UNTESTED_STABLE_APPIMAGE_SIGIL,
            constants.WINE_UNTESTED_STAGING_APPIMAGE_SIGIL,
            constants.WINE_UNTESTED_DEVELOPMENT_APPIMAGE_SIGIL,
        ])
        wine_binary_options.extend(appimages)

    sorted_binaries = sorted(list(set(binaries)))
    logging.debug(f"{sorted_binaries=}")

    for wine_binary_path in sorted_binaries:
        # Create wine binary option array
        wine_binary_options.append(wine_binary_path)
    wine_binary_options.append(constants.PROMPT_OPTION_FILE)
    logging.debug(f"{wine_binary_options=}")
    return wine_binary_options


# FIXME: This function is not used and should probably be removed.
def get_procs_using_file(file_path):
    procs = set()
    for proc in psutil.process_iter(['pid', 'open_files', 'name']):
        try:
            paths = [f.path for f in proc.open_files()]
            if len(paths) > 0 and file_path in paths:
                procs.add(proc.pid)
        except psutil.AccessDenied:
            pass
    return procs


def find_installed_product(faithlife_product: str, wine_prefix: str) -> Optional[str]:
    if faithlife_product and wine_prefix:
        drive_c = Path(f"{wine_prefix}/drive_c/")
        name = faithlife_product
        exe = None
        for root, _, files in drive_c.walk(follow_symlinks=False):
            if root.name == name and f"{name}.exe" in files:
                exe = str(root / f"{name}.exe")
                break
        return exe
    return None


def enough_disk_space(dest_dir, bytes_required: int) -> bool:
    free_bytes = shutil.disk_usage(dest_dir).free
    logging.debug(f"{free_bytes=}; {bytes_required=}")
    return free_bytes > bytes_required


def get_path_size(file_path: Path|str) -> int:
    file_path = Path(file_path)
    if not file_path.exists():
        path_size = 0
    else:
        path_size = sum(f.stat().st_size for f in file_path.rglob('*')) + file_path.stat().st_size
    return path_size


def get_folder_group_size(
    src_dirs: List[Path] | Tuple[Path],
    q: queue.Queue[int] | None = None,
) ->  int:
    src_size = 0
    for d in src_dirs:
        if not d.is_dir():
            continue
        src_size += get_path_size(d)
    if q is not None:
        q.put(src_size)

    return src_size


def get_latest_folder(folder_path: Path|str) -> Optional[Path]:
    folders = [f for f in Path(folder_path).glob('*')]
    if not folders:
        logging.warning(f"No folders found in {folder_path}")
        return None
    folders.sort()
    logging.info(f"Found {len(folders)} backup folders.")
    latest = folders[-1]
    logging.info(f"Latest folder: {latest}")
    return latest


class VersionComparison(enum.Enum):
    OUT_OF_DATE = enum.auto()
    UP_TO_DATE = enum.auto()
    DEVELOPMENT = enum.auto()


def compare_logos_linux_installer_version(app: App) -> Optional[VersionComparison]:
    current = Version(constants.LLI_CURRENT_VERSION)
    latest = Version(app.conf.app_latest_version)
    if current < latest:
        # Current release is older than recommended.
        output = VersionComparison.OUT_OF_DATE
    elif current > latest:
        # Installed version is custom.
        output = VersionComparison.DEVELOPMENT
    elif current == latest:
        # Current release is latest.
        output = VersionComparison.UP_TO_DATE

    return output


# FIXME: This actually compares any wine binary with recommended version. Maybe
# the function should be renamed to 'check_recommended_wine_version'?


def is_newer_version(candidate: str, current: Optional[str], strict: bool = False) -> bool:
    """Whether release `candidate` is newer than `current` (a leading "v" is ignored).

    No current version counts as older. Versions packaging can't compare (not PEP 440)
    count as newer whenever they differ, or never with `strict` (for changes that
    mustn't go backwards)."""
    candidate, current = candidate.lstrip("v"), (current or "").lstrip("v")
    if not current:
        return True
    try:
        return Version(candidate) > Version(current)
    except InvalidVersion:
        return not strict and candidate != current


def wine_build_name(file_name: str) -> str:
    """The build's name without the AppImage/tarball extension, so both forms compare equal."""
    for suffix in constants.WINE_BUILD_SUFFIXES:
        if file_name.lower().endswith(suffix):
            return file_name[:-len(suffix)]
    return file_name


def installed_wine_build_name(app: App) -> Optional[str]:
    """Name of the Wine build in use (AppImage file or unpacked tarball folder), if OuDedetai manages it."""
    if app.conf.wine_appimage_path is not None:
        return wine_build_name(Path(app.conf.wine_appimage_path).name)
    if app.conf.is_wine_binary_in_distribution:
        # <wine distribution dir>/<build>/bin/wine
        return Path(app.conf.wine_binary).parent.parent.name
    return None


def recommended_wine_build_name(app: App) -> Optional[str]:
    """Name of the build "Update to Latest" would install for this kind of install."""
    try:
        if app.conf.is_wine_binary_in_distribution or app.conf.wine_release_channel == "dev":
            url = app.conf._wine_tarball_release.download_url
        else:
            url = app.conf.wine_download_url
    except Exception as e:
        logging.debug(f"Couldn't get the recommended Wine build: {e}")
        return None
    return wine_build_name(os.path.basename(url))


def compare_recommended_wine_version(app: App):
    status = None
    message = None
    wine_exe_path = app.conf.wine_binary
    wine_release, error_message = wine.get_wine_release(wine_exe_path)
    if wine_release is not None and wine_release is not False:
        current_version = Version(f"{wine_release.major}.{wine_release.minor}")
        logging.debug(f"Current wine release: {current_version}")

        recommended_version = Version(app.conf.wine_recommended_version)
        logging.debug(f"Recommended wine release: {recommended_version}")
        if current_version < recommended_version:
            # Current release is older than recommended.
            status = 0
            message = "yes"
        elif current_version == recommended_version:
            # Same Wine version; a different build of it (our builds are rebuilt with fixes
            # on the same upstream version) is still an update.
            installed, recommended = installed_wine_build_name(app), recommended_wine_build_name(app)
            if installed and recommended and installed != recommended:
                logging.debug(f"Installed build {installed}, recommended build {recommended}")
                status = 0
                message = "yes"
            else:
                # Current release is latest.
                status = 1
                message = "uptodate"
        elif current_version > recommended_version:
            # Installed version is custom
            status = 2
            message = "no"
    else:
        # FIXME: should this raise an exception?
        status = -1
        message = f"Error: {error_message}"

    logging.debug(f"{status=}; {message=}")
    return status, message


def get_lli_release_version(lli_binary):
    lli_version = None
    # Ensure user-executable by adding 0o001.
    st = lli_binary.stat()
    os.chmod(lli_binary, mode=st.st_mode | stat.S_IXUSR)
    cmd = [lli_binary, '--version']
    vstr = subprocess.check_output(cmd, text=True)
    # A version such as 4.0.0, 4.0.0-beta.16 or 4.0.0-beta.17.dev7: three numbers, then an
    # optional "-word.number" pre-release and an optional ".devN".
    m = re.search(r'\d+\.\d+\.\d+(?:-[a-z]+\.\d+)?(?:\.dev\d+)?', vstr)
    if m:
        lli_version = m[0]
    return lli_version


def is_appimage(file_path):
    # Ref:
    # - https://cgit.freedesktop.org/xdg/shared-mime-info/commit/?id=c643cab25b8a4ea17e73eae5bc318c840f0e3d4b
    # - https://github.com/AppImage/AppImageSpec/blob/master/draft.md#image-format
    # Note:
    # result is a tuple: (is AppImage: True|False, AppImage type: 1|2|None)
    # result = (False, None)
    expanded_path = Path(file_path).expanduser().resolve()
    logging.debug(f"Converting path to expanded_path: {expanded_path}")
    if file_exists(expanded_path):
        logging.debug(f"{expanded_path} exists!")
        with expanded_path.open('rb') as f:
            f.seek(1)
            elf_sig = f.read(3)
            f.seek(8)
            ai_sig = f.read(2)
            f.seek(10)
            v_sig = f.read(1)

        appimage_check = elf_sig == b'ELF' and ai_sig == b'AI'
        appimage_type = int.from_bytes(v_sig)

        return appimage_check, appimage_type
    else:
        logging.error(f"File does not exist: {expanded_path}")
        return False, None


def check_appimage(filestr):
    logging.debug(f"Checking if {filestr} is a usable AppImage.")
    if filestr is None:
        logging.error("check_appimage: received None for file.")
        return False

    file_path = Path(filestr)

    appimage, appimage_type = is_appimage(file_path)
    if appimage:
        logging.debug("It is an AppImage!")
        if appimage_type == 1:
            logging.error(f"{file_path}: Can't handle AppImage version {str(appimage_type)} yet.")
            return False
        else:
            logging.debug("It is a usable AppImage!")
            return True
    else:
        logging.debug("It is not an AppImage!")
        return False


def find_appimage_files(app: App) -> list[str]:
    # Must not prompt; may run before the release default is set
    release_version = app.conf.installed_faithlife_product_release or app.conf._raw.faithlife_product_release
    appimages = []
    directories = [
        app.conf.installer_binary_dir,
        os.path.expanduser("~") + "/bin",
        app.conf.download_dir
    ]
    if app.conf._overrides.custom_binary_path is not None:
        directories.append(app.conf._overrides.custom_binary_path)

    if sys.version_info < (3, 12):
        raise RuntimeError("Python 3.12 or higher is required for .rglob() flag `case-sensitive` ")

    for d in directories:
        appimage_paths = Path(d).glob('wine*.appimage', case_sensitive=False)
        for p in appimage_paths:
            if p is not None and check_appimage(p):
                output1, output2 = wine.check_wine_version_and_branch(
                    release_version,
                    p,
                    app.conf.faithlife_product_version
                )
                if output1 is not None and output1:
                    appimages.append(str(p))
                else:
                    logging.info(f"AppImage file {p} not added: {output2}")

    return appimages


def find_wine_binary_files(app: App, release_version: Optional[str]) -> list[str]:
    home = os.path.expanduser("~")
    wine_binary_path_list = [
        "/usr/local/bin",
        home + "/bin",
        home + "/PlayOnLinux/wine/linux-amd64/*/bin",
    ]

    steam_roots = [
        home + "/.steam/steam",
        home + "/.local/share/Steam",
        home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    steam_libraries = list(steam_roots)
    for root in steam_roots:
        manifest = Path(root) / "steamapps/libraryfolders.vdf"
        if manifest.is_file():
            steam_libraries += re.findall(r'"path"\s+"([^"]+)"', manifest.read_text(errors="ignore"))
    for library in steam_libraries:
        for layout in ("files", "dist"):
            wine_binary_path_list.append(f"{library}/steamapps/common/Proton*/{layout}/bin")
            wine_binary_path_list.append(f"{library}/compatibilitytools.d/*/{layout}/bin")

    if app.conf._overrides.custom_binary_path is not None:
        wine_binary_path_list.append(app.conf._overrides.custom_binary_path)

    # Temporarily modify PATH for additional WINE64 binaries.
    for pattern in wine_binary_path_list:
        for p in glob.glob(pattern) or [pattern]:
            if p not in os.environ['PATH'].split(os.pathsep) and os.path.isdir(p):
                os.environ['PATH'] = os.environ['PATH'] + os.pathsep + p

    # Check each directory in PATH for wine64; add to list
    binaries = []
    paths = os.environ["PATH"].split(":")
    for path in paths:
        binary_path = os.path.join(path, "wine64")
        if os.path.exists(binary_path) and os.access(binary_path, os.X_OK):
            binaries.append(binary_path)

    for binary in binaries[:]:
        output1, output2 = wine.check_wine_version_and_branch(
            release_version,
            binary,
            app.conf.faithlife_product_version
        )
        if output1 is not None and output1:
            continue
        else:
            binaries.remove(binary)
            logging.info(f"Removing binary: {binary} because: {output2}")

    return binaries


def set_appimage_symlink(app: App):
    # This function assumes make_skel() has been run once.
    if app.conf.wine_appimage_path is None:
        logging.debug("No need to set appimage symlink, as it wasn't set")
        return

    # A Wine tarball (such as our builds' .tar.xz) is unpacked and used like at install.
    if wine.is_wine_tarball(Path(app.conf.wine_appimage_path)):
        tarball = app.conf.wine_appimage_path
        app.conf.wine_appimage_path = None
        app.conf.wine_binary = str(tarball)
        wine.setup_wine(app)
        return

    logging.debug(f"{app.conf.wine_appimage_path=}")
    logging.debug(f"{app.conf.wine_download_file_name=}")
    appimage_file_path = Path(app.conf.wine_appimage_path)
    appdir_bindir = Path(app.conf.installer_binary_dir)
    appimage_symlink_path = appdir_bindir / app.conf.wine_appimage_link_file_name

    destination_file_path = appdir_bindir / appimage_file_path.name

    if appimage_file_path.name == app.conf.wine_download_file_name:  # noqa: E501
        # Default case.
        # This saves in the install binary dir
        network.download_recommended_appimage(app)
    else:
        # Verify user-selected AppImage.
        if not check_appimage(appimage_file_path):
            app.exit(f"Cannot use {appimage_file_path}.")

        if destination_file_path != appimage_file_path:
            logging.info(f"Copying {destination_file_path} to {app.conf.installer_binary_dir}.")
            shutil.copy(appimage_file_path, destination_file_path)

    destination_file_path.chmod(0o755)
    delete_symlink(appimage_symlink_path)
    os.symlink(destination_file_path, appimage_symlink_path)
    app.conf.wine_appimage_path = destination_file_path
    # Use it: an install that ran another Wine (e.g. a tarball) would otherwise keep running it.
    app.conf.wine_binary = str(destination_file_path)
    for name in ("wine", "wine64", "wineserver", "winetricks"):
        link = appdir_bindir / name
        link.unlink(missing_ok=True)
        link.symlink_to(f"./{appimage_symlink_path.name}")
    wine.update_prefix_for_new_wine(app)


def update_to_latest_lli_release(app: App):
    result = compare_logos_linux_installer_version(app)

    if constants.RUNMODE != 'binary':
        logging.error(f"Can't update {constants.APP_NAME} when run as {constants.RUNMODE}.")
    elif result == VersionComparison.OUT_OF_DATE:
        network.update_lli_binary(app=app)
    elif result == VersionComparison.UP_TO_DATE:
        logging.debug(f"{constants.APP_NAME} is already at the latest version.")
    elif result == VersionComparison.DEVELOPMENT:
        logging.debug(f"{constants.APP_NAME} is at a newer version than the latest.") # noqa: 501


def update_faithlife_product(app: App):
    from ou_dedetai import installer  # local import to avoid circular dependency
    releases = app.conf.faithlife_product_releases
    if not releases:
        app.status(f"No releases were found for {app.conf.faithlife_product}. Refusing to update.")
        return
    latest = releases[0]  # feed is ordered newest-first
    app.status(f"Updating {app.conf.faithlife_product} to {latest}…")
    app.conf.faithlife_product_release = latest
    installer.install(app)




def check_for_updates(app: App, force: bool = False) -> VersionComparison:
    if force:
        app.conf._network.refresh_app_latest_version(app.conf.app_release_channel)

    result = compare_logos_linux_installer_version(app)
    if result == VersionComparison.OUT_OF_DATE:
        app.status(f"A newer version of {constants.APP_NAME} is available: {app.conf.app_latest_version}")
    elif result == VersionComparison.UP_TO_DATE:
        app.status(f"{constants.APP_NAME} is up to date.")
    elif result == VersionComparison.DEVELOPMENT:
        app.status(f"Running a development version of {constants.APP_NAME}.")

    return result


def get_downloaded_file_path(download_dir: str, filename: str):
    dirs = [
        Path(download_dir),
        Path.home(),
        Path.cwd(),
    ]
    for d in dirs:
        file_path = Path(d) / filename
        if file_path.is_file():
            logging.info(f"'{filename}' exists in {str(d)}.")
            return str(file_path)
    logging.debug(f"File not found: {filename}")


def grep(regexp, filepath):
    fp = Path(filepath)
    ct = 0
    try:
        found = False
        with fp.open() as f:
            for line in f:
                ct += 1
                text = line.rstrip()
                if re.search(regexp, text):
                    logging.debug(f"{filepath}:{ct}:{text}")
                    found = True
        return found
    except FileNotFoundError as e:
        logging.error(e)
        raise e


def untar_file(file_path, output_dir):
    if not os.path.exists(output_dir):
        os.makedirs(output_dir)

    try:
        with tarfile.open(file_path, 'r:gz') as tar:
            tar.extractall(path=output_dir, filter="data")
            logging.debug(f"Successfully extracted '{file_path}' to '{output_dir}'")
    except tarfile.TarError as e:
        logging.error(f"Error extracting '{file_path}': {e}")


def is_relative_path(path: str | Path) -> bool:
    if isinstance(path, str):
        path = Path(path)
    return not path.is_absolute()


def get_relative_path(path: Path | str, base_path: str) -> str | Path:
    if is_relative_path(path):
        return path
    else:
        if isinstance(path, Path):
            path = str(path)
        base_path = str(base_path)
        if path.startswith(base_path):
            return path[len(base_path):].lstrip(os.sep)
        else:
            return path


def stopwatch(start_time=None, interval=10.0):
    if start_time is None:
        start_time = time.time()

    current_time = time.time()
    elapsed_time = current_time - start_time

    if elapsed_time >= interval:
        last_log_time = current_time
        return True, last_log_time
    else:
        return False, start_time


def get_timestamp():
    return datetime.today().strftime('%Y-%m-%dT%H%M%S')


def parse_bool(string: str) -> bool:
    return string.lower() in ['true', '1', 'y', 'yes']


def get_logos_paths(ephemeral_config):
    from ou_dedetai.config import PersistentConfiguration, get_wine_prefix_path, get_wine_user, \
        get_logos_appdata_dir, get_logos_user_id
    persistent_config = PersistentConfiguration.load_from_path(ephemeral_config.config_path)
    if persistent_config.install_dir is None:
        raise RuntimeError("No Logos installation found")
    if persistent_config.faithlife_product is None:
        raise RuntimeError("No Logos product found")
    wine_prefix = (
        ephemeral_config.wine_prefix
        or get_wine_prefix_path(persistent_config.install_dir)
    )
    wine_user = get_wine_user(wine_prefix)
    if wine_user is None:
        raise RuntimeError("Unable to find Wine user")

    appdata = Path(get_logos_appdata_dir(wine_prefix, wine_user, persistent_config.faithlife_product))
    logos_user_id = get_logos_user_id(str(appdata))
    if logos_user_id is None:
        raise RuntimeError("Unable to find Logos user ID")

    return LogosPaths(
        appdata=appdata,
        data=appdata / "Data" / logos_user_id,
        documents=appdata / "Documents" / logos_user_id,
        user_id=logos_user_id
    )

def get_logos_databases(ephemeral_config) -> list[Path]:
    return get_logos_paths(ephemeral_config).databases


# Destinations whose contents aren't text (font/colour tables, pictures, metadata…).
_RTF_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "header", "footer", "footnote",
             "listtable", "listoverridetable", "rsidtbl", "generator", "themedata", "colorschememapping",
             "latentstyles", "datastore", "xmlnstbl", "mmathPr", "pgdsctbl", "object", "field-inst"}
_RTF_TOKEN = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|(.)", re.S)


def rtf_to_text(rtf: str) -> str:
    """Plain text from RTF, enough for a licence agreement: paragraphs, tabs, escaped and
    Unicode characters; formatting and non-text groups dropped. No dependencies."""
    out: list[str] = []
    stack: list[tuple[bool, int]] = []
    skip, uc, pending_skip = False, 1, 0
    for word, arg, hexcode, symbol, brace, char in _RTF_TOKEN.findall(rtf):
        if brace == "{":
            stack.append((skip, uc))
        elif brace == "}":
            skip, uc = stack.pop() if stack else (False, 1)
        elif symbol:
            if symbol == "*":
                skip = True
            elif symbol in "\\{}" and not skip:
                out.append(symbol)
            elif symbol == "~" and not skip:
                out.append("\u00a0")
        elif word:
            if word in _RTF_SKIP:
                skip = True
            elif skip:
                continue
            elif word in ("par", "line", "sect", "page"):
                out.append("\n")
            elif word == "tab":
                out.append("\t")
            elif word == "uc":
                uc = int(arg or 1)
            elif word == "u":
                value = int(arg or 0)
                out.append(chr(value + 65536 if value < 0 else value))
                pending_skip = uc
            elif word in ("emdash", "endash", "bullet", "lquote", "rquote", "ldblquote", "rdblquote"):
                out.append({"emdash": "—", "endash": "–", "bullet": "•", "lquote": "‘", "rquote": "’",
                            "ldblquote": "“", "rdblquote": "”"}[word])
        elif hexcode:
            if pending_skip:
                pending_skip -= 1
            elif not skip:
                out.append(bytes([int(hexcode, 16)]).decode("cp1252", errors="replace"))
        elif char:
            if pending_skip:
                pending_skip -= 1
            elif not skip:
                out.append(char)
    text = "".join(out)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in text.splitlines()))
