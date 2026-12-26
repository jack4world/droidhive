#!/bin/bash
# DroidHive 真机测试：检查插在这台电脑上的安卓手机能不能被操作。
# 在访达里双击这个文件，或在终端里执行：bash scripts/phone-test.command
#
# 对每台手机只做只读的事：打开系统“设置”，点开一项（电池、显示之类），再返回。
# 不安装任何东西，不改任何设置，不离开“设置”这个应用。
# 之后可以选做一步真实模型的测试（要输一次 key，输入不显示）：让模型自己在设置里找出 Android 版本。
#
# 开始前请在每台手机上：打开“USB 调试”，在弹窗里点“允许”，解锁并保持亮屏。
# 有些牌子还要多开一个开关，否则只能看、不能点：
#   小米 / 红米 / POCO：开发者选项里的“USB 调试（安全设置）”；OPPO / realme / 一加：“禁止权限监控”；vivo：“USB 模拟点击”。

SELF="$0"
cd "$(dirname "$0")" || exit 1
[ -d droidhive ] || cd ..
[ -d droidhive ] || { echo "找不到 droidhive 目录，请把这个文件放在仓库里再运行"; exit 1; }

if [ -z "$DH_SELF_UPDATED" ]; then
  PULL_OUT="$(git pull --ff-only 2>&1)"; export DH_PULL_RC=$?
  export DH_PULL_OUT="$PULL_OUT"
  if [ -f scripts/phone-test.command ] && ! cmp -s "$SELF" scripts/phone-test.command; then
    export DH_SELF_UPDATED=1
    exec bash scripts/phone-test.command
  fi
fi

LOG="$PWD/phone-test.log"
exec > >(tee "$LOG") 2>&1
ulimit -n 4096 2>/dev/null
export PYTHONWARNINGS=ignore PYTHONIOENCODING=utf-8

PY=""
for c in python python3 python3.14 python3.13 python3.12 python3.11; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "需要 Python 3.11 或更高版本（brew install python）"; exit 1; }

RESULTS=()
record() { if [ "$1" -eq 0 ]; then RESULTS+=("通过  ${3}（${2} 秒）"); else RESULTS+=("失败  ${3}（退出码 ${1}）"); fi; }
step() {
  local name="$1" t=$SECONDS; shift
  echo; echo "== $name"; echo "\$ $*"
  "$@"; local rc=$?
  record $rc $((SECONDS - t)) "$name"
  return $rc
}

echo "DroidHive 真机测试 · $(date '+%Y-%m-%d %H:%M') · $(sw_vers -productName 2>/dev/null) $(sw_vers -productVersion 2>/dev/null) · $("$PY" -V 2>&1) · 代码 $(git log --oneline -1 | cut -c1-50)"
echo "$DH_PULL_OUT" | tail -2

if ! command -v adb >/dev/null 2>&1; then
  echo "这台电脑上没有 adb。安装：brew install android-platform-tools"
  exit 1
fi

echo; echo "== adb 看到的设备"; echo "\$ adb devices -l"
adb devices -l
echo "插着却没有出现在上面的手机：还没打开“USB 调试”，或通知栏里 USB 用途是“仅充电”（改成“传输文件”），或这根线只能充电。"
echo "华为 / 荣耀：开发人员选项里除了“USB 调试”，还要打开“‘仅充电’模式下允许 ADB 调试”。"
SERIALS=$(adb devices | awk 'NR > 1 && $2 == "device" {print $1}')
WAITING=$(adb devices | awk 'NR > 1 && NF >= 2 && $2 != "device" {print $1 "（" $2 "）"}')
if [ -n "$WAITING" ]; then
  echo "这些还不能用：$WAITING"
  echo "unauthorized：看手机屏幕，在“允许 USB 调试吗”的弹窗里点允许。offline：重新插一下线。"
  RESULTS+=("注意  有手机还没有授权或不在线：$(echo $WAITING)")
fi
if [ -z "$SERIALS" ]; then
  echo "没有一台已授权的手机。处理好上面的提示后再双击一次。"
  exit 1
fi

for S in $SERIALS; do
  WHO="$(adb -s "$S" shell getprop ro.product.brand 2>/dev/null | tr -d '\r') $(adb -s "$S" shell getprop ro.product.model 2>/dev/null | tr -d '\r')，Android $(adb -s "$S" shell getprop ro.build.version.release 2>/dev/null | tr -d '\r')"
  # macOS 自带的 bash 会把变量名后面紧跟的中文标点当成变量名的一部分，所以这里都写成 ${...}
  echo; echo "== 手机 ${S}：${WHO}"
  echo "屏幕：$(adb -s "$S" shell wm size 2>/dev/null | tr -d '\r' | tail -1)；电量：$(adb -s "$S" shell dumpsys battery 2>/dev/null | tr -d '\r' | awk '/level:/ {print $2 "%"}')"
  step "体检 ${S}（${WHO}）：打开设置，点开一项，返回" "$PY" -m droidhive ui check --serial "$S"
done

step "所有手机同时作为集群里的工人，执行界面任务（固定步骤，不用模型）" "$PY" bench/ui_phones.py
CLUSTER_RC=$?

KEY=""
if [ "$CLUSTER_RC" -eq 2 ]; then
  RESULTS+=("跳过  真实模型操作手机：还没有一台手机可以操作")
else
  echo
  echo "== 真实模型（可选）：让模型自己在设置里找出 Android 版本，只读"
  printf "粘贴 Anthropic 的 API key 后回车（输入不会显示；直接回车跳过这一部分）："
  IFS= read -rs KEY
  echo
  [ -n "$KEY" ] || RESULTS+=("跳过  真实模型操作手机：没有输入 key")
fi
if [ -n "$KEY" ]; then
  MODEL="${DROIDHIVE_MODEL:-claude-haiku-5-5}"
  echo "模型：$MODEL"; echo "\$ $PY bench/ui_phones.py --model"
  t=$SECONDS
  ANTHROPIC_API_KEY="$KEY" DROIDHIVE_LLM=anthropic DROIDHIVE_MODEL="$MODEL" "$PY" bench/ui_phones.py --model
  record $? $((SECONDS - t)) "真实模型操作手机（只读：找出 Android 版本）"
  unset KEY
fi

echo
echo "================ 汇总 ================"
for r in "${RESULTS[@]}"; do echo "$r"; done
echo "全部输出在 $LOG"
sleep 1
