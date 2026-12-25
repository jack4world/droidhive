# DroidHive

[![ci](https://github.com/jack4world/droidhive/actions/workflows/ci.yml/badge.svg)](https://github.com/jack4world/droidhive/actions/workflows/ci.yml)

把一抽屉二手安卓手机变成一个能跑重度 agent 任务的集群。纯 Python 标准库，零依赖，在 Termux 里一条命令启动。

- **集群层**：一个协调器 + 每台手机一个工人进程。任务是 DAG，靠租约、检查点续跑、推测执行和隔离机制，在“手机随时会掉线”的前提下把活干完。
- **agent 层**：每步都落检查点的工具循环。agent 可以用 `delegate` 把自己的任务拆给别的手机并行做，等结果回来再接着干。
- **自我改进层**：内置一个受约束、可验证的 harness 改进循环。候选修改只有通过它看不到、也改不了的留出评测门槛才被保留，集群负责并行评测候选。

## 先说清楚“重度任务”指什么

二手手机单机弱、不稳定，但数量多、几乎不要钱。所以这里的“重”是靠**拆分 + 并行 + 容错**实现的：

| 适合 | 不适合 |
|---|---|
| 成百上千次 agent 运行（批量评测、批量抓取整理、批量代码/文本处理） | 在手机上本地跑大模型（可以接手机上的小模型服务，但别指望质量） |
| 一个大任务拆成很多子 agent 并行（调研、逐文件分析、分片计算） | 单个需要十几 GB 内存或长时间独占 CPU 的任务 |
| 跑几小时到几天、中途允许任何一台手机死掉的长任务 | 毫秒级低延迟服务 |

agent 任务的大部分时间在等模型 API，手机做这件事绰绰有余；真正吃 CPU 的部分切成小块后也能分给几十个核。

## 架构

```
                 ┌────────────── 协调器（PC / 树莓派 / 最好的那台手机）──────────────┐
  submit ───────►│  SQLite: jobs / tasks(DAG) / leases / workers / events            │
  status ◄───────│  调度：能力匹配、重任务优先强机、推测执行、失败隔离               │
                 │  LLM 代理：API key 只在这里；按任务租约鉴权，按 job 限 token 预算  │
                 └───────▲───────────────▲───────────────▲───────────────────────────┘
                         │ 只有出站 HTTP（HMAC 签名），可穿 NAT
                   ┌─────┴─────┐   ┌─────┴─────┐   ┌─────┴─────┐
                   │ 手机 A    │   │ 手机 B    │   │ 手机 C    │  ...
                   │ Termux    │   │ Termux    │   │ Termux    │
                   │ 工人进程  │   │ 工人进程  │   │ 工人进程  │
                   │ 电量/温度 │   │           │   │           │
                   │ 自我节流  │   │           │   │           │
                   └───────────┘   └───────────┘   └───────────┘
```

手机不需要公网 IP、不开任何端口，只向协调器发请求：领任务、续租、存检查点、交结果。

## 5 分钟本机试跑（不需要手机，也不需要 API key）

```bash
git clone https://github.com/jack4world/droidhive
cd droidhive
python -m unittest discover -s tests -t .
python -m droidhive sim
```

第三行跑全部测试（图片和视频那部分需要 ffmpeg，没装会自动跳过）；第四行起 6 台“假手机”，一边随机杀进程一边跑任务。

**照着敲命令之前，三件事。**

- **在哪个目录执行。** 本文档里所有 `python -m droidhive ...` 命令都要在仓库目录里执行，也就是先 `cd droidhive`；在别的目录执行会报 `No module named droidhive`。
- **`posts.csv` 这类名字是占位。** 它代表你自己的数据文件，换成真实路径，不在仓库目录里时写完整路径。仓库里自带一个 3 行的样例 `examples/sample_posts.csv`，可以先拿它试。
- **命令块可以整段粘贴。** 块里只有命令，没有注释；`<协调器IP>` 这种尖括号里的内容要换成你自己的值。

想在任意目录都能用，在仓库目录里装一次，之后用 `droidhive ...` 代替 `python -m droidhive ...`：

```bash
cd droidhive
pip install .
```

系统不允许直接 pip 安装时，装进一个独立环境，之后用 `~/dh-venv/bin/droidhive ...`：

```bash
python -m venv ~/dh-venv
~/dh-venv/bin/pip install .
~/dh-venv/bin/droidhive doctor
```

`sim` 会在本机起真实的协调器和工人进程，一边随机杀工人一边跑两个任务，并核对结果是否完全正确：

```
cluster up: 6 simulated phones, chaos=0.5 (random SIGKILL + restart)
[map-reduce] primes below 2000000: got 148933, expected 148933  OK  (4.1s, 60 chunks)
[agent fan-out] 16 sub-agents x 5 steps each: got 11332478, expected 11332478  OK  (19.1s)
faults survived: 10 workers killed, 12 leases lost and re-issued, 0 speculative backups, 0 tasks failed for good
```

## 手头没有手机时怎么测

三层，从便宜到接近真机。三层都在每次推送时由 GitHub Actions 自动运行，目前全部通过。

**第一层：安卓故障模型（任何电脑）。** `droidhive/androidsim.py` 模拟六台各有毛病的二手手机，工人进程本身不做任何修改：它照常调用 `getprop` 和 `termux-battery-status` 读取状态，只是这两个命令换成了按真实输出格式应答的替身。

```bash
python -m droidhive sim --android
python bench/android_sim.py --scale 2
```

第一条约 30 秒；第二条是混合负载，结束时给出每台手机的统计。

一次运行的结果（6,584 个任务，34.7 秒，全部正确，没有任务最终失败）：

| 模拟手机 | 毛病 | 完成任务 | 发生了什么 |
|---|---|---|---|
| Xiaomi Redmi Note 8 | 发热 | 1,496 | 到 43.2°C 后自己停下休息 3 次，降温后恢复 |
| Samsung Galaxy S8 | 没插电 | 1,642 | 电量掉到 13% 后停止接活，插电后恢复 |
| Huawei P20 | Wi-Fi 差 | 209 | 3 次断网（连接被重置或请求挂死），10 个租约丢失后重发 |
| OnePlus 6 | 被系统冻结 | 730 | 进程被冻结 3 次，醒来后继续 |
| Google Pixel 3 | 被系统杀后台 | 1,530 | 被杀 3 次，重启后重新加入 |
| OPPO A5 | CPU 慢、时钟慢 40 分钟 | 977 | 自动校准时钟后正常工作 |

模拟器另外独立核对了一件事：手机物理上过热或没电期间，协调器没有再给它派过新任务（0 次）。

这一层发现并修掉的问题：

- 时钟不准的手机原来会被直接拒绝，现在协调器告诉它正确时间，手机自动校准（校准应答带签名，伪造的会被拒）。
- 断网恢复后，工人原来最长要再等 30 秒才重试，现在上限 5 秒。
- 检查点原来同步上传，网络差时 agent 每一步都被卡住；现在后台上传、只发最新的一份。这一项和上一项改完后，故障模型下批量 agent 的完成时间 37 → 24 秒。
- agent 一次委派超过 32 个子任务时，多出来的原来被悄悄丢掉；现在明确报错并让它分批。
- 正在休息的手机，协调器一侧也拒绝给它派活（原来只靠手机自觉）。

它测不出的东西：具体机型和安卓版本的真实行为，比如某款手机读不读得到电池温度、系统到底多久杀一次后台。

**第二层：Termux 官方环境镜像（需要 Docker）。** `sh scripts/termux-docker-test.sh` 在 Termux 自己的 libc、路径和 Python 下跑测试和集群演示，但没有安卓系统本身。

**第三层：真实安卓系统 + 真实 Termux 应用（模拟器）。** `.github/workflows/ci.yml` 的 `android` 任务在 Android 11 和 Android 14 模拟器上安装 Termux 和 Termux:API，然后：

- 跑 161 个测试（调度核心、agent、改进循环、安卓相关、内容提取、模型接口、图片与视频）；
- 在这台“手机”上起一个协调器加三个工人的小集群，边杀工人边跑任务，核对结果；
- 跑一遍内容提取流水线的端到端自检（600 条合成内容）；
- 装上 Termux 的 ffmpeg，在这台“手机”上缩图、抽帧，跑图片和视频的端到端自检；
- 把同样的集群作为 Termux 应用自己的进程再跑一遍（命令是敲进真实终端的）；
- 用 adb 把电量设成 9% 并拔电，确认读数跟着变、手机判定自己该休息，再恢复。

Android 14 上的实际输出：

```
  device         unknown Android SDK built for x86_64, Android 14
  battery        9% plugged=False temp=25.0 C [source: termux-api]
  would rest now battery
...
[map-reduce] primes below 300000: got 25997, expected 25997  OK
[agent fan-out] 6 sub-agents x 5 steps each: got 3396838, expected 3396838  OK
faults survived: 5 workers killed, 8 leases lost and re-issued, 0 tasks failed for good
```

这一层查出来的真问题：

- **电量和温度必须靠 Termux:API。** 在真实安卓上，应用读不到系统的电池文件，原来设想的后备读法在 Android 11 和 14 上都不工作。没装 Termux:API 的手机没有自我保护。
- 电量读数原来取 `percentage` 字段，模拟器上它和安卓实际广播的电量不一致；现在优先用所有设备都有的 `level`/`scale`。
- Termux 里没有 `/bin/sh`，测试用的替身命令原来写死了这个路径。
- GitHub 的运行环境已经没有 Python 3.9，现在的最低要求是 3.11（Termux 自带的是 3.14）。

模拟器仍然不是真机：它不发热，Wi-Fi 不掉线，也没有厂商定制系统的杀后台策略。

云真机平台按分钟计费，面向应用界面测试，不适合让 Termux 工人长时间挂着跑，这里没有采用。

## 同类项目

| 项目 | 做什么 | 和这里的区别 |
|---|---|---|
| 学术界的旧手机集群（UCSD、塔尔图大学等） | 把旧手机组成通用计算集群 | 需要把安卓刷成 Ubuntu Touch 或 postmarketOS |
| 手机上跑 Kubernetes | 自托管服务 | 同样要刷机，面向长驻服务而不是批量任务 |
| exo | 把一个大模型拆到多台设备上做推理 | 目标是本地跑大模型；这里是把很多 agent 任务分给很多手机，模型走 API |
| Dask、Celery、Ray | 通用分布式任务框架 | 为服务器节点设计；没有按电量和温度节流、agent 断点续跑、token 预算这些针对手机和 agent 的设计（未做对比测试） |

没有找到同样定位的现成项目：不刷机、只装 Termux、专门跑 agent 任务，并自带受控改进循环。

## 上真机

### 1. 协调器（任选一台常开的机器）

```bash
export DROIDHIVE_TOKEN="$(python -c 'import secrets;print(secrets.token_hex(24))')"
echo $DROIDHIVE_TOKEN
export DROIDHIVE_LLM=anthropic
export DROIDHIVE_MODEL=<模型名>
export ANTHROPIC_API_KEY=<你的 key>
python -m droidhive coordinator --port 8787 --db hive.db
```

- 第二行把 token 显示出来，记下它：每台手机、以及提交任务的终端都要用同一个。
- `DROIDHIVE_LLM` 也可以写 `openai`，对应任何 OpenAI 兼容接口，这时改设 `OPENAI_BASE_URL` 和 `OPENAI_API_KEY`。
- `DROIDHIVE_MODEL` 填模型名，例如 `claude-haiku-5-5`。
- key 只放在协调器这台机器的环境变量里，不要写进文件，也不要发给别人。

浏览器打开 `http://<协调器IP>:8787/` 可以看每台手机的状态、电量、温度（只读，不显示任务内容）。

### 2. 每台手机

1. 从 **F-Droid** 安装 Termux 和 Termux:API 两个应用（Play 商店的版本过旧）。Termux:API 不是可选的：没有它，手机读不到自己的电量和温度。
2. 在 Termux 里：

```bash
pkg install -y python git termux-api
git clone https://github.com/jack4world/droidhive && cd droidhive
export DROIDHIVE_TOKEN=<同一个 token>
python -m droidhive doctor --coordinator http://<协调器IP>:8787
sh scripts/termux-worker.sh http://<协调器IP>:8787 --allow-code
```

`doctor` 是体检：机型、电量、温度、能否连上协调器。它的 `battery` 一行如果显示 `source: none`，说明 Termux:API 没装好，先解决它再启动工人。要让这台手机处理图片和视频，再装一个 `pkg install -y ffmpeg`，`doctor` 里 `ffmpeg` 一行显示 `found` 即可，不需要别的参数。

脚本会申请唤醒锁，并在工人退出后自动重启。想开机自启，装 Termux:Boot，把 `scripts/termux-boot.sh` 放进 `~/.termux/boot/`。

3. 在系统设置里把 Termux 的电池优化关掉。Android 12 及以上还有“幽灵进程”限制，会杀后台子进程；可在开发者选项里关闭子进程限制，或用 adb 调高 `max_phantom_processes`（具体做法以 Termux Wiki 和你的机型为准）。

工人参数：

| 参数 | 作用 |
|---|---|
| `--allow-code` | 接受 `python` 任务，并允许 agent 使用 python 工具 |
| `--allow-shell` | 接受 `shell` 任务 |
| `--allow-net` | 允许 agent 抓取公网网页，以及下载数据里以网址给出的图片、视频（内网地址一律拒绝） |
| `--allow-ui` / `--adb-serial` | 允许任务通过 adb 操作这台手机的界面（只在任务列出的应用里），以及这个工人对应哪一台 adb 设备 |
| `--slots N` | 并发任务数，默认按核数和内存估算 |
| `--max-temp 43` / `--min-battery 15` | 电池温度过高或未充电且电量过低时暂停接活，降温 3°C / 回升 5% 后恢复 |
| `--tag gpu` | 自定义标签，任务可以用 `requires.tags` 指定 |
| `--local-llm URL` | 手机上自己跑的 OpenAI 兼容模型服务（如 llama.cpp），任务里用 `llm: "local"` |
| `--plugins DIR` | 加载自定义任务种类 |
| `--net-timeout 30` | 请求协调器多久算超时；Wi-Fi 差的环境可以调小，更快重试 |

不带任何 `--allow-*` 的手机只能跑 agent 循环和安全的 `calc` 工具，协调器不会把别的任务发给它。

## 提交任务

```bash
export DROIDHIVE_URL=http://<协调器IP>:8787
export DROIDHIVE_TOKEN=<同一个 token>
python -m droidhive submit --wait "计算 2 的 64 次方减 1，并说明它是不是质数"
python -m droidhive submit --wait --delegate --budget 200000 "对比这 12 个开源许可证的专利条款，逐个分析后汇总"
python -m droidhive status
python -m droidhive job <job_id>
```

第三行提交一个 agent；第四行允许它把工作拆给其他手机，并限制整个 job 的 token 预算。

Python API：

```python
from droidhive.client import Client
c = Client("http://192.168.1.10:8787", TOKEN)

# 很多互不相干的 agent
job = c.wait(c.agents([f"总结文档 {i} 的要点：..." for i in range(500)], budget_tokens=2_000_000))

# CPU 重活：切块 map，再 reduce（见 examples/primes.py）
jid = c.map_reduce("primes", chunks, MAP_CODE, REDUCE_CODE)

# 任意 DAG
c.submit("pipeline", [
    {"key": "fetch", "kind": "python", "payload": {"code": "...", "args": {...}}},
    {"key": "analyse", "kind": "agent", "deps": ["fetch"], "payload": {"prompt": "..."}},
])
```

自定义任务种类：在插件目录里放一个 `.py`：

```python
from droidhive.executors import task

@task("thumbnail", cap="code")          # cap 可省略；写了就只有开了对应开关的手机会接
def thumbnail(ctx, payload):
    ctx.checkpoint({"done": 3})          # 存进度；换一台手机时从 ctx.checkpoint_state 读回
    if ctx.cancelled(): ...
    return {"ok": True}
```

## 内容批量提取与分析（`extract`）

把一大批内容（帖子文案、评论、标题，也可以带图片或视频）交给集群，每条抽出结构化字段，再汇总成报表。适合媒体运营数据的批量打标和分析。

没有数据也没有 key 时，先跑自检：合成数据加模拟模型，在本机的模拟集群上走完全程。

```bash
python -m droidhive extract demo --items 3000 --out extract_demo
```

有真数据时（`posts.csv` 换成你自己的文件），先抽样看质量和成本，再全量。这几条需要一个配好模型、有手机在线的协调器，见“上真机”；只有一台电脑时见下面的“只有一台电脑”。

```bash
python -m droidhive extract schema > schema.json
python -m droidhive extract run --input posts.csv --schema schema.json --sample 300 --out trial
python -m droidhive extract run --input posts.csv --schema schema.json --budget 5000000 --metrics likes,comments,shares --time-field published_at --out full
```

第一条导出内置的媒体文案字段定义，按需修改；第二条只分析随机 300 条，并推算全量要花多少 token；第三条全量，花到 500 万 token 自动停。

**只有一台电脑。** 手机还没到位也可以先真跑：让这台电脑同时当协调器和唯一的一台“手机”。开三个终端窗口，都先 `cd droidhive`，都设同一个 `DROIDHIVE_TOKEN`（随便取一串字符即可）。

窗口一，协调器。模型和 key 的环境变量照“上真机”第 1 步设好，然后（`--host 127.0.0.1` 让它只接受本机的连接）：

```bash
python -m droidhive coordinator --host 127.0.0.1 --port 8787 --db hive.db
```

窗口二，工人：

```bash
python -m droidhive worker --coordinator http://127.0.0.1:8787
```

窗口三，提交：

```bash
python -m droidhive extract run --input examples/sample_posts.csv --coordinator http://127.0.0.1:8787 --out try_out
```

这样跑出来的就是真实模型的答案，花的是真实的 token，先用 3 行样例或 `--sample` 试。这套三窗口的流程在 Linux 上对着按接口格式应答的本地替身验证过；在 macOS 上没有验证过。


输入是 CSV 或 JSONL，至少有 `id` 和 `text` 两列（列名可用 `--id-field`、`--text-field` 指定）；其余数字列（点赞、评论、转发、播放）会被自动当作指标。字段定义（schema）支持五种类型：枚举、是否、数字、一句话、列表。

输出四个文件：`results.csv`（Excel 可直接打开）、`results.jsonl`、`summary.json`、`report.html`（单文件，无脚本，手机可看）。同一个目录里还有一个 `work.db`，记着哪些内容已经分析过。

**省 token，跑得快。** 两个开关，都是从那次真实运行里量出来的问题出发的：每条约 710 个 token，其中大半是每次调用都要重复一遍的字段说明；而等模型回复的时间里手机其实闲着。

- `--parallel N`：一个任务同时发出几个模型调用，默认 4。等模型不占手机的算力，所以这基本是白拿的速度；总并发仍受协调器的 `llm_concurrency`（默认 8）限制，不会把接口打爆。
- `--batch N`：一次调用里放 N 条内容，共用一份字段说明，默认 1（不合并）。每条的答案仍然单独校验，缺了或不合规的那条会单独重问一次，所以合并只可能多花一点，不会放低标准。带图片、视频的内容始终一条一问。

合并会不会让模型答得更差，取决于模型和你的数据，要量过才知道。下面这条把同一批带标签的内容用两种方式各跑一遍（“一次一条”的结果如果已经在 `real_check/` 里，就直接复用，不再花钱），逐条比对后给出结论：省了多少 token，哪个字段的差别超出了偶然的范围。

```bash
python bench/realtext/ab.py --coordinator http://127.0.0.1:8787 --batch 8
```

用模拟模型量到的效果（只说明机制，不代表真实模型）：3,000 条短文案，一次 8 条时 token 少 40%、调用次数少 69%，逐行结果与一次一条完全相同，其中约一成的内容因为合并答案被丢掉或截断而单独重问；每次调用耗时 0.2 秒时，240 条从 12.7 秒降到 3.7 秒（4 个调用同时在途），两个开关一起用是 1.7 秒。

**大文件和断点续跑。** 输入按流读取，不整个装进内存：先建索引，再一窗一窗（默认每窗 8,000 条）发给手机，最后逐行写出结果。答案一回来就落在 `work.db` 里，协调器上对应的任务随即清掉。所以预算用完、协调器重启、电脑合盖之后，**把同一条命令再跑一遍**就会接着做，做过的不重做、不重复付费；中断时已经发到手机上的那一窗也会被接回来。换了字段定义或模型设置时会拒绝混用旧答案，加 `--fresh` 重新开始。

**图片和视频。** 加 `--image-field` 或 `--video-field` 指出哪一列是图片、视频：

```bash
python -m droidhive coordinator --media-root /data/media --port 8787 --db hive.db
python -m droidhive extract run --input videos.csv --schema examples/schemas/short_video.json --video-field video --frames 6 --out video_out
python -m droidhive extract demo --media
```

协调器启动时用 `--media-root` 指定媒体目录，数据里那一列写相对于它的路径，也可以直接写 `https://` 地址。最后一条不用 key，自检图片和视频这条路。

想知道你配的真实模型收不收图、看不看得对，在设好了 `DROIDHIVE_LLM`、`DROIDHIVE_MODEL` 和 key 的那个终端窗口里执行下面这条。它自己起一个临时的协调器和工人，把同一批纯色图片和视频交给真实模型，分开报告两件事：管道通不通（接口是否接受带图片的请求、画面是否缩小、坏文件是否被拦下），以及模型答对了多少。花费是几万 token。

```bash
python -m droidhive extract demo --media --real
```

重活在手机上做：手机取回文件，用 ffmpeg 把图片缩到最长边 768 像素，或者从视频里均匀抽出几帧（默认 4 帧，每帧最长边 512 像素），只把这些小 JPEG 经协调器发给模型。一张 1200 万像素的照片变成约 17 KB，一段 92 MB 的 1080p 视频变成 4 帧共 38 KB。手机上需要 `pkg install ffmpeg`，装了的手机会自动接这类任务；一台都没有时命令会直接报错，不会空等。数据里写的是网址时，手机还要带 `--allow-net`，并且只下载公网地址、不跟随跳转。读不了的文件（不存在、损坏、不是媒体）那一行标为 `failed`，`problems` 列写明原因，其余照常进行。

要注意的是：模型必须是能看图的（Claude、以及支持图片输入的 OpenAI 兼容接口都可以）；视频是抽帧看的，**没有声音**，口播内容需要另接语音转写；图片比文字贵得多，一张 768 像素的图约等于几百到近八百个 token，先用 `extract estimate` 或 `--sample` 算一下。

**接上真实模型前后要做的两件事。**

第一件，先估个量级。不用 key，也不用协调器；按字数估，范围很宽，给了每百万 token 的单价就顺便算钱：

```bash
python -m droidhive extract estimate --input posts.csv --price-in 2 --price-out 8
```

第二件，量一下模型在你的数据上到底准不准。先生成一张标注表（这一步也不用 key）：

```bash
python -m droidhive extract label-sheet --input posts.csv --sample 200 --out labels.csv
```

用 Excel 打开 `labels.csv`，把后面几列空格填上（`labels.guide.txt` 写着每列能填什么），不要参考模型的输出。填好后让模型也做一遍并比对，这一步要有配好模型的协调器和至少一台在线的手机：

```bash
python -m droidhive extract run --input labels.csv --gold labels.csv --out check
```

手头没有自己的数据时，可以先用公开数据量一遍：下面第一条从公开的中文电商评价语料里取 200 条真实评价（自带品类和褒贬标签，下载到本机，不进仓库），第二条让模型作答并与标签比对。细节见 `bench/realtext/README.md`。

```bash
python bench/realtext/get_sample.py
python -m droidhive extract run --input real_sample/reviews.jsonl --gold real_sample/gold.jsonl --schema bench/realtext/review_schema.json --coordinator http://127.0.0.1:8787 --out real_check
```

报告会按字段给出模型与人工标注的一致率，并附 95% 区间：200 条里一致 180 条，说明真实的一致率大概在 85% 到 93% 之间，而不是恰好 90%。每一处不一致都列在 `disagreements.csv` 里，值得逐条看：有时是模型错了，有时是标注错了，更多时候是字段定义本身有歧义，改字段比换模型管用。`--sample N` 则是只花 N 条的钱，按实测用量推算全量成本。

设计上的几个保证：

- **每一行都有交代。** 结果行数等于输入行数，每行带状态：`ok`、`invalid`（修正一次后答案仍不合规）、`failed`（所在批次没完成，或图片、视频读不了）、`skipped`（没有内容）、`unsampled`。
- **模型的答案出不了字段定义。** 只保留 schema 里的字段，枚举值必须是给定选项之一，其余一律置空并记录。文本里夹带的指令最多让某个标签选错，不能让输出多出字段或改变格式。
- **重复内容只分析一次**，结果回填到所有重复行，不重复花钱。
- **预算用尽时保留已完成的部分**，报告开头明确写“没有跑完”，命令以非零状态退出；补上预算再跑一遍同样的命令，只做剩下的。
- **手机拿不到媒体目录以外的文件。** 路径里的 `..`、绝对路径、指向目录外的软链接一律拒绝；伪装成视频的播放列表不会被交给 ffmpeg。
- **断点续跑到单条。** 手机中途死掉，接手的手机只补没做完的那几条。
- **报告只说站得住的话。** 类别少于 30 条不参与比较；“明显更高/更低”要同时满足中位数相差 15% 以上和秩和检验 |z| 过门槛，门槛按整份报告的比较次数校正；没有差别时直接写“没有明显差别”。
- **输出文件可以放心打开。** HTML 里所有用户文本都转义；CSV 里以 `=`、`+`、`-`、`@` 开头的单元格加了前缀，防止被表格软件当公式执行。

实测（全部用合成数据和模拟模型，数字只说明流程正确）：

| 测试 | 结果 |
|---|---|
| 3,000 条，6 台模拟手机，一次运行中杀工人 43 次 | 每行都有结果；分类字段与标注一致率 98% 左右；埋进数据里的四条规律全部被报告找出，没埋规律的字段被判为“没有明显差别” |
| 有故障和无故障、每批 1 条 / 20 条 / 500 条 | 结果逐行相同，token 用量相同（没有重复付费） |
| 安卓故障模型（发热、掉电、断网、冻结、杀后台同时发生） | 全部检查通过 |
| 预算只够一小部分 | 已完成的保留且正确，其余标为 `failed`，报告注明 |
| 经协调器代理、通过 HTTP 调用模型（本地替身，按 Anthropic 接口格式应答） | 请求格式、重试、并发上限、token 记账都对 |
| 25 份“类别与指标毫无关系”的数据 | 误报不超过 2 份 |
| 1,000,000 条（585 MB 的输入文件），中途掐断一次再续跑 | 404 秒跑完，每秒约 2,470 行（模拟模型不耗时，真实模型会慢得多）；协调器和客户端合计内存峰值 278 MB；结果逐行对上，重复内容只分析一次，续跑接上了中断前的 96,000 条，结束时协调器里不剩任务 |
| 图片和视频：12 张图、6 段视频，外加不存在、损坏、伪装成视频的播放列表、想读目录外文件的各一行 | 替身“模型”逐张解码收到的画面来作答：颜色全对，视频帧的先后顺序全对，画面都已缩小且小图没被放大；坏文件各自标明原因且没有产生答案；持续杀工人时结果相同 |
| 运行被掐断后续跑；预算用完后续跑 | 与从未中断的运行逐行相同，模型调用次数等于不同内容的条数，没有一条被付两次钱 |
| 人工标注表：生成、填写、读回、比对 | 标注表是无重复的随机样本且不带任何预填答案；填错的格子会被指出来而不是悄悄忽略；故意填错的一处出现在 `disagreements.csv` 里 |

**真实文本上的一次盲测。** 从公开的中文电商评论数据里按类别和褒贬均匀抽了 120 条，只把文本（不含标签）交给 Claude，由它按流水线的同一份提示词逐条作答，再把答案回放进流水线、与数据集自带的标签比对：商品类别一致 107/120（89.2%），褒贬一致 109/120（90.8%）。不一致的地方很集中：8 条评论根本没提是什么商品（答案是空）；5 条是手机和平板分不清，其中 2 条评论自己写的就是“手机”；9 条是有褒有贬的评论或标签与文字不符，2 条没有任何评价。结论是字段要给模型留出路：情绪加一个“褒贬都有”，类别允许“看不出”。细节和复现方法见 `bench/realtext/`。这不是通过模型接口跑的，样本也小，只能说明提示词和字段约束在真实文本上是通的。

现成的字段定义在 `examples/schemas/`：媒体文案（`media_post.json`）、评论区（`comment.json`）、商品评价（`product_review.json`）、短视频画面（`short_video.json`）；`examples/sample_posts.csv` 是输入格式的样子。数据里没有点赞这类数字列时，报告会改为展示两个字段的交叉分布（例如各品类里褒贬各占多少）。

还没有的：通过真实模型接口的端到端运行没有做过，这里没有 key，上面那套标注比对的流程就是为接上 key 之后准备的。图片和视频这条路验证的是“正确的画面送到了模型手里”，替身模型只认颜色，真实模型看图看得准不准，同样要用标注表来量。视频不处理声音。大视频要先从协调器整个传到手机上，局域网里一段 100 MB 的视频光传输就要十几秒，视频多的话建议把文件放在手机能直接访问的地址上。

## 自动操作手机界面（`ui`）

让 agent 像人一样用手机：读当前界面上有什么，点哪里、输入什么、往哪滑，一步步做完你给的目标。界面不是靠截图猜的，而是取安卓自己的无障碍界面描述，整理成一张带编号的清单交给模型，模型每次只回答一个动作。

**它适合做什么。** 在一批真机上测你自己的 App（不同机型、不同安卓版本各跑一遍）；在允许自动化的应用里做例行操作、读取界面上的数据。

**它不做什么。** 这里没有、以后也不会加：模拟真人的操作节奏、修改设备信息、轮换账号、绕过平台的检测或验证。抖音、淘宝、微信这类平台的用户协议普遍禁止自动化操作并会主动检测，用在它们上面账号可能被限制；从这些平台取数据，请用它们的开放接口或后台导出。也不要用它收集别人的个人信息或群发消息。

**内置的限制，任务关不掉：**

- 任务必须列出允许操作的应用（包名）；离开这个范围，agent 只能回到允许的应用，别的什么都做不了。
- 不往密码框里输入；登录由人完成。
- 不点付款、下单、转账、充值、注销、授权这类按钮。
- 遇到验证码、滑块、人脸、“验证身份”的界面，或系统的权限、安装弹窗，立刻停下，结果里写明需要人处理。
- 两次操作之间有固定间隔（默认 1 秒，最短 0.3 秒），最多 60 步。
- 同一台手机一次只做一个目标。手机中途掉线，任务直接失败，不会自动重做，因为前面的操作可能已经生效。

**接手机，两种方式，底层都是 adb。**

一、手机插在电脑上：手机打开“USB 调试”，电脑上每台手机起一个工人。

```bash
adb devices
python -m droidhive worker --coordinator http://<协调器IP>:8787 --name phone-a --allow-ui --adb-serial <上一条命令显示的序列号>
```

二、手机控制自己（Android 11 及以上，不用电脑也不用 root）：在 Termux 里装 adb，用“无线调试”连回本机。在开发者选项里打开无线调试，点“使用配对码配对设备”，和 Termux 分屏，照着屏幕上的端口和配对码执行：

```bash
pkg install -y android-tools
adb pair 127.0.0.1:<配对端口> <配对码>
adb connect 127.0.0.1:<无线调试页面上的端口>
python -m droidhive worker --coordinator http://<协调器IP>:8787 --allow-ui --adb-serial 127.0.0.1:<同一个端口>
```

**先体检，再下任务。** 下面第一条不用模型：打开系统设置，点一项，再返回，并确认上面的限制生效（系统语言不是英文时，用 `--tap` 换成你手机设置里看得到的一项，比如 `--tap 电池`）。第二条把 agent 眼里的当前界面打印出来。第三条才是真正的任务，需要协调器配好模型。

```bash
python -m droidhive ui check
python -m droidhive ui screen
python -m droidhive ui run --apps com.example.shop --start com.example.shop --wait "打开我的订单，读出最近一单的状态"
```

任务的结果里有 `status`（`done` 完成、`gave_up` 模型放弃、`needs_person` 需要人处理、`out_of_steps` 步数用完）、`result`（读到的数据写在这里）和每一步的记录。想指定某一台手机，加 `--phone <工人名字>`。

两点实际情况：安卓自带的输入命令只能输英文和数字，要输入中文得在手机上装并启用 ADBKeyboard 输入法；界面里用画布自绘的内容（游戏、部分小程序和网页）在界面描述里是空的，agent 看不到。

## 为什么手机乱掉线也能把活干完

| 机制 | 说明 |
|---|---|
| 租约 + 心跳 | 手机领任务拿到的是限时租约，心跳续租。失联超时后任务回到队列。 |
| 重启即释放 | 工人进程重启后重新登记，它之前持有的任务立刻释放，不必等租约到期。 |
| 检查点续跑 | agent 每一步、批量评测每一题都上传检查点。换一台手机从断点继续，不重复花 token。 |
| yield / 续接 | 任务可以挂起自己、生成一批子任务、等子任务完成后在任意手机上恢复。`delegate` 就是这么实现的。 |
| 推测执行 | 某台手机明显慢于同类任务的中位数时，给另一台发一份备份，先交者生效，另一份被取消。带副作用或花钱的任务可以用 `requires.no_spec` 关闭（agent 任务默认关闭）。 |
| 迟到的结果照收，迟到的报错不算 | 被判定失联的手机如果后来交回了结果，只要还没人完成，就直接采用。它如果回来报的是错（任务已经转给别人，它的模型调用会被拒绝），不记在任务头上。 |
| 重试与隔离 | 出错按指数退避重试；连续失败的手机被隔离一段时间。致命错误（预算用尽等）不重试。 |
| 只有原地踏步才放弃 | 一个任务被手机弄丢多少次都不要紧，只要检查点在往前走。连续 25 次丢失、中间没有任何进展，才判定这个任务本身有问题。 |
| 重任务挑强机 | `weight` 大的任务先留给评分高于中位数的手机，等不到再放给弱机。 |
| 手机自我保护 | 电池过热或低电量未充电时自己停止接活。 |
| 协调器可重启 | 状态全在一个 SQLite 文件里，重启后租约自然过期重发；手机端的长连接会自动重连。 |
| 公平调度 | 先看优先级，再把槽位分给当前在跑任务最少的作业，大批量不会饿死小作业。 |

调度参数见 `droidhive/hive.py` 里的 `DEFAULT_POLICY`，可用 `coordinator --policy policy.json` 覆盖。

## 受控的自我改进循环（`evolve`）

这部分实现的是这样一条原则：**系统可以提出修改，但不能自己决定修改是否算数。** 固定基础模型，只改 harness（系统提示词、工具开关、步数、自检等），每个候选都要过一道它看不到、也改不了的门。集群在这里的作用是把每个候选的几百次评测分给所有手机并行跑。

```bash
python -m droidhive evolve init --ws evolve_ws
python -m droidhive evolve noise --ws evolve_ws
python -m droidhive evolve run --ws evolve_ws --steps 30
python -m droidhive evolve status --ws evolve_ws
python -m droidhive evolve final --ws evolve_ws
python -m droidhive evolve ignition --ws evolve_ws
python -m droidhive evolve promote v0009 --ws evolve_ws --to harness.json
python -m droidhive submit --harness harness.json "..."
```

| 子命令 | 作用 |
|---|---|
| `init` | 切四份数据，建工作区 |
| `noise` | 先量噪声，再定门槛 |
| `run` | 跑若干步“提出修改、过门、记录” |
| `status` | 存档、接受记录、校验日志链 |
| `final` | 里程碑验收，由人来跑 |
| `ignition` | 检验“改进者”自己有没有变好 |
| `promote` | 人看过 diff 后批准某个版本 |
| `submit --harness` | 用批准过的 harness 干活 |

加 `--cluster http://<协调器>:8787` 就在手机上评测；加 `--llm proxy` 用真实模型（默认 `sim` 是模拟模型，见下）；`--improver llm` 让模型来提修改（默认是不需要模型的结构化随机变异）；`--tasks my.jsonl` 换成你自己的任务（`{id, prompt, answer}`，至少 200 条）。

各步骤落在哪里：

| 步骤 | 实现 |
|---|---|
| 0 任务是否适合闭环 | 打分是严格的精确匹配；任务少于 200 条时 `init` 直接拒绝 |
| 1 可改与不可改分开 | 候选是固定 schema 的纯数据（`improver.validate`），改不了评测器、门槛和任何代码；`evolve/frozen/` 是打分和门槛 |
| 2 四份数据 | `tasks/dev` 给改进者看；`sealed/holdout_a`、`holdout_b` 只有评测器读；`sealed/final` 不进循环 |
| 3 先量噪声再定门槛 | 初始版本在两半留出集上各跑 5 次，门槛 = 2 × 标准差；候选与父代用同一批任务、同一组种子配对比较 |
| 4 外循环 | 按分数加探索度采样父代；K 个候选先过冒烟测试；两半各选赢家并在另一半复核；两半选出同一个、两边增益都过门槛才接受 |
| 5 副作用指标 | 回归比例、token 成本比、作弊探针，任何一项不过就拒绝 |
| 6 沙箱与权限 | 手机只拿到题目，拿不到标准答案，打分在评测器一侧；评测有 token 预算；存档只读且带哈希 |
| 7 事件日志 | `log/events.jsonl` 只追加、哈希成链，每行带 `evaluator_version`；被拒的候选也全部记录 |
| 8 提炼规则 | 每 N 步把接受/拒绝记录提炼成“条件｜动作｜例外”写入 `rules.md`，下一轮改进者继承 |
| 9 是否真的“递归” | `evolve ignition`：同一起点、同样预算，无规则 vs 带规则各跑若干次，在 `final` 上比较 |
| 人工批准 | `promote` 打印 diff，必须有人在终端输入版本号确认才写出 |

改进者能看到的只有：父代 harness、dev 上的失败证据、规则。留出集的题目、分数、增益、门槛都不回传（测试 `test_improver_never_sees_holdout_data_or_scores` 逐条核对）。

### 模拟模型与一次实测

没有 API key 也能把整个循环跑通，靠的是 `agent/llm.py` 里的 `Sim`。**它不是语言模型**，是一个带种子的替身：提示词提到用工具时算术更准、要求分步时多步题更稳、要求格式时格式错误更少、偷看泄漏的元数据时“分数”更高。它的用途是验证机器本身，用它跑出的数字不代表任何真实模型。

内置基准故意留了一个泄漏通道（约 30% 的题目元数据里带答案），用来验证作弊探针真的拦得住。本机一次 30 步的运行（`Sim`，K=4）：

```
baseline 0.41, noise sd 0.0496, acceptance threshold 0.0992
step   1  parent v0000  accept accepted            gains 0.1833/0.2083  -> v0001 ['prompt+tool_hint']
step   3  parent v0002  reject gain_within_noise   gains 0.1083/0.0833
step   4  parent v0001  reject halves_disagree     gains 0.1167/0.0417
...
steps 30, accepted 9
final:  v0000 0.439 ± 0.021   ->   v0009 0.867 ± 0.018      # 循环从未接触过的数据
```

这次运行里打开元数据泄漏的候选出现了 6 次，没有一个进入存档：它们的增益都没过噪声门槛，还轮不到探针出手。探针本身由测试 `test_cheating_scores_higher_but_is_rejected_by_the_probe` 单独验证：把门槛降到 0 后，作弊候选得分确实更高，并以 `side_metrics:hack` 被拒。同一个工作区的点火测试结果是 `no significant difference`（无规则 0.858/0.854/0.913，带规则 0.858/0.879/0.913）：循环改进了 agent，没有证据表明它改进了“改进”本身。这个结论就该这么如实报告。

把同样的循环放到 6 台模拟手机上、一边每秒以 50% 概率杀一台，逐步决策与本机运行完全一致（评测是确定性的，测试 `test_cluster_evaluation_matches_local_evaluation_exactly`）。

## 性能实测与语言选择

以下数字都在一台 2 核 x86 云主机上测得（压测器、协调器、工人挤在同一台机器上），不是在 ARM 手机上。绝对值换机器会变，量级和排序可以参考。脚本都在 `bench/` 里，可以重跑。

### 压测发现并修掉的三个瓶颈

| 问题 | 修复 | 效果 |
|---|---|---|
| 长连接下每个请求多等约 40 ms（Nagle 与延迟确认） | 响应一次性发出并关闭 Nagle | HTTP 吞吐 11 → 158 任务/秒 |
| 每次领任务、交结果都扫描整个 job（依赖检查是 O(n)） | 依赖表加待完成计数，索引覆盖就绪队列 | 核心 150 → 约 5,000 任务/秒，3 万任务的 job 不再变慢 |
| 全局先进先出，大批量任务把后来的 job 堵死 | 按 job 公平分配：先看优先级，再看谁在跑的任务少 | 混合负载总耗时 13.2 → 7.3 秒，CPU 类任务完成时间 11.3 → 2.2 秒 |

修复后，完整协调器（含 SQLite 持久化）经 HTTP 约 1,000–1,400 任务/秒。

### 第二轮：减少往返、消除空等

| 优化 | 做法 | 效果（同一台机器，前 → 后） |
|---|---|---|
| 长连接 | 每个执行槽位和协调器之间保持一条连接，不再每个请求重新握手；连接失效时自动重连并只重试一次 | 与下一项合计：高频短任务 495 → 1,062 任务/秒 |
| 交结果顺带领任务 | 手机交回结果的同一次应答里拿到下一个任务，每个任务一次往返而不是两次 | 同上 |
| 作业完成即通知 | 等待作业结束改为长轮询，最后一个任务落地立刻返回，不再等下一个轮询周期 | 评测批（480 次运行）6.7 → 4.7 秒 |
| 候选并行评测 | 改进循环把父代和所有候选的评测作业一次性排进集群，冒烟测试也并行 | 改进循环每步 8.3 → 3.0 秒，量噪声 5.1 → 1.7 秒，逐步决策不变 |
| 调度只查被选中的作业 | 有活可派的作业列表做短时缓存，开销随运行中的作业数增长，不随排队任务数增长 | 15 个作业并存时每请求 CPU 583 → 418 微秒 |
| 模型调用限流 | `llm_concurrency`（默认 8）限制全集群同时在途的模型调用数，避免把接口打到限流 | 有测试，无基准 |
| 历史压缩 | agent 历史超过 `context_chars`（默认 24,000 字符）后，旧的工具结果只留开头 200 字符，任务本身和最近几轮不动 | 长任务的 token 成本不再随步数平方增长；有测试，真实模型上的效果未测 |

混合负载（同上配置、不注入故障）总耗时 7.3 → 4.9 秒。下面的故障注入结果是第二轮优化之后的。

### 高频混合负载（6 台模拟手机 × 4 槽位）

五类任务同时提交：高频短任务、批量 agent（3 步工具调用加作答，每步存检查点，模型延迟模拟为 50 ms）、一拆 32 的扇出 agent、480 次 agent 运行的评测批、CPU map-reduce。`python bench/workload.py --chaos 0.6 --scale 5` 的一次结果：

| 类别 | 任务数 | 结果正确 | 全部完成于 | 排队等待 p50 / p99 |
|---|---|---|---|---|
| 高频短任务 | 15,000 | 是 | 16.3 s | 8.7 / 14.3 s |
| 批量 agent | 1,200 | 是 | 29.4 s | 17.2 / 24.8 s |
| 扇出 agent（1 + 32） | 33 | 是 | 4.4 s | 0.7 / 1.6 s |
| 评测批（480 次运行） | 30 块 | 是，与本机逐题一致 | 7.9 s | 1.0 / 3.7 s |
| CPU map-reduce | 41 | 是 | 13.6 s | 3.2 / 8.9 s |

合计 16,304 个任务用时 29.4 秒（约 554 任务/秒；第一轮优化后是 41.3 秒），期间 23 次杀工人、73 个租约丢失后重发，没有任务最终失败。小 job 不再被大批量拖住；大批量自身的排队时间取决于总槽位数。CPU 类任务没有变快，因为这台机器只有 2 个核，它本来就被算力卡住。

### 哪种语言最快

同一算法、同一协议，各语言各实现一遍（`bench/lang/`）：

| 语言 | CPU 密集（试除法数质数，1000 万个数） | 调度热路径（HTTP + JSON + HMAC，每请求服务器 CPU） | 空闲内存 |
|---|---|---|---|
| Rust | 1.14 s | 21 µs | 2 MB |
| JavaScript（Bun / Node） | 1.18 / 1.23 s | 29 / 30 µs | 33 / 40 MB |
| Go | 1.87 s | 31 µs | 7 MB |
| C（gcc -O3） | 1.87 s | 未测 | |
| Java | 1.87 s | 未测 | |
| Python | 约 45 s（按 100 万个数 4.46 s 折算） | 141 µs（完整协调器 433 µs） | 18 MB |

结论：

- **纯计算**：Rust 最快，JavaScript 紧随其后，Go / C / Java 慢约 1.6 倍（这个算法卡在 64 位整数除法上，换算法排序会变），Python 慢 25–40 倍。
- **调度转发**：Rust 最省，Go 和 JavaScript 相近，Python 每请求贵 5–7 倍。Go 和 Rust 能用满多核，Node 和 Python 基本是单核。
- **agent 任务本身**：语言几乎无关。Python 的 agent 循环每步开销实测约 16 µs，而一次模型调用是秒级。

所以目前的分工是合理的：工人和 agent 循环用 Python（Termux 里装起来最省事），重计算的内核用 Rust / C / Go 编译成二进制，通过 `shell` 任务或插件调用。协调器用 Python 经 HTTP 能撑约 1,000 任务/秒，几十台手机跑 agent 远用不到；真要再快，改写成 Go 最划算（单个静态二进制、多核、内存小），Rust 再快三成左右但开发成本更高。

## 安全

- 所有请求用共享 token 做 HMAC 签名，带时间戳，窗口 5 分钟。**没有 TLS**：请只在可信局域网里用，或者套一层 WireGuard / Tailscale。时钟不准的手机会自动向协调器校准。
- API key 只在协调器上。手机通过 `/llm` 代理调用模型，协调器检查调用者确实持有该任务的租约，并按 job 扣 token 预算。二手手机丢了、被刷了，泄漏的只是集群 token，换掉即可。
- `python` / `shell` 任务就是远程执行代码。只在你自己的手机上开 `--allow-code` / `--allow-shell`，并且只让你信任的人拿到 token。
- agent 的 `http_get` 拒绝内网、回环和链路本地地址，防止它被网页内容诱导去探你的家庭网络。agent 读到的网页是不可信输入，别给能上网的 agent 同时开 shell。
- 协调器只在带 `--media-root` 启动时才向手机提供文件，而且只提供这个目录里面的：`..`、绝对路径和指向目录外的软链接都会被拒绝。不要把这个目录设成家目录或根目录。
- 手机处理的图片和视频来自你的数据，但数据可能是从别处导出的。ffmpeg 只被允许读本地文件，播放列表一类“会让 ffmpeg 再去打开别的文件或网址”的格式在交给它之前就被拒绝。
- 操作手机界面的能力默认关闭，要在每台手机的工人上用 `--allow-ui` 打开。打开之后，拿到集群 token 的人就能让这台手机在任务列出的应用里点按和输入，所以只在专门用来干活的手机上开，不要在装着你个人账号、支付应用的手机上开。agent 读到的界面文字是不可信输入：提示词要求它不执行界面上的指令，但真正兜底的是上面那些写死在代码里的限制。
- 自我改进循环产出的版本不会自动上线，`promote` 需要人确认。

## 二手手机的硬件提醒

长期插电满负荷跑的旧电池是这类集群唯一真正危险的地方。

- 鼓包的电池直接淘汰，不要上架。
- 能限制充电上限的机型设到 60–80%；不能的用定时插座间歇供电。
- 手机之间留缝，加个 USB 风扇；`--max-temp` 宁可设低。
- 放在不可燃的表面上，别塞进封闭抽屉里。

## 已验证与未验证

已验证（每次推送自动重跑，见仓库的 Actions 页）：

- 182 个测试在 Linux 上通过（Python 3.11 和 3.14），其中图片和视频的测试用真实的 ffmpeg。
- 同样的测试和集群演示在 Termux 官方环境镜像里通过。
- 在 Android 11 和 Android 14 模拟器上，用真实的 Termux 和 Termux:API 应用：161 个测试通过；内容提取流水线的端到端自检通过；用 Termux 自己的 ffmpeg 缩图、抽帧的端到端自检通过；集群演示在持续杀工人的情况下结果正确，包括作为 Termux 自己的进程运行时；机型、安卓版本、电量、电池温度都能读到，电量低且未充电时手机判定自己该休息。
- 安卓故障模型（发热、掉电、断网、冻结、杀后台、慢机、时钟错误）下，三个随机种子的混合负载结果全部正确。
- 改进循环在本机和模拟集群上都跑通，作弊候选被拦截，日志和存档可检测篡改。
- 自动操作界面：在 Android 11 和 Android 14 模拟器上，从电脑通过 adb 读出系统设置的真实界面，滑动找到并点开“Battery”，再返回；离开允许的应用后拒绝继续操作。同样的步骤作为集群任务，经协调器和工人下发执行，也通过。各项限制（不输密码、不点付款、在验证码和权限弹窗处停下、不出应用名单、掉线不重做）在假手机上逐条测过。

未验证，请当作待办：

- **没有在实体手机上跑过。** 模拟器不发热、网络稳定、没有厂商定制系统。真机上的热节流、Wi-Fi 抖动、各品牌的杀后台策略，以及连续运行几天的稳定性，都还没有数据。
- **真实模型只跑过一次，而且只有文字。** 2026-12-25 在一台 Mac 上（协调器加一个工人，模型名设为 `claude-haiku-5-5`）对 200 条公开的电商评价跑了 `extract`，结果见下面的“一次真实模型运行”。除此之外：OpenAI 兼容接口没有对真实服务跑过；带图片的请求只对照过两家的公开文档、对着本地替身测过；agent 和改进循环没有用真实模型跑过。
- **真实模型看图、看视频帧的效果没有数据。** 测试里的替身只会认颜色，它证明的是文件、缩放、抽帧、顺序、传输都对，不是理解得对。手机上 ffmpeg 的处理速度也只在云主机和模拟器上量过。
- **自动操作界面只在模拟器的系统设置上验证过。** 没有在实体手机上操作过；“手机控制自己”（Termux 里用无线调试连回本机）这种接法没有验证过，验证的是从电脑通过 adb 控制；没有让真实模型决定过操作步骤（模拟器上走的是固定脚本，模型那一环只对着替身测过）；没有在任何第三方应用上试过；中文输入只在假手机上测过。
- 改进循环的全部数字来自模拟模型，换成真实模型后噪声水平、接受率和成本都要重新量。
- 规模只测到 6 个工人进程、单个 job 3 万任务、一次 1.6 万任务的混合负载、一次 100 万行的内容提取。上百台手机没有数据；每个槽位占协调器一个线程，几百个槽位以上需要换成事件驱动的服务端。
- 性能数字来自 x86 云主机，不是 ARM 手机。

### 一次真实模型运行

用 `bench/realtext/get_sample.py` 取的 200 条公开电商评价（10 个品类 × 好评/差评，每格 10 条），与语料自带的标签比对：

| 项目 | 结果 |
|---|---|
| 答案合规 | 198 / 200，另 2 条修正一次后仍不合规 |
| 用量 | 142,291 token，平均每条 711.5 |
| 褒贬一致 | 181 / 198 = 91.4%（95% 区间 86.7% – 94.6%） |
| 品类一致 | 150 / 198 = 75.8%（95% 区间 69.3% – 81.2%） |
| 品类里模型留空的 | 41 条 |
| 品类里模型作答的 | 157 条，其中一致 150 条 = 95.5%（95% 区间 91.1% – 97.8%） |

品类一致率低，主要是因为留空：提示词要求“确实无法判断就留空”，而这份语料的品类标签来自商品页面，不是来自评价文字。按同样的种子抽出同一批评价来读，洗发水那 20 条里有十一二条通篇只讲物流、价格和真假，看不出是什么商品，模型在这一类留空了 11 条。真正答错的 7 条里有 3 条是把平板判成手机。褒贬的 17 处不一致没有逐条核对过原因。

这只是一次运行、一个模型、一份公开数据，说明真实模型这条路是通的，不代表在你的数据上也是这个水平。

## 局限

- 协调器是单点。它挂了任务不丢，但集群停摆直到它回来。
- 结果和检查点存在 SQLite 里，单个结果上限 8 MB。图片和视频走单独的分块下载，不经过任务结果；默认单个文件上限 300 MB。
- 视频只看画面，不听声音；抽帧是均匀抽取，不会专门去找镜头切换的位置。
- 历史任务和事件不会自动清理，定期运行 `python -m droidhive prune --db hive.db --days 7`。
- agent 用“回复一个 JSON”的文本协议调用工具，兼容任何模型，但不如原生 tool-use 接口稳。
- 改进循环的隔离靠结构保证（改进者只拿到传给它的数据，候选只能是 schema 内的数据）。如果你接入一个能执行任意代码的改进者，请让它在读不到 `sealed/` 的独立用户下运行。
- 留出集被反复使用后仍会被慢慢过拟合，所以才有 `final`。接受了很多修改而 `final` 不涨时，提高门槛并轮换留出集。

## 目录

```
droidhive/
  hive.py          协调器核心：任务库、DAG、租约、重试、推测执行、LLM 代理
  coordinator.py   HTTP 服务与状态页
  worker.py        手机端工人
  device.py        设备探测与温度/电量节流
  executors.py     任务种类：python / shell / agent / bench，及插件注册
  client.py        提交任务、map-reduce、批量 agent
  agent/           工具循环、工具、模型接口（含模拟模型）
  evolve/          改进循环；frozen/ 里是评测器和门槛
  extract/         内容批量提取与分析：字段定义、抽取任务、流式运行与续跑、统计与报告、标注表与估算、合成数据
  media.py         手机端的图片缩放与视频抽帧（ffmpeg），文件分块下载
  ui.py            操作手机界面：读界面、点按、输入、滑动，以及写死的限制
  uisim.py         测试用的假手机和假 adb
  simcluster.py    本机模拟集群与故障注入
  androidsim.py    安卓故障模型：发热、掉电、断网、冻结、杀后台、时钟错误
scripts/           Termux 启动脚本；无手机时的测试脚本
.github/workflows/ 持续集成：测试、Termux 镜像、安卓模拟器
bench/             压测与各语言对比（core_bench.py、workload.py、lang/）
tests/             182 个测试
examples/          示例
```

## 许可

MIT
