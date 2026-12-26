#!/bin/bash
# DroidHive：让真实模型在手机上的淘宝和闲鱼里按清单找货，加入购物车（闲鱼没有购物车按钮时点收藏）。
# 在访达里双击这个文件，或在终端里执行：bash scripts/shop-cart.command
#
# 它不会下单、结算、付款，不会点“我想要”，不会给卖家或客服发消息：带这些字的按钮由框架直接拒绝，
# 不取决于模型怎么想。遇到登录、验证码、滑块会停下来，等人处理。
#
# 开始前请在手机上：装好淘宝和闲鱼，登录你自己的账号，各打开一次把开屏的协议、权限弹窗点掉；解锁并保持亮屏。
# 第一次运行会给手机装 ADBKeyboard 输入法（用来输入中文），运行期间临时切到它，结束后切回原来的输入法。
# 需要输一次模型的 key（输入不显示）。清单是仓库目录下的 shop_list.json（你自己的文件，不进仓库；
# 格式见 examples/shop_list.example.json），默认只试清单里标了“先试”的那几件。

SELF="$0"
cd "$(dirname "$0")" || exit 1
[ -d droidhive ] || cd ..
[ -d droidhive ] || { echo "找不到 droidhive 目录，请把这个文件放在仓库里再运行"; exit 1; }

if [ -z "$DH_SELF_UPDATED" ]; then
  PULL_OUT="$(git pull --ff-only 2>&1)"; export DH_PULL_RC=$?
  export DH_PULL_OUT="$PULL_OUT"
  if [ -f scripts/shop-cart.command ] && ! cmp -s "$SELF" scripts/shop-cart.command; then
    export DH_SELF_UPDATED=1
    exec bash scripts/shop-cart.command
  fi
fi

LOG="$PWD/shop-cart.log"
exec > >(tee "$LOG") 2>&1
ulimit -n 4096 2>/dev/null
export PYTHONWARNINGS=ignore PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1

PY=""
for c in python python3 python3.14 python3.13 python3.12 python3.11; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "需要 Python 3.11 或更高版本（brew install python）"; exit 1; }

echo "DroidHive 找货任务 · $(date '+%Y-%m-%d %H:%M') · $("$PY" -V 2>&1) · 代码 $(git log --oneline -1 | cut -c1-50)"
echo "$DH_PULL_OUT" | tail -2
command -v adb >/dev/null 2>&1 || { echo "这台电脑上没有 adb。安装：brew install android-platform-tools"; exit 1; }
echo; echo "\$ adb devices -l"
adb devices -l

# 这一行决定找哪些：pilot（默认：清单里标了先试的）、all（全部），或清单里的编号，用逗号隔开
FLAGS="${DH_SHOP_FLAGS:---list shop_list.json --items pilot}"
[ -f shop_list.json ] || { echo "这个目录下没有 shop_list.json。照 examples/shop_list.example.json 的格式写一份再运行。"; exit 1; }
MODEL="${DROIDHIVE_MODEL:-claude-haiku-5-5}"
echo
printf "粘贴 Anthropic 的 API key 后回车（输入不会显示；直接回车就不运行）："
IFS= read -rs KEY
echo
if [ -z "$KEY" ]; then
  echo "没有输入 key，没有运行。"
else
  echo "模型：${MODEL}"; echo "\$ $PY bench/shop_cart.py $FLAGS"
  t=$SECONDS
  ANTHROPIC_API_KEY="$KEY" DROIDHIVE_LLM=anthropic DROIDHIVE_MODEL="$MODEL" "$PY" bench/shop_cart.py $FLAGS
  RC=$?
  unset KEY
  echo
  if [ "$RC" -eq 0 ]; then echo "通过  每一件都找到并放好了（$((SECONDS - t)) 秒）"; else echo "没有全部完成  退出码 ${RC}（$((SECONDS - t)) 秒），见上面"; fi
fi
echo "全部输出在 ${LOG}；每一步模型看到的界面在 shop_cart_out/ 里"
sleep 1
