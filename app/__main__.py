import os
import threading
import time
import urllib.error
import urllib.request
import webbrowser

import uvicorn

PORT = int(os.environ.get("PARALLEL_PORT", "8765"))
URL = f"http://127.0.0.1:{PORT}/"


def _is_running() -> bool:
    """True if this app already answers on the port (not just anything listening there)."""
    try:
        with urllib.request.urlopen(f"{URL}api/status", timeout=3) as resp:
            return resp.status == 200 and b'"ollama"' in resp.read()
    except (OSError, urllib.error.URLError):
        return False


def _open_when_ready() -> None:
    for _ in range(60):
        try:
            urllib.request.urlopen(URL, timeout=1)
            webbrowser.open(URL)
            return
        except OSError:
            time.sleep(0.5)


if __name__ == "__main__":
    no_browser = os.environ.get("PARALLEL_NO_BROWSER") == "1"
    if _is_running():
        # A second click on the shortcut just shows the app that is already open.
        if not no_browser:
            webbrowser.open(URL)
    else:
        if not no_browser:
            threading.Thread(target=_open_when_ready, daemon=True).start()
        uvicorn.run("app.main:app", host="127.0.0.1", port=PORT, log_level="warning")
