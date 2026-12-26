#!/bin/bash
# DroidHive 在这台 Mac 上的一键测试。
# 在访达里双击这个文件，或在终端里执行：bash scripts/mac-test.command
#
# 先跑不需要模型的部分（代码更新、体检、全部测试、模拟集群、提取流程自检），
# 然后问你要一次模型的 key：粘贴后回车，输入时屏幕上不显示，也不会写进任何文件；
# 直接回车就跳过真实模型的部分。全部输出同时保存在仓库目录的 mac-test.log 里。

SELF="$0"
cd "$(dirname "$0")" || exit 1
[ -d droidhive ] || cd ..
[ -d droidhive ] || { echo "找不到 droidhive 目录，请把这个文件放在仓库里再运行"; exit 1; }

# 先更新代码；如果仓库里的这个脚本比正在运行的新，就换用新的，这样以后只需要双击同一个文件
if [ -z "$DH_SELF_UPDATED" ]; then
  PULL_OUT="$(git pull --ff-only 2>&1)"; export DH_PULL_RC=$?
  export DH_PULL_OUT="$PULL_OUT"
  if [ -f scripts/mac-test.command ] && ! cmp -s "$SELF" scripts/mac-test.command; then
    export DH_SELF_UPDATED=1
    exec bash scripts/mac-test.command
  fi
fi

printf "不用模型的那部分检查（约 5 分钟）要重跑吗？直接回车 = 重跑；输入 s 再回车 = 跳过："
read -r SKIP_LOCAL
LOG="$PWD/mac-test.log"
exec > >(tee "$LOG") 2>&1
ulimit -n 4096 2>/dev/null          # macOS 默认只允许同时打开 256 个文件，集群测试不够用
export PYTHONWARNINGS=ignore PYTHONIOENCODING=utf-8

PY=""
for c in python python3 python3.14 python3.13 python3.12 python3.11; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "需要 Python 3.11 或更高版本（brew install python）"; exit 1; }

RESULTS=()
record() {  # record <退出码> <用时秒> <名字>
  if [ "$1" -eq 0 ]; then RESULTS+=("通过  ${3}（${2} 秒）"); else RESULTS+=("失败  ${3}（退出码 ${1}）"); fi
}
step() {    # step <名字> <命令...>   命令里不能带 key
  local name="$1" t=$SECONDS; shift
  echo; echo "== $name"; echo "\$ $*"
  "$@"; local rc=$?
  record $rc $((SECONDS - t)) "$name"
  return $rc
}
skip() { echo; echo "== $1"; echo "跳过：$2"; RESULTS+=("跳过  $1：$2"); }

echo "DroidHive 测试 · $(date '+%Y-%m-%d %H:%M') · $(sw_vers -productName 2>/dev/null) $(sw_vers -productVersion 2>/dev/null) · $(uname -m) · $("$PY" -V 2>&1)（$(command -v "$PY")）"

echo; echo "== 更新代码"; echo "\$ git pull --ff-only"; echo "$DH_PULL_OUT" | tail -4
record "${DH_PULL_RC:-0}" 0 "更新代码（现在是 $(git log --oneline -1 | cut -c1-60)）"
step "体检" "$PY" -m droidhive doctor
if [ "$SKIP_LOCAL" = "s" ] || [ "$SKIP_LOCAL" = "S" ]; then
  RESULTS+=("跳过  不用模型的检查：这次选择了跳过")
else
  if [ -z "$QUICK" ]; then
    step "全部测试" "$PY" -m unittest discover -s tests -t .
  fi
  step "模拟集群（6 台假手机，随机杀进程）" "$PY" -m droidhive sim
  step "内容提取自检（合成数据，模拟模型）" "$PY" -m droidhive extract demo --items 1000 --out mac_demo
  if command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1; then
    step "图片和视频自检（替身模型）" "$PY" -m droidhive extract demo --media --out mac_media_demo
  else
    skip "图片和视频自检" "没有装 ffmpeg（brew install ffmpeg）"
  fi
fi
if command -v adb >/dev/null 2>&1 && [ "$(adb devices 2>/dev/null | grep -c 'device$')" = "1" ]; then
  step "操作手机界面体检（已连接的那台手机）" "$PY" -m droidhive ui check
