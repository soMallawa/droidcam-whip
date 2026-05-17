#!/usr/bin/env python3
"""
Receive encoded video from a DroidCam phone app and push it to a WHIP or RTSP
endpoint through FFmpeg.
"""

import argparse
import os
import random
import signal
import socket
import struct
import subprocess
import sys
import time


HEADER_SIZE = 12
MAX_FRAME_SIZE = 16 * 1024 * 1024
HTTP_HEADER_LIMIT = 64 * 1024
NONCE = 5912

SHUTDOWN = False


def handle_signal(signum, frame):
    global SHUTDOWN
    SHUTDOWN = True


def eprint(*args):
    print(*args, file=sys.stderr, flush=True)


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("socket closed")
        data.extend(chunk)
    return bytes(data)


def read_http_headers(sock):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("socket closed before HTTP response headers")
        data.extend(chunk)
        if len(data) > HTTP_HEADER_LIMIT:
            raise ConnectionError("HTTP response headers exceeded 64 KiB")

    header_blob, leftover = data.split(b"\r\n\r\n", 1)
    lines = header_blob.decode("iso-8859-1", errors="replace").split("\r\n")
    status = lines[0] if lines else ""
    if status and not status.startswith("HTTP/"):
        eprint("warning: DroidCam response did not start with an HTTP status line")
    elif status and " 200 " not in status:
        eprint(f"warning: DroidCam returned {status}")
    return leftover


def build_droidcam_request(args):
    path = (
        f"/v5/video/{args.format}/{args.width}x{args.height}/port/0/"
        f"os/linux/obs//client//hdr/0/nonce/{NONCE}/"
    )
    return (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {args.phone_ip}:{args.port}\r\n"
        "User-Agent: droidcam-whip/0.1\r\n"
        "Accept: */*\r\n"
        "Connection: keep-alive\r\n"
        "\r\n"
    ).encode("ascii")


def has_start_code(data):
    return data.startswith(b"\x00\x00\x00\x01") or data.startswith(b"\x00\x00\x01")


def looks_length_prefixed(data):
    if len(data) < 5 or has_start_code(data):
        return False
    nal_len = struct.unpack(">I", data[:4])[0]
    return 0 < nal_len <= len(data) - 4


def normalize_nal_payload(data):
    """Keep Annex B and AVCC payloads unchanged; prefix single raw NAL payloads."""
    if has_start_code(data) or looks_length_prefixed(data):
        return data
    return struct.pack(">I", len(data)) + data


def detect_hw_encoder(requested):
    if requested != "auto":
        return requested

    candidates = [
        ("nvenc", "h264_nvenc"),
        ("qsv", "h264_qsv"),
        ("amf", "h264_amf"),
        ("vaapi", "h264_vaapi"),
    ]
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
    except OSError:
        return "none"

    encoders = result.stdout
    for accel, encoder in candidates:
        if encoder in encoders:
            return accel
    return "none"


def encoder_args(args, input_is_h264):
    if input_is_h264 and args.copy_video:
        return ["-c:v", "copy"]

    accel = detect_hw_encoder(args.hw_accel)
    if accel == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll", "-b:v", args.bitrate]
    if accel == "qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast", "-b:v", args.bitrate]
    if accel == "amf":
        return ["-c:v", "h264_amf", "-quality", "speed", "-b:v", args.bitrate]
    if accel == "vaapi":
        return [
            "-vaapi_device",
            args.vaapi_device,
            "-vf",
            "format=nv12,hwupload",
            "-c:v",
            "h264_vaapi",
            "-b:v",
            args.bitrate,
        ]
    return [
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-tune",
        "zerolatency",
        "-b:v",
        args.bitrate,
    ]


def build_ffmpeg_cmd(args):
    input_format = {"avc": "h264", "hevc": "hevc", "mjpg": "mjpeg"}[args.format]
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        args.ffmpeg_loglevel,
        "-fflags",
        "nobuffer",
        "-flags",
        "low_delay",
        "-flags2",
        "+showall",
        "-f",
        input_format,
        "-i",
        "-",
        "-an",
    ]

    input_is_h264 = args.format == "avc"
    cmd.extend(encoder_args(args, input_is_h264))

    if args.output == "whip":
        cmd.extend(
            [
                "-f",
                "webm",
                "-content_type",
                "video/webm",
                "-method",
                "POST",
                args.whip_url,
            ]
        )
    elif args.output == "rtsp":
        cmd.extend(["-f", "rtsp", "-rtsp_transport", "tcp", args.whip_url])
    else:
        cmd.append(args.whip_url)

    return cmd


def start_ffmpeg(args):
    cmd = build_ffmpeg_cmd(args)
    eprint("starting FFmpeg:")
    eprint(" ".join(cmd))
    try:
        return subprocess.Popen(cmd, stdin=subprocess.PIPE)
    except FileNotFoundError:
        eprint("error: ffmpeg was not found in PATH")
        sys.exit(127)


