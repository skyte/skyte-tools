# Skyte Video Downloader

Find and save videos from public web pages.

[Features](#features) · [Downloads](#downloads) · [Screenshot](#screenshot) · [Build from source](#build-from-source)

## Features

- Save MP4, WebM, and supported on-demand HLS streams.
- Run up to four queued downloads in parallel with a shared speed limit.
- Find sources through static discovery and yt-dlp. Windows x64 also offers Chromium-based discovery.
- Continue a challenged download in your browser and import the finished video.

## Downloads

[Download from GitHub Releases](https://github.com/skyte/skyte-tools/releases)

Open a published release and choose the file for your platform under **Assets**.

| Platform | File |
| --- | --- |
| Windows x64 | `skyte-video-downloader-windows-x64.exe` |
| macOS 15 arm64 | `skyte-video-downloader-macos-arm64.zip` |
| Ubuntu 24.04 x64 | `skyte-video-downloader-linux-x64.tar.gz` |

On Windows x64, the optional `skyte-browser-handoff-windows-x64.zip` adds download handoff from Chrome or Edge. See the [extension setup](../../browser_extension/README.md).

If a release does not provide a binary for your platform, see [Build from source](#build-from-source).

Download only content you have permission to download or that applicable law allows you to copy. Respect the site's applicable terms and technical protections.

The desktop accepts HTTPS sources with invalid server certificates. See the [downloader guide](guide.md#discovery-and-transfers) for platform requirements and download behavior.

## Screenshot

![Skyte Video Downloader showing an MP4 source and a completed download](../images/video-downloader.png)

## Build from source

Use Python 3.12 or newer in a desktop environment.

```sh
python -m pip install ".[video-downloader]"
python -m skyte_tools.video_downloader
```

On Windows x64, run `python -m playwright install chromium` to enable browser discovery from source.

[Native build instructions](guide.md#build-a-development-package) · [Development and tests](../engineering.md)

The project code uses the [MIT License](../../LICENSE).

[Support this project on Ko-fi](https://ko-fi.com/skyte)
