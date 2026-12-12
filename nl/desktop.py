"""The desktop app: the reader in its own window, with no terminal.

Built into "Newsletter Reader.app" by packaging/build_mac.sh. Run from source with: python -m nl app
"""
from __future__ import annotations

import logging
import sys
import traceback

from . import web
from .profiles import app_home


def _log_to_file():
    home = app_home()
    home.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=home / "app.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if getattr(sys, "frozen", False):  # no terminal: send stray prints to the log
        f = open(home / "app.log", "a", buffering=1)
        sys.stdout = sys.stderr = f


def _mac_branding():
    """Show the app's name in the menu bar when run from source (the built app already does)."""
    try:
        from Foundation import NSBundle  # pyobjc, installed with pywebview on macOS

        info = NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = "Newsletter Reader"
    except Exception:
        pass


def main(port: int = 8765) -> int:
    _log_to_file()
    try:
        srv, url = web.start_server(port)
    except BaseException:
        logging.error("server failed to start\n%s", traceback.format_exc())
        _fatal("The reader couldn't start. Details are in app.log in:\n" + str(app_home()))
        return 1
    logging.info("serving at %s", url)
    try:
        import webview
    except ImportError:
        logging.warning("pywebview not installed; using the default browser")
        import webbrowser
        import threading

        web.DESKTOP["on"] = False
        webbrowser.open(url)
        threading.Event().wait()
        return 0

    if sys.platform == "darwin":
        _mac_branding()
    web.DESKTOP["on"] = True
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    except Exception:
        pass
    win = webview.create_window("Newsletter Reader", url, width=1240, height=900, min_size=(860, 600),
                                text_select=True)
    web.DESKTOP["window"] = win
    webview.start(private_mode=False)  # returns when the window closes
    srv.shutdown()
    return 0


def _fatal(msg: str):
    if sys.platform == "darwin":
        import subprocess

        subprocess.run(["osascript", "-e", f'display alert "Newsletter Reader" message {_q(msg)} as critical'])
    else:
        print(msg, file=sys.stderr)


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


if __name__ == "__main__":
    sys.exit(main())