else
  skip "操作手机界面体检" "adb 没有装，或者连接的手机不是恰好一台"
fi

echo
echo "== 真实模型"
printf "粘贴 Anthropic 的 API key 后回车（输入不会显示；直接回车跳过这一部分）："
IFS= read -rs KEY
echo
if [ -z "$KEY" ]; then
  RESULTS+=("跳过  真实模型：没有输入 key")
else
  MODEL="${DROIDHIVE_MODEL:-claude-haiku-5-5}"
  PORT=18787
  URL="http://127.0.0.1:$PORT"
  export DROIDHIVE_TOKEN="$("$PY" -c 'import secrets; print(secrets.token_hex(16))')"
  echo "模型：${MODEL}；协调器只监听本机 ${URL}；key 只交给协调器进程，不交给工人"
  ANTHROPIC_API_KEY="$KEY" DROIDHIVE_LLM=anthropic DROIDHIVE_MODEL="$MODEL" \
    "$PY" -m droidhive coordinator --host 127.0.0.1 --port "$PORT" --db mac-test-hive.db > mac-coordinator.log 2>&1 &
  CO=$!
  "$PY" -m droidhive worker --coordinator "$URL" --state-dir .mac-test-worker > mac-worker.log 2>&1 &
  WK=$!
  trap 'kill $CO $WK 2>/dev/null' EXIT
  up=1
  for _ in $(seq 1 40); do
    if "$PY" -m droidhive status --coordinator "$URL" >/dev/null 2>&1; then up=0; break; fi
    sleep 0.5
  done
  record $up 0 "启动协调器和一个工人"
  if [ $up -ne 0 ]; then
    echo "协调器没有起来，日志："; tail -5 mac-coordinator.log
  else
    if step "真实模型：3 行样例" "$PY" -m droidhive extract run --input examples/sample_posts.csv --coordinator "$URL" --out mac_try_out; then
      step "取 200 条公开评价（带标签）" "$PY" bench/realtext/get_sample.py
      step "真实模型：一次一条 对比 一次 8 条" "$PY" bench/realtext/ab.py --coordinator "$URL" --batch 8
      # 输出为什么这么长：把模型的原始回复存下来看（各 20 多条，花费很小）
      REVIEWS="--input real_sample/reviews.jsonl --schema bench/realtext/review_schema.json"
      step "真实模型：保存原始回复（一次一条）" "$PY" -m droidhive extract run $REVIEWS --coordinator "$URL" --sample 20 --keep-raw --out mac_raw_single
      step "真实模型：保存原始回复（一次 8 条）" "$PY" -m droidhive extract run $REVIEWS --coordinator "$URL" --sample 24 --batch 8 --keep-raw --out mac_raw_batch8
      step "真实模型：一次 8 条 对比 一次 8 条并要求紧凑输出" "$PY" bench/realtext/ab.py --coordinator "$URL" --base-batch 8 --batch 8 --terse
    else
      echo "3 行样例没有跑通（上面“what the phones reported”一行是接口返回的原因，常见的是 key 或模型名不对），后面的真实模型步骤不再继续。"
      up=1
    fi
  fi
  kill $CO $WK 2>/dev/null
  wait $CO $WK 2>/dev/null
  trap - EXIT
  if [ $up -ne 0 ]; then
    RESULTS+=("跳过  真实模型的其余步骤：前一步没有跑通")
  elif command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1; then
    echo; echo "== 真实模型：图片和视频"; echo "\$ $PY -m droidhive extract demo --media --real --out mac_media_real"
    t=$SECONDS
    ANTHROPIC_API_KEY="$KEY" DROIDHIVE_LLM=anthropic DROIDHIVE_MODEL="$MODEL" \
      "$PY" -m droidhive extract demo --media --real --out mac_media_real
    record $? $((SECONDS - t)) "真实模型：图片和视频"
  else
    RESULTS+=("跳过  真实模型：图片和视频：没有装 ffmpeg（brew install ffmpeg）")
  fi
  unset KEY
fi

echo
echo "================ 汇总 ================"
for r in "${RESULTS[@]}"; do echo "$r"; done
echo "全部输出在 $LOG"
sleep 1
