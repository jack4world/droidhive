"""Checking the picture and video path without a real model.

Two things live here, both only for testing:

  make_media()   draws pictures and short videos whose content is known
                 (plain colours; a video is four colours, one second each),
                 plus the bad inputs a real folder contains: a missing file,
                 a file that is not a picture, a playlist dressed up as a
                 video, a path that tries to climb out of the media folder.

  PixelOracle    stands where the model would stand and actually looks: it
                 decodes every JPEG it is sent and reports the colours. If a
                 phone sends the wrong file, the wrong frames, frames out of
                 order, or a picture that was not shrunk, the answers come
                 out wrong and the check fails.

It proves that the right pixels reach the model. It says nothing about how
well any real model understands pictures.
"""
import json
import os
import random
import subprocess
import threading
import time

from .. import media
from .run import run_extraction

COLORS = {"红": (224, 32, 32), "绿": (32, 160, 64), "蓝": (32, 64, 224),
          "黄": (240, 208, 32), "白": (245, 245, 245), "黑": (16, 16, 16)}
VISUAL_SCHEMA = {
    "name": "visual_check",
    "instructions": "这是一条带图片或视频的内容。视频以按时间顺序抽取的若干帧画面给出。",
    "fields": [
        {"name": "main_color", "type": "enum", "options": list(COLORS), "description": "第一张画面的主色"},
        {"name": "sequence", "type": "string", "description": "每张画面的主色，按顺序，用 > 连接"},
        {"name": "pictures", "type": "number", "description": "一共收到几张画面"},
        {"name": "mentions_discount", "type": "bool", "description": "配文里是否提到优惠"},
    ],
}


def _ffmpeg(args, data=None):
    p = subprocess.run(["ffmpeg", "-nostdin" if data is None else "-y", "-v", "error"] + args,
                       input=data, capture_output=True, timeout=120)
    if p.returncode:
        raise RuntimeError("ffmpeg: " + p.stderr.decode("utf-8", "replace")[-300:])
    return p.stdout


def _hex(name):
    return "0x%02X%02X%02X" % COLORS[name]


def draw_image(path, color, width=1600, height=1200):
    _ffmpeg(["-y", "-f", "lavfi", "-i", f"color=c={_hex(color)}:s={width}x{height}", "-frames:v", "1", path])


def draw_video(path, colors, width=640, height=360, seconds=1.0):
    args = []
    for c in colors:
        args += ["-f", "lavfi", "-i", f"color=c={_hex(c)}:s={width}x{height}:d={seconds}:r=10"]
    _ffmpeg(["-y"] + args + ["-filter_complex", f"concat=n={len(colors)}:v=1:a=0", "-c:v", "mpeg4",
                             "-q:v", "4", "-g", "5", path])


def name_color(jpeg):
    """Decode a JPEG and name the nearest palette colour of its average pixel."""
    raw = _ffmpeg(["-f", "mjpeg", "-i", "pipe:0", "-vf", "scale=1:1:flags=area", "-f", "rawvideo",
                   "-pix_fmt", "rgb24", "-"], data=jpeg)[:3]
    return min(COLORS, key=lambda n: sum((a - b) ** 2 for a, b in zip(COLORS[n], raw)))


