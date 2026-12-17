"""Synthetic video and track fixtures shared across downloader tests."""

from fractions import Fraction
import io


def make_video(format_name, options=None):
    import av

    data = io.BytesIO()
    with av.open(data, mode="w", format=format_name, options=options) as output:
        if format_name == "webm":
            stream = output.add_stream("libvpx", rate=25)
            audio_codec = "libopus"
        else:
            stream = output.add_stream("h264", rate=25, options={"preset": "ultrafast", "tune": "zerolatency"})
            audio_codec = "aac"
        video_context = stream.codec_context
        video_context.width = video_context.height = 32
        video_context.pix_fmt = "yuv420p"
        audio = output.add_stream(audio_codec, rate=48000)
        audio.codec_context.layout = "mono"
        for _ in range(3):
            frame = av.VideoFrame(32, 32, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes([128]) * plane.buffer_size)
            samples = av.AudioFrame(format="fltp", layout="mono", samples=1024)
            samples.sample_rate = 48000
            samples.planes[0].update(bytes(samples.planes[0].buffer_size))
            output.mux(stream.encode(frame))
            output.mux(audio.encode(samples))
        output.mux(stream.encode())
        output.mux(audio.encode())
    return data.getvalue()


def make_track(kind, *, fragmented=False, offset=0):
    import av

    data = io.BytesIO()
    options = {"movflags": "empty_moov+frag_keyframe+default_base_moof"} if fragmented else None
    with av.open(data, mode="w", format="mp4", options=options) as output:
        if kind == "video":
            stream = output.add_stream("h264", rate=25, options={"preset": "ultrafast", "tune": "zerolatency"})
            video_context = stream.codec_context
            video_context.width = video_context.height = 32
            video_context.pix_fmt = "yuv420p"
        else:
            stream = output.add_stream("aac", rate=48000)
            stream.codec_context.layout = "mono"
        for i in range(10):
            if kind == "video":
                frame = av.VideoFrame(32, 32, "yuv420p")
                for plane in frame.planes:
                    plane.update(bytes([128]) * plane.buffer_size)
                frame.pts = i + offset
                frame.time_base = Fraction(1, 25)
            else:
                frame = av.AudioFrame(format="fltp", layout="mono", samples=1024)
                frame.sample_rate = 48000
                frame.planes[0].update(bytes(frame.planes[0].buffer_size))
                frame.pts = i * 1024 + offset
                frame.time_base = Fraction(1, 48000)
            output.mux(stream.encode(frame))
        output.mux(stream.encode())
    return data.getvalue()
