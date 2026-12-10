"""One Ou Dedetai window per user: a later start hands its request to the running one.

The window and the Logos shortcut both start a full Ou Dedetai. Without this, a second
start made a second window and tray icon, and from the shortcut it restarted Logos:
logos.start() begins with wineserver -k, which stops the Logos that's running.
"""
import logging
import os
import socket
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import QObject, QSocketNotifier
from PySide6.QtWidgets import QApplication

from ou_dedetai import constants
from ou_dedetai.logos import State

if TYPE_CHECKING:
    from ou_dedetai.gui.window import MainWindow

# A Linux abstract socket (the leading NUL): no file is left behind after a crash, and
# it's gone as soon as the process that owns it ends.
ADDRESS = f"\0{constants.BINARY_NAME}-{os.getuid()}"

# What a later start asks of the running window.
SHOW = "show"  # the window was opened again
RUN = "run"    # the Logos shortcut
LINK = "link"  # the Logos shortcut with a link: "link <url>"


def hand_over(request: str) -> bool:
    """Pass `request` to an Ou Dedetai window that's already running. False if none is."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            sock.connect(ADDRESS)
            sock.sendall(request.encode())
    except OSError:
        return False
    logging.info(f"Ou Dedetai is already running; handed it the request: {request.split(' ', 1)[0]}.")
    return True


class InstanceListener(QObject):
    """Takes requests from later starts, on the GUI thread (a socket notifier, no polling)."""

    def __init__(self, window: "MainWindow"):
        super().__init__(window.root)
        self.window = window
        self._server: Optional[socket.socket] = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._server.bind(ADDRESS)
        except OSError as error:  # another start got there first: carry on without
            logging.warning(f"Couldn't listen for later starts: {error}")
            self._server.close()
            self._server = None
            return
        self._server.listen(4)
        self._server.setblocking(False)
        self._notifier = QSocketNotifier(self._server.fileno(), QSocketNotifier.Type.Read, self)
        self._notifier.activated.connect(self._accept)

    def _accept(self) -> None:
        if self._server is None:
            return
        try:
            connection, _ = self._server.accept()
        except OSError:
            return
        with connection:
            connection.settimeout(2)  # the sender writes one short request and closes
            data = b""
            try:
                while chunk := connection.recv(4096):
                    data += chunk
            except OSError:
                return
        self.handle(data.decode(errors="replace"))

    def handle(self, request: str) -> None:
        window = self.window
        kind, _, argument = request.partition(" ")
        if kind == LINK and argument:
            window.open_link(argument)
        elif kind == RUN:
            if window.logos.logos_state in (State.RUNNING, State.STARTING):
                return  # Logos is already up: starting it again would stop it
            window.run_logos()
        elif window.root.isVisible():
            # Asked for in review: draw attention to the window (the taskbar entry
            # flashes) rather than raise it over what the user is doing.
            QApplication.alert(window.root)
        else:
            window.root.show()  # it was in the tray