class PixelOracle:
    """Takes the place of a model that can see. Answers from the pixels alone."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls, self.sizes = 0, []            # sizes: (width, height) of every picture received

    def complete(self, system, messages, max_tokens=400, temperature=0.0, meta=None):
        content = messages[0]["content"]
        jpegs, text = media.content_images(content), media.content_text(content)
        seen = [name_color(j) for j in jpegs]
        sizes = [media.jpeg_size(j) for j in jpegs]
        with self.lock:
            self.calls += 1
            self.sizes += sizes
        reply = {"main_color": seen[0] if seen else None, "sequence": ">".join(seen) or None,
                 "pictures": len(seen), "mentions_discount": "优惠" in text.split("</content>")[0]}
        out = json.dumps(reply, ensure_ascii=False)
        return {"text": out, "tokens_out": len(out) // 3 + 1,
                "tokens_in": (len(system) + len(text)) // 3 + sum(media.visual_tokens(*s) for s in sizes)}


def make_media(folder, images=12, videos=6, seed=7, frames=4):
    """Write test media into `folder`. -> (rows, expected)
    expected[id] is the right answer, or a string: why the row cannot be analysed."""
    os.makedirs(folder, exist_ok=True)
    r = random.Random(seed)
    names = list(COLORS)
    rows, expected = [], {}

    def add(rid, text="", image="", video="", want=None):
        rows.append({"id": rid, "text": text, "image": image, "video": video})
        expected[rid] = want

    def answer(seq, text):
        return {"main_color": seq[0] if seq else None, "sequence": ">".join(seq) or None, "pictures": len(seq),
                "mentions_discount": "优惠" in text}

    shapes = [(1600, 1200), (900, 1600), (4000, 3000), (200, 100), (1280, 720)]
    for i in range(images):
        c, (w, h) = r.choice(names), shapes[i % len(shapes)]
        fn = f"img{i:03d}." + ("png" if i % 4 == 3 else "jpg")
        draw_image(os.path.join(folder, fn), c, w, h)
        text = "本周优惠，到店立减。" if i % 3 == 0 else "新品上架。"
        add(f"i{i:03d}", text, image=fn, want=answer([c], text))
    for i in range(videos):
        seq = [r.choice(names) for _ in range(4)]
        fn = f"vid{i:03d}.mp4"
        draw_video(os.path.join(folder, fn), seq)
        text = "" if i % 2 else "探店视频，有优惠。"
        # n frames spread evenly over four one-second colours: each colour is seen n/4 times
        want = [seq[min(3, int(4 * (k + 0.5) / frames))] for k in range(frames)]
        add(f"v{i:03d}", text, video=fn, want=answer(want, text))
    if images and videos:
        add("both", "图文加视频。", image="img000.jpg", video="vid000.mp4",
            want=answer([expected["i000"]["main_color"]] + expected["v000"]["sequence"].split(">"), "图文加视频。"))
        add("still", "", video="img001.jpg", want=answer([expected["i001"]["main_color"]], ""))
        add("repost", rows[0]["text"], image=rows[0]["image"], want=expected["i000"])   # analysed once
    add("textonly", "只有文字，提到优惠。", want=answer([], "只有文字，提到优惠。"))
    add("empty", "", want="skipped")
    # what a real folder also contains
    with open(os.path.join(folder, "broken.jpg"), "wb") as f:
        f.write(os.urandom(4096))
    with open(os.path.join(folder, "playlist.mp4"), "w") as f:
        f.write("#EXTM3U\n#EXTINF:1,\n/etc/hostname\n")
    with open(os.path.join(os.path.dirname(os.path.abspath(folder)), "outside-secret.txt"), "w") as f:
        f.write("this file is outside the media folder")
    add("missing", "文件不存在。", image="no-such-file.jpg", want="没有这个文件")
    add("broken", "文件损坏。", image="broken.jpg", want="无法")
    add("playlist", "伪装成视频的播放列表。", video="playlist.mp4", want="不是图片或视频")
    add("escape", "想读媒体目录之外的文件。", image="../outside-secret.txt", want="不在协调器的媒体目录之内")
    add("absolute", "想读系统文件。", image="/etc/hostname", want="不在协调器的媒体目录之内")
    return rows, expected


def check(rows, expected, results, summary, oracle, image_side=media.IMAGE_SIDE, frame_side=media.FRAME_SIDE,
          undisturbed=True):
    """-> list of (name, passed, detail)"""
    by_id = {r["id"]: r for r in results}
    good = {k: v for k, v in expected.items() if isinstance(v, dict)}
    bad = {k: v for k, v in expected.items() if isinstance(v, str) and v != "skipped"}
    wrong = [k for k, v in good.items()
             if by_id[k]["status"] != "ok" or any(by_id[k][f] != v[f] for f in v)]
    unexplained = [k for k, why in bad.items()
                   if by_id[k]["status"] != "failed" or why not in (by_id[k]["problems"] or "")]
    leaked = [k for k in bad if any(by_id[k][f["name"]] is not None for f in VISUAL_SCHEMA["fields"])]
    too_big = [s for s in oracle.sizes if not s or max(s) > max(image_side, frame_side)]
    distinct = len({(r["text"], r["image"], r["video"]) for r in rows if r["id"] in good})
    return [
        ("每一行输入恰好有一行结果", [r["id"] for r in results] == [r["id"] for r in rows], f"{len(results)} / {len(rows)}"),
        ("图片和视频的答案都与画面一致", not wrong, f"{len(good) - len(wrong)} / {len(good)}" + ("，不一致：" + "；".join(
            f"{k} {by_id[k]['status']} {by_id[k]['problems'] or by_id[k]['sequence']}" for k in wrong[:4])
            + f"；任务报错：{summary['run'].get('errors')}" if wrong else "")),
        ("视频帧的先后顺序正确", all(by_id[k]["sequence"] == v["sequence"] for k, v in good.items() if k.startswith("v")),
         "、".join(by_id[k]["sequence"] or "无" for k in sorted(good) if k.startswith("v"))[:60]),
        ("送给模型的画面都已缩小", not too_big, f"{len(oracle.sizes)} 张，最大边 {max((max(s) for s in oracle.sizes if s), default=0)} 像素"),
        ("小图没有被放大", (200, 100) in oracle.sizes, "200×100 原样送出" if (200, 100) in oracle.sizes else "未见到 200×100"),
        ("读不了的文件被标为失败并写明原因", not unexplained,
         "；".join(f"{k}：{by_id[k]['problems']}" for k in sorted(bad))[:200] if not unexplained else str(unexplained)),
        ("读不了的文件没有产生任何答案", not leaked, str(leaked or "无")),
        # a phone killed in the middle of an item costs one repeated call; without kills there are none
        ("相同的图文只分析一次", oracle.calls == distinct if undisturbed else oracle.calls >= distinct,
         f"模型被调用 {oracle.calls} 次，不同内容 {distinct} 条"),
        ("空行被跳过", by_id["empty"]["status"] == "skipped", by_id["empty"]["status"]),
    ]


def media_demo(out_dir="extract_media_demo", images=12, videos=6, workers=3, chaos=0.0, log=print):
    """End to end on this machine: draw media, run it through real worker processes, check."""
    from ..simcluster import SimCluster
    if not media.available():
        log("这台机器没有 ffmpeg / ffprobe，图片和视频处理无法运行。Termux：pkg install ffmpeg")
        return False, None
    folder = os.path.join(out_dir, "media")
    rows, expected = make_media(folder, images, videos)
    oracle = PixelOracle()
    t0 = time.time()
    with SimCluster(workers, chaos, llm=oracle, slots=2, chaos_interval=0.5) as c:
        c.hive.media_root = folder
        good = {k for k, v in expected.items() if isinstance(v, dict)}
        for attempt in range(3):          # a batch the phones kept dropping is finished by running again
            results, summary = run_extraction(c.client, rows, VISUAL_SCHEMA, out_dir, llm="proxy", chunk=4,
                                              image_field="image", video_field="video", timeout=900,
                                              fresh=attempt == 0)
            if all(r["status"] == "ok" for r in results if r["id"] in good):
                break
        kills = c.kills
    log(f"{images} 张图片、{videos} 段视频 → {workers} 台模拟手机，用时 {time.time() - t0:.1f} 秒，杀工人 {kills} 次，"
        f"模型收到 {len(oracle.sizes)} 张画面，共 {summary['run']['tokens']} token")
    ok = True
    for name, passed, detail in check(rows, expected, results, summary, oracle, undisturbed=not kills):
        ok &= bool(passed)
        log(f"  [{'通过' if passed else '失败'}] {name}：{detail}")
    return ok, summary
