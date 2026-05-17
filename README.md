# droidcam-whip

Push video from the DroidCam phone app directly to a remote WebRTC WHIP endpoint, without OBS.

The app connects to DroidCam over TCP, reads DroidCam's binary video stream, feeds the encoded frames to FFmpeg over stdin, and lets FFmpeg publish the result to WHIP or RTSP.

## Architecture

```text
Phone (DroidCam app, TCP :4747)
    |
    | HTTP GET /v5/video/avc/1280x720/port/0/os/linux/obs//client//hdr/0/nonce/5912/
    | Response: HTTP headers, then 12-byte header + encoded video payload per frame
    v
droidcam-whip.py
    |
    | 1. Connect TCP to phone IP:4747
    | 2. Send DroidCam video request
    | 3. Skip HTTP response headers
    | 4. Read PTS and frame length
    | 5. Read encoded video payload
    | 6. Pipe frames to FFmpeg stdin
    | 7. FFmpeg copies or encodes H.264
    | 8. FFmpeg publishes to WHIP or RTSP
    v
Remote server (deep-live-cam-remote, MediaMTX, or any compatible endpoint)
```

## Prerequisites

- Python 3.8 or newer
- FFmpeg installed and available in `PATH`
- DroidCam phone app
- A WHIP endpoint, or an RTSP server such as MediaMTX
- Phone and computer on the same WiFi for initial testing

No Python packages are required. The script uses only the Python standard library.

## Installation

```bash
git clone https://github.com/soMallawa/droidcam-whip.git
cd droidcam-whip
python3 droidcam-whip.py --help
```

## Usage

Direct WHIP publish, requesting H.264 from DroidCam and copying it through FFmpeg:

```bash
python3 droidcam-whip.py 192.168.1.50 http://server:8889/cam_in/whip
```

Publish to RTSP instead:

```bash
python3 droidcam-whip.py 192.168.1.50 rtsp://server:8554/cam_in --output rtsp
```

Use MJPEG input and re-encode to H.264:

```bash
python3 droidcam-whip.py 192.168.1.50 http://server:8889/cam_in/whip --format mjpg --bitrate 4000k
```

Force a specific hardware encoder:

```bash
python3 droidcam-whip.py 192.168.1.50 http://server:8889/cam_in/whip --hw-accel nvenc
```

Force software encoding:

```bash
python3 droidcam-whip.py 192.168.1.50 http://server:8889/cam_in/whip --hw-accel none --no-copy-video
```

Useful options:

```text
--port PORT                 DroidCam TCP port, default 4747
--format avc|mjpg|hevc      DroidCam video format, default avc
--width WIDTH               Requested width, default 1280
--height HEIGHT             Requested height, default 720
--bitrate BITRATE           Output bitrate when encoding, default 4000k
--hw-accel auto|nvenc|qsv|amf|vaapi|none
--output whip|rtsp|raw      Output mode, default whip
--no-copy-video             Re-encode AVC input instead of stream copying
--no-skip-config            Write codec config packets to FFmpeg stdin
```

## Phone Setup

1. Install DroidCam on the phone.
2. Connect the phone and computer to the same WiFi network.
3. Open the DroidCam app and note the phone IP address.
4. Make sure the app is waiting for a connection.
5. Run `droidcam-whip.py` using that phone IP.

Start on the same WiFi before trying VPNs, port forwards, or a remote network.

## Server Setup

This project can publish to any endpoint FFmpeg can write to. For a remote WHIP ingest server, see:

https://github.com/soMallawa/deep-live-cam-remote

MediaMTX is also useful for local testing because it supports RTSP and WHIP-style workflows:

```bash
python3 droidcam-whip.py 192.168.1.50 rtsp://server:8554/cam_in --output rtsp
```

## How The DroidCam Stream Is Read

The script sends a request like:

```text
GET /v5/video/avc/1280x720/port/0/os/linux/obs//client//hdr/0/nonce/5912/
```

After the HTTP response headers, DroidCam sends a repeated binary frame format:

```text
12-byte header:
  bytes 0-7   PTS, uint64, big-endian
  bytes 8-11  payload length, uint32, big-endian

payload:
  encoded video data
```

For H.264 and H.265, `PTS=0` is a codec config packet such as SPS/PPS. For MJPEG, each regular frame is a complete JPEG image.

## Troubleshooting

### Connection refused

- Confirm the DroidCam app is open and waiting for a connection.
- Check that the phone IP is correct.
- Verify the port, usually `4747`.
- Make sure phone and computer are on the same network.

### No video reaches the server

- Run with `--ffmpeg-loglevel info` to see FFmpeg output.
- Test RTSP first with `--output rtsp` if your WHIP server is uncertain.
- Confirm the WHIP URL is an ingest URL, not a playback URL.
- Check whether your FFmpeg build supports the output format you are using.

### Wrong IP address

Phone IPs change between WiFi networks. Reopen the DroidCam app and use the address shown there.

### Firewall issues

- Allow outbound TCP from the computer to the phone on port `4747`.
- Allow outbound TCP from the computer to your WHIP or RTSP server.
- If the server is remote, verify cloud firewall and router rules.

### H.264 config or SPS/PPS errors

By default, codec config packets are written to FFmpeg before video frames. If you need to experiment with handling config packets, use `--no-skip-config`; the flag is included for compatibility with workflows that explicitly want FFmpeg to see codec initialization data.

### Latency is too high

- Prefer `--format avc`, which can avoid re-encoding.
- Keep `--output whip` when your server supports it.
- Reduce resolution or bitrate.
- Use a hardware encoder only when re-encoding is required.