class FrameSource:
    def __init__(self, sock, leftover):
        self.sock = sock
        self.buffer = bytearray(leftover)

    def read(self, size):
        while len(self.buffer) < size:
            chunk = self.sock.recv(size - len(self.buffer))
            if not chunk:
                raise ConnectionError("socket closed")
            self.buffer.extend(chunk)
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data


def connect_droidcam(args):
    eprint(f"connecting to DroidCam at {args.phone_ip}:{args.port}")
    sock = socket.create_connection((args.phone_ip, args.port), timeout=args.connect_timeout)
    sock.settimeout(args.read_timeout)
    sock.sendall(build_droidcam_request(args))
    leftover = read_http_headers(sock)
    eprint("DroidCam video stream connected")
    return sock, FrameSource(sock, leftover)


def stream_once(args):
    ffmpeg = start_ffmpeg(args)
    sock = None
    frames = 0
    bytes_in = 0
    last_stats = time.monotonic()
    config_seen = False

    try:
        sock, source = connect_droidcam(args)

        while not SHUTDOWN:
            header = source.read(HEADER_SIZE)
            pts = struct.unpack(">Q", header[:8])[0]
            frame_length = struct.unpack(">I", header[8:])[0]
            if frame_length == 0:
                raise ConnectionError("DroidCam sent zero-length frame")
            if frame_length > MAX_FRAME_SIZE:
                raise ConnectionError(f"DroidCam frame too large: {frame_length} bytes")

            payload = source.read(frame_length)
            bytes_in += frame_length

            if ffmpeg.poll() is not None:
                raise BrokenPipeError(f"FFmpeg exited with status {ffmpeg.returncode}")
            if ffmpeg.stdin is None:
                raise BrokenPipeError("FFmpeg stdin is closed")

            if args.format == "mjpg":
                if pts == 0:
                    continue
                ffmpeg.stdin.write(payload)
            elif pts == 0:
                config_seen = True
                if not args.skip_config:
                    ffmpeg.stdin.write(payload)
            else:
                if not config_seen and args.format in ("avc", "hevc"):
                    eprint("warning: video frame arrived before codec config packet")
                    config_seen = True
                ffmpeg.stdin.write(normalize_nal_payload(payload))

            ffmpeg.stdin.flush()

            if pts != 0:
                frames += 1
            now = time.monotonic()
            if now - last_stats >= 5:
                fps = frames / (now - last_stats)
                mbps = (bytes_in * 8 / 1_000_000) / (now - last_stats)
                eprint(f"input: {fps:.1f} fps, {mbps:.2f} Mbit/s")
                frames = 0
                bytes_in = 0
                last_stats = now
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if ffmpeg.stdin is not None:
            try:
                ffmpeg.stdin.close()
            except OSError:
                pass
        if SHUTDOWN:
            ffmpeg.terminate()
        try:
            ffmpeg.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ffmpeg.kill()
            ffmpeg.wait()


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Push DroidCam video directly to a WHIP or RTSP endpoint using FFmpeg."
    )
    parser.add_argument("phone_ip", help="Phone IP address shown by the DroidCam app")
    parser.add_argument("whip_url", help="WHIP, RTSP, or raw FFmpeg output URL")
    parser.add_argument("--port", type=int, default=4747, help="DroidCam TCP port")
    parser.add_argument("--format", choices=("avc", "mjpg", "hevc"), default="avc")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--bitrate", default="4000k", help="Output bitrate when encoding")
    parser.add_argument(
        "--hw-accel",
        choices=("auto", "nvenc", "qsv", "amf", "vaapi", "none"),
        default="auto",
        help="Hardware H.264 encoder to use when encoding",
    )
    parser.add_argument(
        "--no-skip-config",
        action="store_false",
        dest="skip_config",
        help="Write codec config packets to FFmpeg stdin",
    )
    parser.set_defaults(skip_config=False)
    parser.add_argument(
        "--output",
        choices=("whip", "rtsp", "raw"),
        default="whip",
        help="FFmpeg output mode. raw appends only the URL after encoder args.",
    )
    parser.add_argument(
        "--no-copy-video",
        action="store_false",
        dest="copy_video",
        help="Re-encode AVC input instead of copying it",
    )
    parser.set_defaults(copy_video=True)
    parser.add_argument("--connect-timeout", type=float, default=10.0)
    parser.add_argument("--read-timeout", type=float, default=15.0)
    parser.add_argument("--ffmpeg-loglevel", default="warning")
    parser.add_argument("--vaapi-device", default="/dev/dri/renderD128")
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    backoff = 1.0
    while not SHUTDOWN:
        try:
            stream_once(args)
            backoff = 1.0
        except KeyboardInterrupt:
            break
        except Exception as exc:
            if SHUTDOWN:
                break
            jitter = random.uniform(0, 0.25)
            delay = min(backoff, 30.0) + jitter
            eprint(f"stream failed: {exc}")
            eprint(f"reconnecting in {delay:.1f}s")
            time.sleep(delay)
            backoff = min(backoff * 2, 30.0)

    eprint("shutdown complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
