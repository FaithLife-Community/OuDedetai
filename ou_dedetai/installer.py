import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from packaging.version import InvalidVersion, Version

from ou_dedetai.app import App, UserExitedFromAsk

from ou_dedetai import constants
from ou_dedetai import desktop_integrations
from ou_dedetai import network
from ou_dedetai import system
from ou_dedetai import utils
from ou_dedetai import wine

from ou_dedetai.system import OpenGLIncompatible
from ou_dedetai.wine import setup_wine


# This step doesn't do anything per-say, but "collects" all the choices in one step
# The app would continue to work without this function
def ensure_choices(app: App):
    app.installer_step_count += 1

    app.status("Asking questions if needed…")

    # Prompts (by nature of access and debug prints a number of choices the user has
    logging.debug(f"> {app.conf.faithlife_product=}")
    logging.debug(f"> {app.conf.faithlife_product_version=}")
    logging.debug(f"> {app.conf.faithlife_product_release=}")
    logging.debug(f"> {app.conf.install_dir=}")
    logging.debug(f"> {app.conf.installer_binary_dir=}")
    logging.debug(f"> {app.conf.wine_appimage_path=}")
    logging.debug(f"> {app.conf.wine_download_url=}")
    logging.debug(f"> {app.conf.wine_download_file_name=}")
    logging.debug(f"> {app.conf.wine_binary=}")
    logging.debug(f"> {app.conf.faithlife_product_icon_path}")
    logging.debug(f"> {app.conf.faithlife_installer_download_url}")
    # Debug print the entire config
    logging.debug(f"> Config={app.conf.__dict__}")

    app.status("Install is running…")


