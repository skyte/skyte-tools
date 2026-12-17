"""Verify the native downloader artifact with the host's real Qt platform plugin."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import posixpath
import shutil
import signal
import stat
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from zipfile import ZipFile

from package_video_downloader import LINUX, MACOS, WINDOWS, Target, native_target, sha256
from skyte_tools import __version__

STARTUP_SECONDS = 45


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def verify_inventory(artifact: Path) -> None:
    manifest = json.loads(artifact.with_name(f"{artifact.name}.build.json").read_text(encoding="utf-8"))
    notices = artifact.with_name(f"{artifact.name}.notices.zip")
    for path, record in ((artifact, manifest["artifact"]), (notices, manifest["notices"])):
        require(record["file"] == path.name and record["sha256"] == sha256(path), f"Invalid checksum: {path.name}")
    with ZipFile(notices) as archive:
        require(sorted(archive.namelist()) == manifest["notices"]["entries"], "Unexpected notice inventory.")
        require(archive.testzip() is None, "A notice did not match its ZIP checksum.")


def verify_windows_contents(executable: Path) -> None:
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(executable))
    files = {path.replace(chr(92), "/").lower() for path in archive.toc}
    require(any(path.endswith("/qwindows.dll") for path in files), "Windows Qt plugin is missing.")
    require("playwright/driver/node.exe" in files, "The Playwright driver is missing.")
    require(any(path.endswith("/chrome-headless-shell.exe") for path in files), "Bundled Chromium is missing.")
    require(not any(PurePosixPath(path).name.startswith("ffmpeg") and path.endswith(".exe") for path in files),
            "An unexpected FFmpeg executable was bundled.")
    pure = archive.open_embedded_archive(next(path for path in archive.toc if path.endswith(".pyz"))).toc
    require("yt_dlp.extractor.lazy_extractors" in pure, "yt-dlp's lazy extractor index is missing.")
    require("yt_dlp.extractor.generic" in pure, "yt-dlp's generic extractor is missing.")


def verify_macos_archive(artifact: Path, bundle: str) -> None:
    with ZipFile(artifact) as archive:
        entries = archive.infolist()
        links = set()
        for entry in entries:
            path = PurePosixPath(entry.filename)
            require(
                bool(path.parts) and path.parts[0] in {bundle, "__MACOSX"} and ".." not in path.parts
                and chr(92) not in entry.filename,
                "Unexpected macOS ZIP layout.",
            )
            if stat.S_ISLNK(entry.external_attr >> 16):
                destination = archive.read(entry).decode("utf-8")
                relative = posixpath.normpath(posixpath.join(str(path.parent), destination))
                require(relative.startswith(f"{bundle}/"), "A macOS ZIP symlink leaves the bundle.")
                links.add(path)
        for entry in entries:
            require(not links.intersection(PurePosixPath(entry.filename).parents), "A ZIP entry traverses a symlink.")


def extract(artifact: Path, target: Target, directory: Path) -> Path:
    if target is WINDOWS:
        executable = directory / artifact.name
        shutil.copy2(artifact, executable)
        verify_windows_contents(executable)
        return executable

    bundle = directory / target.bundle
    if target is MACOS:
        verify_macos_archive(artifact, target.bundle)
        subprocess.run(["ditto", "-x", "-k", str(artifact), str(directory)], check=True, timeout=120)
    else:
        with tarfile.open(artifact, "r:gz") as archive:
            members = archive.getmembers()
            require(all(PurePosixPath(member.name).parts[:1] == (target.bundle,) for member in members),
                    "Unexpected Linux archive layout.")
            archive.extractall(directory, members=members, filter="data")
        require((bundle / "_internal").is_dir(), "The Linux runtime directory is missing.")
    executable = bundle / target.program
    require(executable.is_file() and os.access(executable, os.X_OK), "The bundled executable is missing or not runnable.")
    if target is MACOS:
        with (bundle / "Contents" / "Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        for key in ("CFBundleShortVersionString", "CFBundleVersion"):
            require(info.get(key) == __version__, f"Unexpected macOS bundle version in {key}.")
        check = subprocess.check_output(["lipo", "-archs", str(executable)], text=True, timeout=10)
        require(check.strip() == "arm64", f"Unexpected macOS architecture: {check.strip()}")
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(bundle)], check=True, timeout=30)
        subprocess.run(["codesign", "-dv", "--verbose=2", str(bundle)], check=True, timeout=10)
    return executable


def environment(directory: Path, target: Target) -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "PYTHONHOME", "PYTHONPATH", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QT_QPA_PLATFORMTHEME",
        "PLAYWRIGHT_NODEJS_PATH", "PYINSTALLER_RESET_ENVIRONMENT",
    ):
        env.pop(name, None)
    runtime = directory / "runtime"
    runtime.mkdir()
    env["TMPDIR"] = str(runtime)
    if target is WINDOWS:
        env["TEMP"] = env["TMP"] = str(runtime)
        windows = Path(os.environ["SystemRoot"])
        env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(directory / "empty-browser-cache")
    env["QT_QPA_PLATFORM"] = target.qt_platform
    env["XDG_CONFIG_HOME"] = str(directory / "settings")
    return env


def kill_windows_tree(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/pid", str(pid), "/t", "/f"], capture_output=True, timeout=10,
    )


def check_gui(executable: Path, target: Target, directory: Path, env: dict[str, str]) -> None:
    log = directory / "qt-startup.log"
    with log.open("wb") as stream:
        process = subprocess.Popen(
            [str(executable)], cwd=directory, env={**env, "QT_DEBUG_PLUGINS": "1", "QT_FORCE_STDERR_LOGGING": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stream,
            start_new_session=target is not WINDOWS,
        )
        process_tree = None
        try:
            if target is WINDOWS and process.poll() is None:
                from skyte_tools.video_downloader.desktop.job_process import JobProcess

                process_tree = JobProcess(process.pid)
            deadline = monotonic() + STARTUP_SECONDS
            while monotonic() < deadline and process.poll() is None:
                output = log.read_text(encoding="utf-8", errors="replace")
                if any("loaded library" in line and target.qt_library in line for line in output.splitlines()):
                    # Give startup a chance to fail after the platform plugin loads.
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        print(f"GUI loaded Qt's {target.qt_platform} platform plugin.")
                        return
                    break
                sleep(0.1)
            raise RuntimeError(f"GUI did not stay up with Qt's {target.qt_platform} plugin:\n"
                               f"{log.read_text(encoding='utf-8', errors='replace')[-6000:]}")
        finally:
            if process_tree is not None:
                try:
                    if process_tree.active():
                        process_tree.terminate()
                    deadline = monotonic() + 10
                    while process_tree.active() and monotonic() < deadline:
                        sleep(0.05)
                    require(process_tree.active() == 0, "Could not reap the Windows GUI processes.")
                finally:
                    process_tree.close()
            elif process.poll() is None:
                if target is WINDOWS:
                    kill_windows_tree(process.pid)
                    if process.poll() is None:
                        process.kill()
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            process.wait(timeout=10)


def check_worker(executable: Path, directory: Path, env: dict[str, str]) -> None:
    from PySide6.QtCore import QCoreApplication, QProcess, QProcessEnvironment

    app = QCoreApplication([])
    worker_environment = QProcessEnvironment()
    for name, value in env.items():
        worker_environment.insert(name, value)
    cases = (
        (b'{"action":"inspect","url":"http://127.0.0.1/"}\n', "The destination resolves to a non-public address."),
        (b'{malformed\n', "The desktop job could not be started."),
    )
    for command, error in cases:
        worker = QProcess(app)
        worker.setWorkingDirectory(str(directory))
        worker.setProcessEnvironment(worker_environment)
        worker.start(str(executable), ["--worker"])
        try:
            require(worker.waitForStarted(STARTUP_SECONDS * 1000), worker.errorString())
            require(worker.write(command) == len(command), "Could not write the worker request.")
            worker.closeWriteChannel()
            require(worker.waitForFinished(STARTUP_SECONDS * 1000), "Worker did not finish in time.")
            stderr = bytes(worker.readAllStandardError())
            require(worker.exitCode() == 0 and worker.exitStatus() == QProcess.ExitStatus.NormalExit,
                    f"Worker failed: {stderr.decode(errors='replace')}")
            require(json.loads(bytes(worker.readAllStandardOutput())) == {"error": error}, "Unexpected worker result.")
            require(stderr == b"", "The worker produced unexpected stderr output.")
        finally:
            if worker.state() != QProcess.ProcessState.NotRunning:
                if os.name == "nt" and worker.processId():
                    kill_windows_tree(worker.processId())
                worker.kill()
                require(worker.waitForFinished(10_000), "Could not reap the worker.")
    print("Both worker requests returned the expected JSON through QProcess.")


def check_local_import(executable: Path, directory: Path, env: dict[str, str]) -> Path:
    import av

    source = directory.resolve() / "Browser fixture ü.mp4"
    with av.open(source, "w") as video:
        stream = video.add_stream("mpeg4", rate=24)
        video_context = stream.codec_context
        video_context.width = video_context.height = 16
        video_context.pix_fmt = "yuv420p"
        frame = av.VideoFrame(16, 16, "yuv420p")
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        video.mux(stream.encode(frame))
        video.mux(stream.encode(None))
    expected = source.read_bytes()
    stage = directory / "media"
    command = {"action": "import", "path": str(source), "stage": str(stage), "extension": ".mp4"}
    result = subprocess.run(
        [str(executable), "--worker"], cwd=directory, env=env, input=json.dumps(command).encode() + b"\n",
        capture_output=True, check=True, timeout=STARTUP_SECONDS,
    )
    require(json.loads(result.stdout) == {"downloaded": True}, "The frozen worker rejected the local video.")
    require(stage.read_bytes() == expected and source.read_bytes() == expected, "The local copy changed the video.")
    print("The frozen worker copied and validated the local MP4.")
    return source


def check_native_host(executable: Path, directory: Path, env: dict[str, str], video: Path) -> None:
    from PySide6.QtCore import QCoreApplication, QProcess, QProcessEnvironment

    from skyte_tools.video_downloader.desktop.browser_handoff import BrowserHandoff
    from skyte_tools.video_downloader.desktop.native_messaging import encode_frame

    app = QCoreApplication.instance() or QCoreApplication([])
    offers = []

    def offer(source, size):
        offers.append((source.path, size))
        return True

    handoff = BrowserHandoff(offer, app)
    require(handoff.start(), "Could not start the native host smoke pipe.")
    host = QProcess(app)
    host.setWorkingDirectory(str(directory))
    host_environment = QProcessEnvironment()
    for name, value in env.items():
        host_environment.insert(name, value)
    host.setProcessEnvironment(host_environment)
    message = encode_frame({"version": 1, "code": handoff.code, "path": str(video)})
    host.start(str(executable), ["chrome-extension://" + "a" * 32 + "/", "--parent-window=0"])
    deadline = monotonic() + STARTUP_SECONDS
    try:
        require(host.waitForStarted(STARTUP_SECONDS * 1000), host.errorString())
        require(host.write(message) == len(message), "Could not write the native host frame.")
        host.closeWriteChannel()
        while host.state() != QProcess.ProcessState.NotRunning and monotonic() < deadline:
            app.processEvents()
            host.waitForFinished(25)
        require(host.state() == QProcess.ProcessState.NotRunning, "The frozen native host timed out.")
        require(host.exitCode() == 0 and not bytes(host.readAllStandardError()), "The frozen native host failed.")
        require(bytes(host.readAllStandardOutput()) == encode_frame({"status": "received"}),
                "The frozen native host returned an unexpected frame.")
        require(offers == [(video, video.stat().st_size)] and handoff.code is None,
                "The native host did not deliver exactly one offer.")
    finally:
        handoff.close()
        if host.state() != QProcess.ProcessState.NotRunning:
            kill_windows_tree(host.processId())
            host.kill()
            require(host.waitForFinished(10_000), "Could not reap the frozen native host.")
    print("The frozen Windows native host delivered one framed offer to the local pipe.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, required=True)
    artifact = parser.parse_args().artifact.resolve(strict=True)
    target = native_target()
    require(artifact.name == target.file, f"Expected the native artifact {target.file}.")
    require(target is not LINUX or bool(os.environ.get("DISPLAY")), "Run the Linux smoke with xvfb-run -a.")
    verify_inventory(artifact)
    work = TemporaryDirectory(prefix="Video Downloader smoke ")
    try:
        directory = Path(work.name)
        executable = extract(artifact, target, directory)
        env = environment(directory, target)
        check_gui(executable, target, directory, env)
        check_worker(executable, directory, env)
        video = check_local_import(executable, directory, env)
        if target is WINDOWS:
            check_native_host(executable, directory, env, video)
    finally:
        deadline = monotonic() + 5
        while True:
            try:
                work.cleanup()
                break
            except PermissionError as error:
                # Windows can briefly retain handles after the onefile process tree exits.
                if getattr(error, "winerror", None) not in {5, 32} or monotonic() >= deadline:
                    raise
                sleep(0.1)


if __name__ == "__main__":
    main()
