#!/bin/bash
# DroidHive 真机工人：让插在这台电脑上的安卓手机自己干活（手机当算力，不是被电脑操作）。
# 在访达里双击这个文件，或在终端里执行：bash scripts/phone-workers.command
#
# 它在每台手机上做的事：
#   1. 没有 Termux 就装一个：从 Termux 官方的 GitHub 发布页下载安装包（调试版，几十 MB），用 adb 装到手机上。
#      用调试版是因为只有它允许电脑通过 adb 进到 Termux 里把后面的事做完，不用在手机上敲命令。
#   2. 在 Termux 里装 python 和 ffmpeg（手机要连着能上网的 Wi-Fi；第一次每台要几分钟）。
#   3. 把这个仓库的代码通过 USB 线拷进手机的 Termux（~/dh-bench）。
# 然后协调器跑在这台电脑上（只听 127.0.0.1），每台手机通过 adb reverse 沿着 USB 线连回来，
# 在手机上跑：质数 map-reduce、会自己拆分任务的 agent、内容提取（中途杀掉一个工人）、图片和视频抽帧。
# 每一项都和已知答案核对。不用真实模型，不需要 key。
# 现在默认跑的是对比（见下面 FLAGS 一行）：同一个质数任务，在每台手机上不用任何框架直接起 4 个、8 个进程算，
# 再用 DroidHive 算，再试着把 Celery（连同它要用的 redis）和 Ray 装进 Termux 算，并列比较。
# 电池到 43°C 的手机会被要求休息，到 47°C 整个测试停下。
# 要跑全套工作负载：DH_PHONE_FLAGS="--media --tests" bash scripts/phone-workers.command
#
# 开始前请在手机上：连好 Wi-Fi，解锁并保持亮屏。
# 小米 / 红米：开发者选项里打开“USB 安装”；安装时手机会弹窗，10 秒内点“继续安装”。

SELF="$0"
cd "$(dirname "$0")" || exit 1
[ -d droidhive ] || cd ..
[ -d droidhive ] || { echo "找不到 droidhive 目录，请把这个文件放在仓库里再运行"; exit 1; }

if [ -z "$DH_SELF_UPDATED" ]; then
  PULL_OUT="$(git pull --ff-only 2>&1)"; export DH_PULL_RC=$?
  export DH_PULL_OUT="$PULL_OUT"
  if [ -f scripts/phone-workers.command ] && ! cmp -s "$SELF" scripts/phone-workers.command; then
    export DH_SELF_UPDATED=1
    exec bash scripts/phone-workers.command
  fi
fi

LOG="$PWD/phone-workers.log"
exec > >(tee "$LOG") 2>&1
ulimit -n 4096 2>/dev/null
export PYTHONWARNINGS=ignore PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1

PY=""
for c in python python3 python3.14 python3.13 python3.12 python3.11; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "需要 Python 3.11 或更高版本（brew install python）"; exit 1; }

echo "DroidHive 真机工人 · $(date '+%Y-%m-%d %H:%M') · $(sw_vers -productName 2>/dev/null) $(sw_vers -productVersion 2>/dev/null) · $("$PY" -V 2>&1) · 代码 $(git log --oneline -1 | cut -c1-50)"
echo "$DH_PULL_OUT" | tail -2

if ! command -v adb >/dev/null 2>&1; then
  echo "这台电脑上没有 adb。安装：brew install android-platform-tools"
  exit 1
fi
echo; echo "\$ adb devices -l"
adb devices -l

# 这一行决定跑什么；要改规模或加上手机里的全套测试（--tests），改这里。
FLAGS="${DH_PHONE_FLAGS:---no-workloads --baseline 4,8 --try celery,ray}"
echo; echo "\$ $PY bench/phone_workers.py $FLAGS"
t=$SECONDS
"$PY" bench/phone_workers.py $FLAGS
RC=$?
echo
echo "================ 汇总 ================"
if [ "$RC" -eq 0 ]; then echo "通过  手机当工人，结果全部核对无误（$((SECONDS - t)) 秒）"; else echo "失败  退出码 ${RC}（$((SECONDS - t)) 秒），原因见上面"; fi
echo "全部输出在 ${LOG}；每台手机上工人的输出在 phone-workers-<名字>.log"
sleep 1
