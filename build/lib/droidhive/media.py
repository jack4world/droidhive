"""Pictures and video, prepared on the phone.

A model that can see does not need a 12-megapixel photo or a whole video. It
needs a small JPEG, or a handful of frames. Shrinking pictures and pulling
frames out of video is exactly the kind of work a pile of phones is good at,
so it happens here, on the worker, with ffmpeg (Termux: pkg install ffmpeg).
Only the small JPEGs travel on to the model.

A media reference is either
    http(s)://...   the phone downloads it itself (needs --allow-net)
    anything else   a path below the coordinator's --media-root, fetched in pieces
Sound is not handled: speech needs a speech model, which is not part of this.
"""
import base64
import json
import math
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from .protocol import HiveError

CHUNK = 2 * 1024 * 1024
MAX_BYTES = 300 * 1024 * 1024
IMAGE_SIDE, FRAME_SIDE, FRAMES, MAX_FRAMES = 768, 512, 4, 16
_PLAYLISTS = (b"#EXTM3U", b"ffconcat", b"<?xml", b"<svg", b"[playlist]", b"v=0")


class MediaError(Exception):
    """This one file could not be used. The rest of the chunk carries on."""


def available():
    """Can this phone do picture and video work? DROIDHIVE_NO_MEDIA=1 says no regardless."""
    return bool(not os.environ.get("DROIDHIVE_NO_MEDIA") and shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _why(err):
    """The last thing ffmpeg said, without the file path in front of it."""
    line = err.splitlines()[-1] if err else ""
    return f"（{line.rsplit(': ', 1)[-1][:80]}）" if line else ""


def is_url(ref):
    return str(ref).startswith(("http://", "https://"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):      # a redirect could point into the home network
        return None


def _download(url, dest, max_bytes):
    from .agent.tools import _public_host
    u = urllib.parse.urlparse(url)
    if not u.hostname or not _public_host(u.hostname):
        raise MediaError("地址是内网或无法解析，已拒绝下载")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "droidhive/0.1"}), timeout=30) as r, \
                open(dest, "wb") as f:
            n = 0
            while True:
                b = r.read(256 * 1024)
                if not b:
                    return n
                n += len(b)
                if n > max_bytes:
                    raise MediaError(f"文件超过 {max_bytes // 2 ** 20} MB 上限")
                f.write(b)
    except urllib.error.HTTPError as e:
        raise MediaError(f"下载失败：HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        raise MediaError(f"下载失败：{e}")


def fetch(ref, dest, http=None, caps=(), max_bytes=MAX_BYTES):
    """Bring the file to this phone. -> size in bytes"""
    ref = str(ref)
    if is_url(ref):
        if "net" not in caps:
            raise MediaError("这台手机没有开启联网下载（--allow-net）")
        return _download(ref, dest, max_bytes)
    if http is None:
        raise MediaError("没有可用的协调器连接来取文件")
    n = 0
    with open(dest, "wb") as f:
        while True:
            try:
                r = http.post("/blob", {"path": ref, "offset": n, "length": CHUNK}, timeout=120)
            except HiveError as e:
                if e.code in ("not_found", "forbidden", "no_media_root", "too_large"):
                    raise MediaError({"not_found": "协调器的媒体目录里没有这个文件",
                                      "forbidden": "路径不在协调器的媒体目录之内",
                                      "no_media_root": "协调器启动时没有指定 --media-root",
                                      "too_large": "文件超过大小上限"}[e.code])
                raise                         # network trouble: let the task be retried
            if r["size"] > max_bytes:
                raise MediaError(f"文件超过 {max_bytes // 2 ** 20} MB 上限")
            data = base64.b64decode(r["data"])
            f.write(data)
            n += len(data)
            if n >= r["size"] or not data:
                return n


def _run(argv, timeout=120):
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise MediaError("ffmpeg 处理超时")
    except OSError:
        raise MediaError("这台手机没有 ffmpeg（Termux 里执行 pkg install ffmpeg）")
    return p.returncode, p.stdout, p.stderr.decode("utf-8", "replace")[-300:].strip()


def _refuse_playlists(path):
    """A 'video' that is really a playlist would make ffmpeg open other files or URLs."""
    with open(path, "rb") as f:
        head = f.read(64).lstrip()
    if not head:
        raise MediaError("文件是空的")
    if head.startswith(_PLAYLISTS):
        raise MediaError("不是图片或视频文件")


def probe(path):
    """-> {duration (seconds or None), width, height}"""
    code, out, err = _run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "v:0",
                           "-show_entries", "format=duration:stream=width,height,duration", "-of", "json", path], 60)
    try:
        d = json.loads(out or b"{}")
        s = (d.get("streams") or [{}])[0]
        if code or "width" not in s:
            raise ValueError
    except ValueError:
        raise MediaError("无法识别为图片或视频" + _why(err))
    dur = None
    for v in (d.get("format", {}).get("duration"), s.get("duration")):
        try:
            if float(v) > 0:
                dur = float(v)
                break
        except (TypeError, ValueError):
            pass
    return {"duration": dur, "width": int(s["width"]), "height": int(s["height"])}


