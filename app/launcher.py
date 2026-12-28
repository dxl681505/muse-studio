from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _bootstrap_noconsole_logging() -> None:
    """Redirect None stdout/stderr in PyInstaller --noconsole mode so uvicorn never crashes."""
    from app.config import LOG_DIR, ensure_user_workspace

    ensure_user_workspace()
    if sys.stdout is None or sys.stderr is None:
        log_file = LOG_DIR / "muse_studio.log"
        stream = open(log_file, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream


def _is_muse_studio_running(host: str, port: int) -> bool:
    import httpx

    try:
        r = httpx.get(f"http://{host}:{port}/api/health", timeout=1.0)
        return r.status_code == 200 and r.json().get("service") == "muse-studio"
    except Exception:
        return False


def _find_free_port(host: str, start_port: int, span: int = 30) -> int:
    for candidate in range(start_port, start_port + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    return start_port


def _wait_until_healthy(host: str, port: int, timeout_sec: float = 15.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if _is_muse_studio_running(host, port):
            return True
        time.sleep(0.25)
    return False


def _load_tray_image() -> object:
    from PIL import Image, ImageDraw
    from app.config import RESOURCE_DIR

    ico = RESOURCE_DIR / "assets" / "muse_studio.ico"
    if ico.exists():
        return Image.open(ico)
    img = Image.new("RGBA", (64, 64), (99, 102, 241, 255))
    d = ImageDraw.Draw(img)
    d.ellipse((12, 12, 52, 52), fill=(236, 72, 153, 255))
    return img


def main() -> None:
    _bootstrap_noconsole_logging()

    import uvicorn
    from app.config import ENV_PATH, USER_DATA_DIR
    from app.main import app

    default_port = int(os.getenv("STUDIO_PORT", "8765") or "8765")
    parser = argparse.ArgumentParser(description="Muse Studio Desktop Launcher")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()

    host = args.host
    port = args.port

    # Single-instance desktop behavior: reopen browser if already running on target port.
    if not args.headless and _is_muse_studio_running(host, port):
        if not args.no_browser:
            webbrowser.open(f"http://{host}:{port}")
        return

    if not _is_muse_studio_running(host, port):
        port = _find_free_port(host, port)

    url = f"http://{host}:{port}"
    config = uvicorn.Config(app, host=host, port=port, log_config=None, access_log=False)
    server = uvicorn.Server(config)

    if args.headless:
        if not args.no_browser:
            threading.Thread(
                target=lambda: (_wait_until_healthy(host, port) and webbrowser.open(url)),
                daemon=True,
            ).start()
        server.run()
        return

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    if _wait_until_healthy(host, port) and not args.no_browser:
        webbrowser.open(url)

    try:
        import pystray

        def on_open(_icon: object, _item: object) -> None:
            webbrowser.open(url)

        def on_open_data(_icon: object, _item: object) -> None:
            if sys.platform == "win32":
                os.startfile(str(USER_DATA_DIR))

        def on_open_env(_icon: object, _item: object) -> None:
            if sys.platform == "win32" and Path(ENV_PATH).exists():
                os.startfile(str(ENV_PATH))

        def on_quit(icon: pystray.Icon, _item: object) -> None:
            server.should_exit = True
            icon.stop()

        menu = pystray.Menu(
            pystray.MenuItem(f"打开控制台 ({url})", on_open, default=True),
            pystray.MenuItem("打开数据与成片目录", on_open_data),
            pystray.MenuItem("打开 .env 配置文件", on_open_env),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出 Muse Studio", on_quit),
        )
        tray = pystray.Icon("MuseStudio", _load_tray_image(), "Muse Studio · 本地导演台", menu=menu)
        tray.run()
        server_thread.join(timeout=5.0)
    except Exception as exc:
        print(f"Tray unavailable ({exc}); running server in background until killed.")
        server_thread.join()


if __name__ == "__main__":
    main()
