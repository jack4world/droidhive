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


class Recorder:
    """Sits in front of a real model: passes every call through, and notes how many
    pictures went out and how large they were."""

    def __init__(self, llm):
        self.llm, self.lock = llm, threading.Lock()
        self.calls, self.sizes, self.errors = 0, [], []

    def complete(self, system, messages, **kw):
        sizes = [media.jpeg_size(j) for m in messages[:1] for j in media.content_images(m["content"])]
        with self.lock:
            self.calls += 1
            if len(messages) == 1:                 # a repair turn carries the same pictures again
                self.sizes += sizes
        try:
            return self.llm.complete(system, messages, **kw)
        except Exception as e:
            with self.lock:
                self.errors.append(str(e)[:300])
            raise


def colors_in(value):
    """The colour words in an answer, in order: '红色 > 绿色' -> ['红', '绿']"""
    return [ch for ch in str(value or "") if ch in COLORS]


def check_real(rows, expected, results, summary, rec):
    """The same media, but a real model answering. Two kinds of line:
    the plumbing (must hold) and how well the model did (reported as counts)."""
    by_id = {r["id"]: r for r in results}
    good = {k: v for k, v in expected.items() if isinstance(v, dict)}
    bad = {k: v for k, v in expected.items() if isinstance(v, str) and v != "skipped"}
    with_pics = {k: v for k, v in good.items() if v["pictures"]}
    answered = {k for k in good if by_id[k]["status"] == "ok"}
    failed = [k for k in good if by_id[k]["status"] == "failed"]
    unexplained = [k for k, why in bad.items()
                   if by_id[k]["status"] != "failed" or why not in (by_id[k]["problems"] or "")]
    leaked = [k for k in bad if any(by_id[k][f["name"]] is not None for f in VISUAL_SCHEMA["fields"])]
    too_big = [s for s in rec.sizes if not s or max(s) > max(media.IMAGE_SIDE, media.FRAME_SIDE)]
    first_error = (rec.errors or summary["run"].get("errors") or [""])[0]
    must = [
        ("每一行输入恰好有一行结果", [r["id"] for r in results] == [r["id"] for r in rows], f"{len(results)} / {len(rows)}"),
        ("模型接口接受了带图片的请求", not failed and not rec.errors,
         f"{len(good) - len(failed)} / {len(good)} 条拿到了回答" + (f"；接口报错：{first_error}" if first_error else "")),
        ("送给模型的画面都已缩小", bool(rec.sizes) and not too_big,
         f"{len(rec.sizes)} 张，最大边 {max((max(s) for s in rec.sizes if s), default=0)} 像素"),
        ("读不了的文件被标为失败并写明原因，且没有产生答案", not unexplained and not leaked, f"{len(bad) - len(unexplained)} / {len(bad)}"),
    ]

    def score(rows_, right):
        ids = [k for k in rows_ if k in answered]
        hits = [k for k in ids if right(by_id[k], good[k])]
        miss = [k for k in ids if k not in hits]
        return len(hits), len(ids), miss

    quality = []
    for name, pool, right, show in (
            ("图片的主色认对了", {k: v for k, v in with_pics.items() if not rows_video(rows, k)},
             lambda r, want: r["main_color"] == want["main_color"], "main_color"),
            ("视频各帧的颜色和先后顺序认对了", {k: v for k, v in with_pics.items() if rows_video(rows, k)},
             lambda r, want: colors_in(r["sequence"]) == colors_in(want["sequence"]), "sequence"),
            ("画面张数数对了", with_pics, lambda r, want: r["pictures"] == want["pictures"], "pictures"),
            ("配文里有没有提到优惠判断对了", good, lambda r, want: r["mentions_discount"] == want["mentions_discount"],
             "mentions_discount")):
        hits, n, miss = score(pool, right)
        detail = f"{hits} / {n}"
        if miss:
            detail += "；不对的：" + "；".join(f"{k} 应为 {good[k][show]}，模型答 {by_id[k][show]}" for k in miss[:3])
        quality.append((name, hits, n, detail))
    return must, quality


def rows_video(rows, rid):
    return bool(next(r for r in rows if r["id"] == rid)["video"])


def media_demo(out_dir="extract_media_demo", images=12, videos=6, workers=3, chaos=0.0, log=print, real=False,
               llm=None):
    """End to end on this machine: draw media, run it through real worker processes, check.
    real=True: the model configured in the environment (DROIDHIVE_LLM, DROIDHIVE_MODEL, key)
    answers instead of the stand-in, so this shows whether a real model accepts and reads
    the pictures this framework sends. It costs a few tens of thousands of tokens."""
    from ..simcluster import SimCluster
    if not media.available():
        log("这台机器没有 ffmpeg / ffprobe，图片和视频处理无法运行。"
            "macOS：brew install ffmpeg（或 conda install -c conda-forge ffmpeg）；Termux：pkg install ffmpeg")
        return False, None
    if real and llm is None:
        from ..agent.llm import Sim, from_env
        llm = from_env()
        if llm is None or isinstance(llm, Sim):
            log("没有配置真实模型：先在这个终端窗口里设置 DROIDHIVE_LLM、DROIDHIVE_MODEL 和对应的 key，再执行。")
            return False, None
    folder = os.path.join(out_dir, "media")
    rows, expected = make_media(folder, images, videos)
    oracle = Recorder(llm) if real else PixelOracle()
    t0 = time.time()
    # With a real model, an interface that turns the pictures down should show up at once,
    # not after the one worker has been benched for failing several times in a row.
    policy = {"quarantine_streak": 10 ** 6} if real else None
    with SimCluster(1 if real else workers, 0.0 if real else chaos, llm=oracle, slots=2, chaos_interval=0.5,
                    policy=policy) as c:
        c.hive.media_root = folder
        good = {k for k, v in expected.items() if isinstance(v, dict)}
        for attempt in range(1 if real else 3):   # a batch the phones kept dropping is finished by running again
            results, summary = run_extraction(c.client, rows, VISUAL_SCHEMA, out_dir, llm="proxy", chunk=4,
                                              image_field="image", video_field="video", timeout=1800,
                                              fresh=attempt == 0)
            if all(r["status"] == "ok" for r in results if r["id"] in good):
                break
        kills = c.kills
    log(f"{images} 张图片、{videos} 段视频 → " + ("真实模型" if real else f"{workers} 台模拟手机") +
        f"，用时 {time.time() - t0:.1f} 秒，" + ("" if real else f"杀工人 {kills} 次，") +
        f"模型收到 {len(oracle.sizes)} 张画面，调用 {oracle.calls} 次，共 {summary['run']['tokens']} token")
    ok = True
    if real:
        must, quality = check_real(rows, expected, results, summary, oracle)
        for name, passed, detail in must:
            ok &= bool(passed)
            log(f"  [{'通过' if passed else '失败'}] {name}：{detail}")
        log("  模型答得怎么样（画面是纯色块，答案是确定的）：")
        for name, hits, n, detail in quality:
            log(f"    {name}：{detail}")
        st = summary["status"]
        if st.get("invalid"):
            log(f"  另有 {st['invalid']} 条模型的答案不符合字段要求（修正一次后仍不合规），原因见 {out_dir}/results.csv 的 problems 列")
        log(f"  逐条结果在 {out_dir}/results.csv")
        return ok, summary
    for name, passed, detail in check(rows, expected, results, summary, oracle, undisturbed=not kills):
        ok &= bool(passed)
        log(f"  [{'通过' if passed else '失败'}] {name}：{detail}")
    return ok, summary
