"""Launch the video downloader or one of its background jobs."""

import sys

from .. import __version__
from .job_policy import WINDOWS_BROWSER


def main() -> int:
    arguments = sys.argv[1:]
    if arguments == ["--worker"]:
        from .engine.worker import run_worker

        return run_worker()
    if WINDOWS_BROWSER and any(arg.startswith(("chrome-extension:", "--parent-window")) for arg in arguments):
        from .desktop.native_messaging import run_native_host

        return run_native_host(arguments)
    try:
        from PySide6.QtWidgets import QApplication
    except ModuleNotFoundError as error:
        if error.name != "PySide6":
            raise
        print(
            'Install the video downloader with python -m pip install -e ".[video-downloader]".',
            file=sys.stderr,
        )
        return 1

    from .desktop.appearance import DownloaderStyle
    from .desktop.window import DownloaderWindow

    app = QApplication(sys.argv)
    app.setStyle(DownloaderStyle())
    app.setApplicationVersion(__version__)
    window = DownloaderWindow()
    app.setApplicationDisplayName(window.windowTitle())
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
