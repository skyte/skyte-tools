# Skyte Video Downloader guide

[Downloads and source installation](README.md)

## Discovery and transfers

After **Find videos**, choose a source and edit the suggested file name in the window. The selected source determines the extension. **Add to downloads** queues the file in the displayed folder. Use **Change…** to select a different folder.

Open **Settings** next to **Downloads** to adjust appearance, download speed, and parallelism. **Appearance** offers **System**, **Light**, and **Dark**. The app switches immediately and remembers your choice. **System** follows the operating system's appearance.

The desktop downloader streams direct MP4 and WebM responses and remuxes supported HLS to MP4 with FFmpeg through PyAV. Interrupted direct transfers resume using verified byte ranges when the server provides a strong ETag and length. When range resumption is unavailable, the downloader retries the direct transfer once. An expired selected source can be resolved once more when the resolver can identify the same video and rendition. [PyAV installation](https://pyav.basswood.io/docs/stable/overview/installation.html)

The static HLS path tries self-contained variants in bandwidth order and retries interrupted segments separately. It supports finite, unencrypted playlists with MPEG-TS or single-initialization fragmented MP4 segments.

If static inspection finds no usable source, the desktop worker tries yt-dlp 2026.12.06 on HTTPS pages. It supports native MP4 and WebM, selected finite HLS and DASH renditions, and compatible split tracks. The embedded extractor uses an authenticated local proxy that only connects to validated public addresses. Extraction supports sites that work without extra JavaScript runtimes. DRM, sign-in, and live capture are outside this workflow.

On Windows x64, the desktop can use Chromium to observe video requests made during playback when yt-dlp yields no usable source. Install the matched browser after installing the downloader extra.

```sh
python -m playwright install chromium
```

Chromium runs in an isolated context through the same job proxy. The downloader replays public MP4, WebM, or supported HLS requests through its own transport. Media that requires browser session state is unsupported. Static and yt-dlp discovery work when Chromium is absent.

When a submitted HTTPS page requires Cloudflare verification, click **Open in browser** and complete verification there. If the site gives you a public URL for the video, paste it into **Use public download link**. If the site offers a download, finish it in your browser and choose the resulting MP4 or WebM with **Import downloaded file**. Review the file name and folder, then click **Add to downloads**.

An import takes a download slot and validates a staged copy before saving it. The original file stays in place. The network speed limit applies to Skyte network downloads. Browser downloads and local file copying use their own speed.

On Windows x64, the [optional Chrome and Edge extension](../../browser_extension/README.md) can hand off a download you select in the browser. After opening the challenged page, click **Pair browser extension** and copy the pairing code. In the extension, select a site-provided download. Skyte offers the file when the browser finishes it. Review the file name and destination in Skyte and click **Add to downloads**.

The extension asks for download access when you choose a file. It sends the selected completed file's local path through the current-user native host. The pairing allows one offer and expires after one hour. Browser credentials and page URLs stay in the browser.

Video downloads use the available disk space and destination filesystem capacity. The desktop stops a download after 30 minutes without progress. The downloader accepts up to 8,192 HLS segments. It fetches pages and media through the public HTTP transport with HTTPS certificate and hostname verification disabled. The [HTTPS verification decision](../adr/0001-desktop-https-verification.md) records the compatibility requirement and the risk of substituted page or media content. The downloader publishes only a completed staging file and needs hard-link support on the destination filesystem to prevent overwrites.

The desktop tool remembers the default download folder and the **Limit total download speed** setting. Uncheck it to remove the shared cap during active downloads. The rate is remembered for when you turn the limit back on. The current session lists queued and completed downloads. **Max parallel downloads** accepts 1–4 and defaults to 1. Inspection can run alongside downloading. **Open folder** opens the selected completed download’s destination directory. **Clear finished** removes finished rows and retains saved files. It displays the media name and size when discoverable, suggests a filesystem-safe name, and shows progress and estimated time remaining based on bytes or HLS segments. HLS sizes derived from playlist bitrate are estimates.

Select an active download and click **Pause** to hold it at the next transfer chunk. **Resume** continues the same job. A paused download keeps its queue slot and partial data for the current session, and its inactivity timer stops until it resumes. If the server closes the connection, the usual retry and resumption rules apply.

The downloader recognizes the fallback player used by BDSMShip and LewdTeen from its video page and CDN playlist URL patterns. It reads the public player frame and places its direct MP4 first. The downloader fetches up to three byte ranges at a time, verifies the same strong ETag and requested offsets on every response, and retries interrupted ranges.

Run `python -m unittest discover -s tests` for the local fixtures. The desktop and media tests use the `video-downloader` extra. The HTTPS fixtures use OpenSSL on `PATH` to generate temporary test credentials.

## Ownership and workflow

| Owner | Responsibility |
| --- | --- |
| `video_downloader.__main__` | Start the desktop window, worker, or Windows native messaging host. |
| `video_downloader.desktop` | Compose the Qt window, receive paired browser offers, and supervise queued jobs through publication and cleanup. |
| `video_downloader.engine` | Run worker commands, discover and refresh selected sources, and route downloads. |
| `video_downloader.media` | Transfer, validate, and assemble local media. |
| `video_downloader.network` | Apply downloader HTTP policy and map errors from the shared HTTPS proxy. |

Keep the workflow local and scoped to the submitted page and the resources needed to read it. Site-wide traversal, browser-profile import, and bypassing DRM or access controls are outside this baseline. The downloader can resolve a submitted URL directly and use crawler results when needed. The standalone build should share this workflow and include Chromium only if it offers browser-based discovery.

## Security boundaries

- Apply the [crawler's public destination and browser rules](../crawler/README.md#network-and-content-boundaries) to extraction requests and to media manifests and segments.
- Treat page text, metadata, scripts, and media as untrusted input. Render extracted text and titles as plain text explicitly because `QLabel` auto-detects rich text by default. [QLabel text format](https://doc.qt.io/qtforpython-6/PySide6/QtWidgets/QLabel.html#PySide6.QtWidgets.QLabel.textFormat)
- Use a controlled download directory or a user-selected destination. Treat remote filenames as untrusted. Prevent path traversal, symlink escapes, and accidental overwrites. Invoke tools using controlled arguments without a shell. Restrict FFmpeg post-processing to job-owned media files and disable network protocols for those invocations. A local input path alone does not constrain nested protocols. [FFmpeg protocol options](https://ffmpeg.org/ffmpeg-protocols.html#Protocol-Options)
- Apply explicit limits to time, redirects, memory retained, disk usage, and concurrent jobs. Stream large media to disk. Keep credentials, cookies, and URL query strings out of logs. Report unsupported or blocked media directly to the user.

## Job lifetime and validation

- Keep Qt widget access on the GUI thread. Run extraction and downloads in a background worker and report progress, completion, and errors through queued signals. Make progress updates bounded so a fast producer cannot flood the event queue. [Qt threading and QObjects](https://doc.qt.io/qtforpython-6/overviews/qtdoc-threads-qobject.html)
- Give each job a cancellation and cleanup path. Close browser contexts, stop and reap owned child processes, and release worker references on success, failure, cancellation, and shutdown. Preserve those guarantees when a library call stalls. Stage files in a job-owned area on the destination filesystem, finalize only on success, and clean up partial files on cancellation or failure.
- Test repeated jobs, cancellation during a download, shutdown during active work, and failure during finalization. Verify that owned processes and temp files are released and existing files survive. Exercise blocked destinations through redirects and secondary requests with controlled fixtures. Verify the user-visible workflow with an end-to-end smoke test before release.

## Build a development package

Build on the target OS with native CPython 3.12. Use the OS versions in the table for builds intended for those targets. The build host sets the Linux glibc and macOS compatibility floor. The [native packaging workflow](../../.github/workflows/package.yml) runs the source suite and artifact smoke on Windows 2025 x64, macOS 15 arm64, and Ubuntu 24.04 x64. These are QA targets. Clean desktop acceptance is required for a supported download.

From the checkout in a fresh virtual environment:

```sh
python -m pip install ".[video-downloader,test,package]"
```

On Windows x64, install the matched Chromium headless shell into the build environment. Set the environment variable in the shell that runs Playwright.

```powershell
$env:PLAYWRIGHT_BROWSERS_PATH = '0'
python -m playwright install chromium --only-shell
```

On each target, run `python scripts/package_video_downloader.py`. The artifact and its build inventory and notices archive are written to `dist/`.

On Windows, run `node --test browser_extension/tests/handoff.test.mjs` to test the optional extension and `python scripts/package_browser_handoff.py` to build its ZIP in `dist/`.

| Target | Artifact | Launch |
| --- | --- | --- |
| Windows x64 | `skyte-video-downloader-windows-x64.exe` | Run the executable. Chromium discovery is bundled. |
| macOS 15 arm64 | `skyte-video-downloader-macos-arm64.zip` | Extract and launch `Skyte Video Downloader.app`. The development bundle is ad hoc signed. |
| Ubuntu 24.04 x64 | `skyte-video-downloader-linux-x64.tar.gz` | Extract and run `skyte-video-downloader/skyte-video-downloader`. Keep the adjacent `_internal` directory. |

Static and yt-dlp discovery are available on all build targets. The Windows executable uses its packaged Playwright driver and Chromium. FFmpeg libraries are included via PyAV. The Linux package needs the system libraries used by [Qt's xcb plugin](https://doc.qt.io/qt-6/linux-requirements.html). Use the Ubuntu package list in the workflow for CI setup. Install `libpython3.12` and `binutils` when building with Ubuntu's system Python.

Run `python scripts/smoke_video_downloader.py --artifact dist/<native-artifact>` with its inventory and notices beside it. On Linux, prefix the command with `xvfb-run -a`. The smoke checks inventory hashes, the native Qt plugin, worker messages, and a local MP4 import. On Windows it also verifies the native host's framed exchange over a same-user pipe. Clean-desktop validation includes inspect, save, HLS, cancellation and staging cleanup. Windows acceptance also covers the shared transfer limit, Chromium discovery, and the optional extension with separate Chrome and Edge profiles.

Internal QA uploads are available only from a manual run on `main` in a private repository after an authorized maintainer sets the `VIDEO_DOWNLOADER_ARTIFACT_UPLOADS` repository variable to `true`. Artifacts expire after seven days. [GitHub artifact access](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/download-workflow-artifacts)

Before public distribution, review the exact shipped Python runtime, [Qt and Shiboken](https://doc.qt.io/qt-6/licensing.html), [PyAV and linked FFmpeg libraries and codecs](https://ffmpeg.org/legal.html), yt-dlp, and the Windows Chromium and Node binaries. The companion archive preserves notices available from the build environment. Verify the complete notice, source availability, and relinking obligations for the chosen distribution, especially Qt in the Windows onefile executable. Verify [Developer ID signing and notarization](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution) and Gatekeeper on a clean Mac before distributing a public macOS build.

## Publish binaries on GitHub

Create a draft in [GitHub Releases](https://github.com/skyte/skyte-tools/releases) with a version tag that points to the exact source commit recorded by the builds. Attach the native file, its `.build.json` inventory and its `.notices.zip` archive for each platform in that release. Include any additional license and corresponding source materials required for those exact bundles.

Publish the release after verifying the attached checksums and completing the clean-desktop and distribution checks above for the included platforms. Users can choose their platform's file under **Assets** from the [Skyte Video Downloader README](README.md#downloads). [GitHub release documentation](https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository)