def _jpeg(path, side, at=None, quality=5):
    """One frame as a JPEG no larger than side x side (never enlarged)."""
    scale = (f"scale=w='if(gte(iw,ih),min(iw,{side}),-2)':h='if(gte(iw,ih),-2,min(ih,{side}))'"
             ":flags=bilinear")
    argv = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file"]
    if at is not None:
        argv += ["-ss", f"{at:.3f}"]
    argv += ["-i", path, "-frames:v", "1", "-vf", scale, "-q:v", str(quality), "-pix_fmt", "yuvj420p",
             "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
    code, out, err = _run(argv)
    if code or out[:2] != b"\xff\xd8":
        raise MediaError("无法解码" + _why(err))
    return out


def image_jpeg(path, side=IMAGE_SIDE):
    _refuse_playlists(path)
    probe(path)
    return _jpeg(path, side)


def video_frames(path, n=FRAMES, side=FRAME_SIDE):
    """n frames spread evenly over the video. -> (list of JPEG bytes, info)"""
    _refuse_playlists(path)
    info = probe(path)
    n = max(1, min(int(n), MAX_FRAMES))
    if not info["duration"] or info["duration"] < 0.2:     # a still picture, or a stream with no clock
        return [_jpeg(path, side)], info
    frames = []
    for i in range(n):
        try:
            frames.append(_jpeg(path, side, at=info["duration"] * (i + 0.5) / n))
        except MediaError:
            pass                                  # a damaged stretch: the other frames still count
    if not frames:
        raise MediaError("视频里取不出画面")
    return frames, info


def jpeg_size(data):
    """(width, height) from a JPEG header, without decoding it."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker, size = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + size
    return None


def visual_tokens(width, height):
    """Rough price of a picture in tokens: one per 28x28 patch (how Claude counts;
    other models differ, so treat it as an estimate)."""
    return math.ceil(width / 28) * math.ceil(height / 28)


def _part(jpeg):
    return {"type": "image", "media_type": "image/jpeg", "data": base64.b64encode(jpeg).decode("ascii")}


def prepare(refs, http=None, caps=(), scratch=None, frames=FRAMES, image_side=IMAGE_SIDE,
            frame_side=FRAME_SIDE, max_bytes=MAX_BYTES):
    """refs: {"image": ref, "video": ref} (either or both).
    -> (content parts for the model, a line of text telling it what the pictures are)"""
    if not available():
        raise MediaError("这台手机没有 ffmpeg（Termux 里执行 pkg install ffmpeg）")
    parts, notes = [], []
    d = tempfile.mkdtemp(prefix="dh-media-", dir=scratch)
    try:
        if refs.get("image"):
            path = os.path.join(d, "image")
            fetch(refs["image"], path, http, caps, max_bytes)
            parts.append(_part(image_jpeg(path, image_side)))
            notes.append("附有 1 张图片")
        if refs.get("video"):
            path = os.path.join(d, "video")
            fetch(refs["video"], path, http, caps, max_bytes)
            got, info = video_frames(path, frames, frame_side)
            parts += [_part(j) for j in got]
            notes.append(f"附有视频的 {len(got)} 帧画面，按时间先后排列，从整段视频里均匀抽取"
                         + (f"（视频长 {info['duration']:.1f} 秒）" if info["duration"] else "") + "，不含声音")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return parts, "（" + "；".join(notes) + "。）" if notes else ""


def content_chars(content):
    """Length of the text in a message, whether it is a string or a list of parts."""
    if isinstance(content, str):
        return len(content)
    return sum(len(p.get("text", "")) for p in content if isinstance(p, dict))


def content_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")


def content_images(content):
    """The JPEG bytes of every picture in a message."""
    if isinstance(content, str):
        return []
    return [base64.b64decode(p["data"]) for p in content if isinstance(p, dict) and p.get("type") == "image"]