def ensure_install_dirs(app: App):
    app.installer_step_count += 1
    ensure_choices(app=app)
    app.installer_step += 1
    app.status("Ensuring installation directories…")
    wine_dir = Path("")

    bin_dir = Path(app.conf.installer_binary_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    logging.debug(f"> {bin_dir} exists?: {bin_dir.is_dir()}")

    logging.debug(f"> {app.conf.install_dir=}")
    logging.debug(f"> {app.conf.installer_binary_dir=}")

    wine_dir = Path(f"{app.conf.wine_prefix}")
    wine_dir.mkdir(parents=True, exist_ok=True)

    logging.debug(f"> {wine_dir} exists: {wine_dir.is_dir()}")
    logging.debug(f"> {app.conf.wine_prefix=}")


def ensure_sys_deps(app: App):
    app.installer_step_count += 1
    ensure_install_dirs(app=app)
    app.installer_step += 1
    app.status("Ensuring system dependencies are met…")
    # Installing needs no system packages: the Wine build brings what it needs. The old
    # lists were mostly for winetricks, whose tools are offered when winetricks is opened.
    # "Install dependencies" (Troubleshooting) / --install-dependencies still installs them.
    logging.info("No system packages are installed during install.")


def check_for_known_bugs(app: App):
    """Checks for any known bug conditions and recommends user action.
    This is a best-effort check
    """
    # Begin workaround #435
    # FIXME: #435 Remove this check when the issue is fixed upstream in wine    
    # Check to see if our default browser is chromium, google-chrome, brave, or vivaldi 
    # in that case prompt the user to switch to the wine beta channel
    #
    # This check is best-effort and may fail if the .desktop entry for chromium uses a naming convention
    # other than the one used on the debian package.

    chromium_detected: bool = False
    snap_or_flatpak_detected: bool = False

    try:
        result = system.run_command(
            "xdg-mime query default x-scheme-handler/https"
        )
        if result:
            command_output: str = result.stdout
            desktop_file_name = command_output.strip()
            command_output = desktop_file_name.lower()

            # Abbr. list from https://en.wikipedia.org/wiki/Chromium_(web_browser)#Browsers_based_on_Chromium
            # Known chromium based .desktops:
            # chromium_chromium.desktop - Debian Chromium (.deb and snap)
            # google-chrome and com.google.Chrome.desktop - Debian Google Chrome
            # brave-browser.desktop and com.brave.Browser.desktop - Debian Brave
            # vivaldi-stable.desktop - Debian Vivaldi
            # dooble.desktop - Debian Dooble
            # opera.desktop - Debian Opera
            # org.qutebrowser.qutebrowser.desktop - Debian Qutebrowser
            # org.kde.falkon.desktop - Debian Falkon
            if (
                    "chromium" in command_output
                    or "chrome" in command_output
                    or "brave" in command_output
                    or "vivaldi" in command_output
                    or "dooble" in command_output
                    or "falkon" in command_output
                    or "qutebrowser" in command_output
                    or "opera" in command_output
            ):
                chromium_detected = True

            # Now check the .desktop's Exec line for either "flatpak" or "/snap/bin" if either are found, fail as well.
            xdg_data_dirs = os.getenv("XDG_DATA_DIRS", "/usr/local/share:/usr/share")

            found: bool = False

            # Empty when no default browser is registered
            dirs = xdg_data_dirs.split(":") if desktop_file_name else []
            for xdg_data_dir in dirs:
                desktop_file_path = (Path(xdg_data_dir) / "applications" / desktop_file_name)
                if desktop_file_path.is_file():
                    found = True
                    lines = desktop_file_path.read_text().splitlines()
                    lines = list(filter(lambda line: line.lower().startswith("exec="), lines))
                    if any("/snap/bin" in line or "flatpak" in line for line in lines):
                        snap_or_flatpak_detected = True

            if not found:
                logging.warning("Cannot find the desktop file in question")
    except subprocess.CalledProcessError as e:
        logging.warning(
            "Failed to check if chromium will be used - "
            "sign in button MAY NOT function if chromium is the default browser. "
            f"Error was as follows: {e}"
        )

    if chromium_detected or snap_or_flatpak_detected:
        if chromium_detected:
            logging.warning("Detected chromium based browser")
        elif snap_or_flatpak_detected:
            logging.warning("Detected snap or flatpak browser")
        if app.conf.wine_binary in (constants.WINE_RECOMMENDED_SIGIL, constants.WINE_RECOMMENDED_TARBALL_SIGIL,
                                    constants.WINE_BETA_SIGIL):
            logging.info("Recommended Wine already includes the fix for issue #435")
        else:
            logging.warning("Sign In button may not launch the browser due to issue #435")

    # End workaround #435


def check_opengl(app: App):
    app.status("Checking available OpenGL version…")
    try:
        opengl_version, reason = system.check_opengl_version(app)
        app.status(reason)
    except OpenGLIncompatible:
        app.status("Incompatible OpenGL version.")
        question = "Incompatible OpenGL version. Logos will be unable to launch. Should the install continue anyways?"
        if app.approve(question):
            logging.debug("> User continuing with incompatible OpenGL.")
        else:
            app.status("Exiting install…")
            sys.exit()  # Exits the install thread.

    logging.debug("> Done.")


def check_system_compatibility(app: App):
    try:
        check_for_known_bugs(app=app)
    except Exception:
        logging.exception("Failed to check for known bugs - assuming everything is fine and continuing install.")
    if (
        app.conf.faithlife_product_version != '9'
        and not str(app.conf.wine_binary).lower().endswith('appimage')
        and app.conf.wine_binary not in [
            constants.WINE_BETA_SIGIL,
            constants.WINE_RECOMMENDED_SIGIL,
            constants.WINE_RECOMMENDED_TARBALL_SIGIL,
        ]
    ):
        return

    check_opengl(app=app)


def update_to_latest_wine(app: App):
    """Update a managed Wine installation to the currently recommended build."""
    if app.conf.wine_appimage_path is not None and app.conf.wine_release_channel == "dev":
        # Prereleases: an AppImage install moves onto the oinos tarball.
        app.conf.wine_appimage_path = None
        app.conf.wine_binary = constants.WINE_RECOMMENDED_TARBALL_SIGIL
    elif app.conf.wine_appimage_path is not None:
        app.conf.wine_binary = constants.WINE_RECOMMENDED_APPIMAGE_SIGIL
    elif app.conf.is_wine_binary_in_distribution:
        app.conf.wine_binary = constants.WINE_RECOMMENDED_TARBALL_SIGIL
    else:
        logging.debug("System wine detected - cowardly refusing to upgrade")
        return

    was_oinos = _running_oinos(app)
    setup_wine(app)
    _finish_wine_switch(app, was_oinos)


def use_wine_release(app: App, channel: str) -> None:
    """Switch to the newest Wine bundle (tarball) on a release channel: "dev" for the newest
    oinos prerelease, "stable" for the newest full release. Later updates follow that channel."""
    app.conf.wine_release_channel = channel
    app.conf.wine_appimage_path = None
    app.conf.wine_binary = constants.WINE_RECOMMENDED_TARBALL_SIGIL
    was_oinos = _running_oinos(app)
    setup_wine(app)
    _finish_wine_switch(app, was_oinos)


def use_wine_file(app: App, path: str) -> None:
    """Switch to a Wine AppImage or tarball chosen from the computer, then apply Ou Dedetai's
    settings for it, as the other ways of changing Wine do."""
    was_oinos = _running_oinos(app)
    app.conf.wine_appimage_path = path
    utils.set_appimage_symlink(app)
    _finish_wine_switch(app, was_oinos)


def _running_oinos(app: App) -> bool:
    try:
        release, _ = wine.get_wine_release(app.conf.wine_binary)
    except Exception as e:  # no Wine yet, or one that won't run
        logging.debug(f"Couldn't read the Wine version: {e}")
        return False
    return wine.wine_supports_logos_updates(release)


def _finish_wine_switch(app: App, was_oinos: bool = True) -> None:
    """After a new Wine build is in place: apply Ou Dedetai's settings for it (e.g. an
    AppImage install moving onto oinos gets FFmpeg media and Logos self-updates), and say
    plainly that Logos can be started.

    Moving onto oinos from another Wine also sets the renderer oinos installs get (DXVK, or
    OpenGL where the GPU can't run it): the old renderer was chosen for the old Wine."""
    if (Path(app.conf.wine_prefix) / "system.reg").is_file():
        if not was_oinos and _running_oinos(app):
            app.status("Choosing the renderer for this Wine build…")
            wine.set_default_renderer(app)
        app.status("Applying Ou Dedetai's settings for this Wine build…")
        apply_wine_config(app)
    build = utils.installed_wine_build_name(app) or "the new build"
    app.status(f"Wine is ready ({build}). You can start {app.conf.faithlife_product}.", 100)


def download_wine(app: App) -> Optional[Path]:
    if app.conf.faithlife_product_version != "9" and app.conf.wine_binary not in [
        constants.WINE_RECOMMENDED_APPIMAGE_SIGIL,
        constants.WINE_RECOMMENDED_TARBALL_SIGIL,
        constants.WINE_UNTESTED_STABLE_APPIMAGE_SIGIL,
        constants.WINE_UNTESTED_STAGING_APPIMAGE_SIGIL,
        constants.WINE_UNTESTED_DEVELOPMENT_APPIMAGE_SIGIL,
    ]:
        return None

    app.status("Ensuring Wine is downloaded…")
    filename = Path(app.conf.wine_download_file_name).name
    network.logos_reuse_download(
        app.conf.wine_download_url,
        filename,
        app.conf.download_dir,
        app=app,
    )
    downloaded_file = Path(app.conf.download_dir) / filename
    logging.debug(f"> File exists?: {downloaded_file}: {downloaded_file.is_file()}")
    return downloaded_file


def ensure_wine_installed(app: App):
    app.installer_step_count += 1
    ensure_sys_deps(app=app)
    app.installer_step += 1

    app.status("Ensuring wine executables are available…")

    check_system_compatibility(app=app)
    setup_wine(app=app)

    # PATH is modified if wine appimage isn't found, but it's not modified
    # during a restarted installation, so shutil.which doesn't find the
    # executables in that case.
    logging.debug(f"> {app.conf.wine_binary=}")
    logging.debug(f"> {app.conf.wine64_binary=}")
    logging.debug(f"> {app.conf.wineserver_binary=}")


def ensure_winetricks_executable(app: App):
    app.installer_step_count += 1
    ensure_wine_installed(app=app)
    app.installer_step += 1
    app.status("Ensuring winetricks executable is available…")

    system.ensure_winetricks(app=app)

    logging.debug(f"> {app.conf.winetricks_binary} is executable?: {os.access(app.conf.winetricks_binary, os.X_OK)}")


def ensure_product_installer_download(app: App):
    app.installer_step_count += 1
    ensure_winetricks_executable(app=app)
    app.installer_step += 1
    app.status(f"Ensuring {app.conf.faithlife_product} installer is downloaded…")

    downloaded_file = utils.get_downloaded_file_path(app.conf.download_dir, app.conf.faithlife_installer_name)
    if not downloaded_file:
        downloaded_file = Path(app.conf.download_dir) / app.conf.faithlife_installer_name
    network.logos_reuse_download(
        app.conf.faithlife_installer_download_url,
        app.conf.faithlife_installer_name,
        app.conf.download_dir,
        app=app,
    )
    # Copy file into install dir.
    installer = Path(f"{app.conf.install_dir}/data/{app.conf.faithlife_installer_name}")
    if not installer.is_file():
        shutil.copy(downloaded_file, installer.parent)

    logging.debug(f"> '{downloaded_file}' exists?: {Path(downloaded_file).is_file()}")


def ensure_wineprefix_init(app: App):
    app.installer_step_count += 1
    ensure_product_installer_download(app=app)
    app.installer_step += 1
    app.status("Ensuring wineprefix is initialized…")

    init_file = Path(f"{app.conf.wine_prefix}/system.reg")
    logging.debug(f"{init_file=}")
    if not init_file.is_file():
        logging.debug(f"{init_file} does not exist")
        logging.debug("Initializing wineprefix.")
        wine.initializeWineBottle(app.conf.wine64_binary, app)
        # wine.light_wineserver_wait()
        wine.wineserver_wait(app)
        logging.debug("Wine init complete.")
    logging.debug(f"> {init_file} exists?: {init_file.is_file()}")


def ensure_wineprefix_config(app: App):
    app.installer_step_count += 1
    ensure_wineprefix_init(app=app)
    app.installer_step += 1
    app.status("Ensuring wineprefix configuration…")

    # renderer: DXVK or gl with our oinos Wine builds, gdi with others.
    wine.set_default_renderer(app)

    apply_wine_config(app)

    # Speech: install Akousousin if needed and register it with this new prefix.
    system.ensure_akousousin(app=app)


def apply_wine_config(app: App):
    """Registry settings every install should have.

    Run on install, and again from "Update Wine configuration" so existing
    installs get settings added in newer versions. Leaves the renderer alone,
    because users can change that themselves (Wine Config → Set Renderer)."""
    # Force winemenubuilder.exe='' in registry.
    logging.debug("Setting wineprefix registry to ignore winemenubuilder.exe.")
    wine.disable_winemenubuilder(app=app, wine64_binary=app.conf.wine64_binary)

    # Force fontsmooth=rgb in registry.
    logging.debug("Setting fontsmoothing=rgb in wineprefix registry.")
    wine.set_fontsmoothing_to_rgb(app=app, wine64_binary=app.conf.wine64_binary)

    # Printing: GDI print path instead of the unimplemented XPS one.
    logging.debug("Configuring wineprefix for printing.")
    wine.configure_printing(app=app, wine64_binary=app.conf.wine64_binary)

    # Stand-ins for Windows fonts Logos uses; WPF fails fast if even Arial is missing.
    wine.set_font_replacements(app, app.conf.wine64_binary)

    # Our own Wine builds: Logos may update itself, and media goes through FFmpeg.
    # (Also re-applied each time Logos starts; done here so a fresh install is complete.)
    release, _ = wine.get_wine_release(app.conf.wine_binary)
    if wine.wine_supports_logos_updates(release):
        wine.allow_logos_updates(app, app.conf.wine64_binary)


def update_wine_config(app: App):
    """Re-apply the install's Wine settings to an existing install."""
    from ou_dedetai.logos import State  # local import to avoid circular dependency

    if not app.is_installed():
        app.status(f"{app.conf.faithlife_product} isn't installed yet: nothing to update.")
        return
    # Registry changes wait for every Wine process in the prefix to exit.
    app.logos.monitor()
    if app.logos.logos_state in (State.STARTING, State.RUNNING):
        app.status(f"Close {app.conf.faithlife_product} first, then update the Wine configuration.")
        return
    app.status("Updating Wine configuration…")
    apply_wine_config(app)
    # Speech: install and register Akousousin if it's missing. An installed one is
    # left alone; "Update Akousousin" updates and re-registers it.
    if not system.akousousin_installed():
        system.ensure_akousousin(app=app)
    app.status("Wine configuration updated.")


def ensure_fonts(app: App):
    """Ensure the arial font is installed"""
    app.installer_step_count += 1
    ensure_wineprefix_config(app=app)
    app.installer_step += 1

    wine.install_fonts(app)


def ensure_icu_data_files(app: App):
    app.installer_step_count += 1
    ensure_fonts(app=app)
    app.installer_step += 1
    app.status("Ensuring ICU data files are installed…")
    logging.debug("- ICU data files")

    wine.enforce_icu_data_files(app=app)

    logging.debug("> ICU data files installed")


def ensure_product_installed(app: App):
    app.installer_step_count += 1
    ensure_icu_data_files(app=app)
    app.installer_step += 1
    app.status(f"Ensuring {app.conf.faithlife_product} is installed…")

    try:
        installed_release = app.conf.installed_faithlife_product_release
    except Exception:
        logging.warning("Failed to determine the installed version. Proceeding with install.", exc_info=True)
        installed_release = None

    target_release = app.conf._raw.faithlife_product_release

    if not app.is_installed() or (
            target_release is not None and installed_release != target_release
    ):
        # FIXME: Should we try to cleanup on a failed msi?
        # Like terminating msiexec if already running for Logos
        process = wine.install_msi(app)
        if process:
            process.wait()

    # Clear installed version cache
    app.conf._installed_faithlife_product_release = None

    ensure_beta_product_logging(app)

    # Clean up temp files, etc.
    utils.clean_all()

    logging.debug(f"> {app.conf.logos_exe=}")


def ensure_beta_product_logging(app: App):
    """Prerelease builds (betas, test builds): turn on Logos's own logging unless the user
    has chosen. Release builds leave it off.

    A crash dump only shows that a .NET exception went unhandled; Logos.log says
    which one, and the people running prereleases are the ones testing."""
    try:
        prerelease = Version(constants.LLI_CURRENT_VERSION).is_prerelease
    except InvalidVersion:
        prerelease = False
    if not prerelease:
        return
    if app.conf._raw.faithlife_product_logging is not None:
        return  # the user turned it on or off themselves
    logging.info("Prerelease build: enabling Logos logging so crashes can be diagnosed.")
    try:
        app.logos.switch_logging(action='enable')
    except Exception:
        logging.warning("Couldn't enable Logos logging.", exc_info=True)


def ensure_config_file(app: App):
    app.installer_step_count += 1
    ensure_product_installed(app=app)
    app.installer_step += 1
    app.status("Ensuring config file is up-to-date…")


def ensure_launcher_executable(app: App):
    app.installer_step_count += 1
    ensure_config_file(app=app)
    app.installer_step += 1
    if constants.RUNMODE == "binary":
        app.status(f"Copying launcher to {app.conf.install_dir}…")

        # Copy executable into install dir.
        launcher_exe = Path(f"{app.conf.install_dir}/{constants.BINARY_NAME}")
        if launcher_exe.is_file():
            if Path(os.path.realpath(sys.executable)) == Path(os.path.realpath(launcher_exe)):
                return
            logging.debug("Removing existing launcher binary.")
            launcher_exe.unlink()
        logging.info(f"Creating launcher binary by copying this installer binary to {launcher_exe}.")
        shutil.copy(sys.executable, launcher_exe)
        logging.debug(f"> File exists?: {launcher_exe}: {launcher_exe.is_file()}")
    else:
        app.status("Running from source. Skipping launcher copy.")


def offer_to_replace_installed(app: App) -> bool:
    """When a newer Ou Dedetai (e.g. a downloaded test build) is run from somewhere other than
    the install, offer to put it in place of the installed copy, so the shortcuts, the tray and
    updates all use it. An older one is never put in place: Ou Dedetai doesn't go back.
    Returns True if it was replaced."""
    if constants.RUNMODE != "binary" or not app.conf._raw.install_dir:
        return False
    launcher = Path(app.conf.install_dir) / constants.BINARY_NAME
    running = Path(os.path.realpath(sys.executable))
    if not launcher.is_file() or running == Path(os.path.realpath(launcher)):
        return False
    try:
        installed = utils.get_lli_release_version(launcher)
    except (OSError, subprocess.SubprocessError) as e:
        logging.debug(f"Couldn't read the installed Ou Dedetai's version: {e}")
        return False
    if not utils.is_newer_version(constants.LLI_CURRENT_VERSION, installed, strict=True):
        return False
    test_build = app.conf._is_test_build()
    if not app.approve(
        f"Use this {constants.APP_NAME} ({constants.LLI_CURRENT_VERSION}) from now on?",
        f"It replaces the installed {constants.APP_NAME} ({installed}) in {app.conf.install_dir}, "
        "so the app menu, the Logos shortcuts and updates all use it. "
        + ("Updates will then come from test builds (Prereleases), until you choose Releases "
           "in Settings. " if test_build else "")
        + "There's no going back to the older version.",
    ):
        return False
    if test_build:
        # Choosing a downloaded test build is choosing Prereleases, even where an older
        # version saved "stable" in the config without the user choosing it.
        app.conf.update_channel = "dev"
    temporary = launcher.with_name(f"{constants.BINARY_NAME}.new")
    shutil.copy(running, temporary)
    temporary.chmod(0o755)
    temporary.replace(launcher)  # works even while the old copy is running
    logging.info(f"Replaced {launcher} ({installed}) with {running} ({constants.LLI_CURRENT_VERSION}).")
    create_launcher_shortcuts(app)
    app.status(f"{constants.APP_NAME} {constants.LLI_CURRENT_VERSION} is now the installed copy.", 100)
    return True


def ensure_launcher_shortcuts(app: App):
    app.installer_step_count += 1
    ensure_launcher_executable(app=app)
    app.installer_step += 1
    app.status("Creating launcher shortcuts…")
    if constants.RUNMODE == "binary":
        create_launcher_shortcuts(app)
    else:
        # This is done so devs can run this without it clobbering their install
        app.status(
            f"Runmode is '{constants.RUNMODE}'. Won't create desktop shortcuts",
        )


def install(app: App):
    """Entrypoint for installing"""
    app.status("Installing…")
    try:
        ensure_launcher_shortcuts(app)
    except UserExitedFromAsk:
        # Reset choices, it's possible that the user didn't mean to select
        # one of the options they did - that is why they are exiting
        app.conf.faithlife_product = None  # type: ignore[assignment]
        app.conf.faithlife_product_version = None  # type: ignore[assignment]
        app.conf.faithlife_product_release = None  # type: ignore[assignment]
        app.conf.install_dir = None  # type: ignore[assignment]
        raise
    app.status("Install Complete!", 100)
    # Trigger a config update event to refresh the UIs
    app._config_updated_event.set()
    desktop_integrations.offer(app)


def get_progress_pct(current, total):
    return round(current * 100 / total)


def create_wine_symlinks(app: App):
    app.status("Creating wine symlinks…")
    appdir_bindir = Path(app.conf.installer_binary_dir)
    appdir_bindir.mkdir(parents=True, exist_ok=True)
    os.environ["PATH"] = f"{appdir_bindir}:{os.getenv('PATH', '')}"

    if app.conf.wine_appimage_path is not None:
        appimage_link = appdir_bindir / app.conf.wine_appimage_link_file_name
        if app.conf.wine_appimage_path.exists():
            appimage_filename = app.conf.wine_appimage_path.name
        else:
            appimage_filename = app.conf.wine_download_file_name
        appimage_file = appdir_bindir / appimage_filename
        downloaded_file = utils.get_downloaded_file_path(
            app.conf.download_dir, appimage_filename
        )
        if downloaded_file is None:
            logging.critical("Failed to get a valid wine appimage")
            return
        if not appimage_file.exists():
            app.status(f"Copying: {downloaded_file} into: {appdir_bindir}")
            shutil.copy(downloaded_file, appdir_bindir)
        os.chmod(appimage_file, 0o755)
        app.conf.wine_appimage_path = appimage_file
        app.conf.wine_binary = str(appimage_file)
        appimage_link.unlink(missing_ok=True)
        appimage_link.symlink_to(f"./{appimage_filename}")
        symlink_to = f"./{app.conf.wine_appimage_link_file_name}"
        for name in ("wine", "wine64", "wineserver", "winetricks"):
            p = appdir_bindir / name
            p.unlink(missing_ok=True)
            p.symlink_to(symlink_to)
        return

    if app.conf.is_wine_binary_in_distribution:
        wine_bin_dir = Path(app.conf.wine_path_in_distribution).parent
        symlinks = {
            "wine": wine_bin_dir / "wine",
            "wine64": wine_bin_dir / "wine",
            "wineserver": wine_bin_dir / "wineserver",
        }
        for name, target in symlinks.items():
            if not target.is_file():
                logging.critical("Missing Wine executable: %s", target)
                return
        for name, target in symlinks.items():
            link = appdir_bindir / name
            link.unlink(missing_ok=True)
            link.symlink_to(target)
        (appdir_bindir / "winetricks").unlink(missing_ok=True)
        return

    logging.debug("No need to make symlinks as the wine installation is from a binary")


def create_desktop_file(
        filename: str,
        app_name: str,
        exec_cmd: str,
        generic_name: str | None = None,
        comment: str | None = None,
        icon_path: str | Path | None = None,
        wm_class: str | None = None,
        additional_keywords: list[str] | None = None,
        mime_types: list[str] | None = None,
        terminal: Optional[bool] = None,
        actions: list[tuple[str, str, str]] | None = None,
):
    """`actions` are right-click entries: (id, name, command)."""
    contents = f"""[Desktop Entry]
Name={app_name}
Type=Application
Exec={exec_cmd}
Categories=Education;Spirituality;Languages;Literature;Maps;
Keywords=Logos;Verbum;FaithLife;Bible;Control;Christianity;Jesus;{";".join(additional_keywords or [])}
"""
    contents += f"Terminal={'true' if terminal is True else 'false'}\n"
    if generic_name:
        contents += f"GenericName={generic_name}\n"
    if comment:
        contents += f"Comment={comment}\n"
    if icon_path:
        contents += f"Icon={icon_path}\n"
    if mime_types:
        contents += f"MimeType={';'.join(mime_types)}\n"

    if wm_class:
        contents += f"StartupWMClass={wm_class}\n"
    else:
        contents += "StartupNotify=false\n"

    if actions:
        contents += f"Actions={';'.join(a[0] for a in actions)};\n"
        for action_id, name, command in actions:
            contents += f"\n[Desktop Action {action_id}]\nName={name}\nExec={command}\n"

    xdg_data_home = Path(constants.XDG_DATA_HOME)
    launcher_path = xdg_data_home / "applications" / filename
    if launcher_path.is_file():
        logging.info(f"Removing desktop launcher at {launcher_path}.")
        launcher_path.unlink()
    # Ensure the parent directory exists
    launcher_path.parent.mkdir(parents=True, exist_ok=True)

    logging.info(f"Creating desktop launcher at {launcher_path}.")
    with launcher_path.open("w") as f:
        f.write(contents)
    os.chmod(launcher_path, 0o755)
    return launcher_path


def copy_icons(install_dir: str | Path, flproduct: str) -> None:
    """Copy our icons next to the install, replacing older ones (the shortcuts point here)."""
    app_dir = Path(install_dir) / "data"
    app_dir.mkdir(exist_ok=True)
    for src in (constants.APP_IMAGE_DIR / "icon.png", constants.APP_IMAGE_DIR / f"{flproduct}-128-icon.png"):
        target = app_dir / src.name
        if not target.is_file() or target.read_bytes() != src.read_bytes():
            shutil.copy(src, target)


def create_launcher_shortcuts(app: App):
    # Set variables for use in launcher files.
    flproduct = app.conf.faithlife_product
    installdir = Path(app.conf.install_dir)
    logos_icon_src = constants.APP_IMAGE_DIR / f"{flproduct}-128-icon.png"
    app_icon_src = constants.APP_IMAGE_DIR / "icon.png"

    if not installdir.is_dir():
        app.exit("Can't create launchers because the installation folder does not exist.")
    app_dir = Path(installdir) / "data"
    logos_icon_path = app_dir / logos_icon_src.name
    app_icon_path = app_dir / app_icon_src.name

    if constants.RUNMODE == "binary":
        oudedetai_executable = f"{installdir}/{constants.BINARY_NAME}"
    elif constants.RUNMODE in ("source", "script"):
        script = Path(sys.argv[0]).expanduser().resolve()
        repo_dir = None
        for p in script.parents:
            for c in p.iterdir():
                if c.name == ".git":
                    repo_dir = p
                    break
        if repo_dir is None:
            app.exit("Could not find .git directory from arg 0")
        # Find python in virtual environment.
        py_bin = Path(sys.executable)
        if not py_bin.is_file():
            app.exit("Could not locate python binary in virtual environment.")
        oudedetai_executable = f"env DIALOG=tk {py_bin} {script}"
    elif constants.RUNMODE in ["snap", "flatpak"]:
        logging.info(f"Not creating launcher shortcuts, {constants.RUNMODE} already handles this")
        return

    copy_icons(installdir, flproduct)

    # Create Logos/Verbum desktop file.
    logos_path = create_desktop_file(
        filename=f"{flproduct}Bible.desktop",
        app_name=f"{flproduct}",
        generic_name="Bible",
        comment="Runs Faithlife Bible Software via Wine (snap). Community supported.",
        exec_cmd=f"{oudedetai_executable} --run-installed-app",
        icon_path=logos_icon_path,
        wm_class=f"{flproduct.lower()}.exe",
        additional_keywords=["Catholic"] if flproduct == "Verbum" else None,
        # Right-click entries. A fixed list (saved layouts live in the Run menu and tray).
        actions=[
            ("todays-reading", "Today's reading", f"{oudedetai_executable} --open-todays-reading"),
            ("stop", f"Stop {flproduct}", f"{oudedetai_executable} --stop-installed-app"),
            ("oudedetai", constants.APP_NAME, oudedetai_executable),
        ],
    )
    logging.debug(f"> File exists?: {logos_path}: {logos_path.is_file()}")
    # Create Ou Dedetai desktop file.
    app_path = create_desktop_file(
        filename=f"{constants.BINARY_NAME}.desktop",
        app_name=constants.APP_NAME,
        generic_name="FaithLife App Installer",
        comment="Installs and manages either Logos or Verbum via wine. Community supported.",
        exec_cmd=oudedetai_executable,
        icon_path=app_icon_path,
        wm_class=constants.BINARY_NAME,
    )
    logging.debug(f"> File exists?: {app_path}: {app_path.is_file()}")

    # Register URL scheme handlers:
    # logos4 - to facilitate Logos 40.1+ login OAuth flow
    # libronixdls - allows opening of bible links from the browser

    if not app.conf.logos_exe_windows_path:
        logging.error("Failed to register MIME types with system due to missing wine exe path")
        return

    url_handler_desktop_filename = f"{flproduct}-url-handler.desktop"
    # Create the desktop file to register the MIME types.
    app_path = create_desktop_file(
        filename=url_handler_desktop_filename,
        app_name=f"{flproduct} URL Handler",
        comment="Handles logos4: and libronixdls: URL Schemes",
        # Logos running: the link is handed straight to it, through Wine.
        # Not running: Logos starts the normal way with the link, so the tray and
        # Ou Dedetai's monitoring come up as from the shortcut. Errors go to the log
        # (Troubleshooting → Save a support report) instead of a terminal window.
        exec_cmd=f"{oudedetai_executable} --run-installed-app %u",
        icon_path=app_icon_path,
        mime_types=["x-scheme-handler/logos4", "x-scheme-handler/libronixdls"],
        terminal=False
    )
    # For most users Logos will be "installed" at this point, if we fail here there is no easy
    # way in the current flow to re-apply these - and this isn't required for Logos to function,
    # more of a nice to have. While it would be nice for support reasons not to branch here - 
    # which is more important: a passing exit code doing what we could to setup Logos, or 
    # everything that we do - even that which is optional such as this - passes?

    # On most systems these commands have the effect of adding the following to ~/.config/mimetypes:
    # ```
    # [Default Applications]
    # x-scheme-handler/logos4=logos4.desktop
    # x-scheme-handler/libronixdls=libronixdls.desktop
    # ```
    try:
        system.run_command([
            "xdg-mime",
            "default",
            url_handler_desktop_filename,
            "x-scheme-handler/logos4"
        ])
        system.run_command([
            "xdg-mime",
            "default",
            url_handler_desktop_filename,
            "x-scheme-handler/libronixdls"
        ])
    except subprocess.CalledProcessError:
        logging.exception("Failed to register MIME types with system")

    # Now best-effort update the desktop database
    if shutil.which("update-desktop-database") is not None:
        try:
            system.run_command(["update-desktop-database", f"{Path(constants.XDG_DATA_HOME) / 'applications'}"])
        except Exception as e:
            logging.warning(f"Failed to update the desktop databse (not strictly required on all systems): {e}")
