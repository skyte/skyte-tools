"""Build the optional Windows download handoff ZIP."""

from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from package_video_downloader import DIST, ROOT


_NAME = "skyte-browser-handoff-windows-x64.zip"
_EXTENSION_FILES = ("manifest.json", "popup.html", "popup.js", "background.js")


def main() -> None:
    extension = ROOT / "browser_extension"
    DIST.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="browser-handoff-", dir=DIST) as work:
        archive = Path(work) / _NAME
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as output:
            for name in _EXTENSION_FILES:
                output.write(extension / name, f"extension/{name}")
            output.write(extension / "README.md", "README.md")
            output.write(ROOT / "scripts" / "register_browser_handoff.ps1", "register_browser_handoff.ps1")
            output.write(ROOT / "LICENSE", "LICENSE")
        archive.replace(DIST / _NAME)
    print(DIST / _NAME)


if __name__ == "__main__":
    main()
