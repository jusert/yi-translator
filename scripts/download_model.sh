#!/usr/bin/env bash
# 下载「译阅」可选的高质量翻译模型 Hy-MT3-7B-GGUF（默认 Q4_K_M，约 5.2GB）。
#
# 用法：
#   ./scripts/download_model.sh                 # 下载 Q4_K_M 到默认目录（./data/models/translation/hy-mt3-7b）
#   ./scripts/download_model.sh --quant Q8_0    # 下载 Q8_0（约 8.7GB，12GB 显存也放得下）
#   ./scripts/download_model.sh --dest /path    # 自定义保存目录
#   ./scripts/download_model.sh --mirror hf-mirror|modelscope|huggingface|auto
#   ./scripts/download_model.sh --check         # 只检查是否已下载（不下载）
#
# 支持断点续传（重复运行会接着下）。下载完成后在界面「模型」下拉框选择「高质量 · Hy-MT3 7B」，
# 或执行 ./scripts/yi model set quality（会重启本地翻译服务，请先暂停正在翻译的任务）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
QUANT="Q4_K_M"
DEST="${HYMT3_7B_DEST:-$ROOT/data/models/translation/hy-mt3-7b}"
MIRROR="${HYMT3_7B_MIRROR:-auto}"
CHECK_ONLY=0
REPO_MS="Tencent-Hunyuan/Hy-MT3-7B-GGUF"
REPO_HF="tencent/Hy-MT3-7B-GGUF"

while [ $# -gt 0 ]; do
  case "$1" in
    --quant) QUANT="${2:-}"; shift 2 ;;
    --dest) DEST="${2:-}"; shift 2 ;;
    --mirror) MIRROR="${2:-}"; shift 2 ;;
    --check) CHECK_ONLY=1; shift ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1（--help 查看用法）" >&2; exit 2 ;;
  esac
done

case "$QUANT" in
  Q4_K_M) SIZE=5145531232; SHA="e08a5098918c6615e1a84fbe714637237bfdc832e17761bdde4bb65878eb17c9" ;;
  Q8_0)   SIZE=8725748608; SHA="f116ef733c802630375183ba5f6c8f92506f2d354ed708f5b2b9efb7cf621849" ;;
  IQ2)    SIZE=3868365664; SHA="78a1aea29301d7aab917ce9fe29ed22f37713ea4c2a61bd0459d307930977e50" ;;
  *) echo "不支持的量化：$QUANT（可选 Q4_K_M / Q8_0 / IQ2）" >&2; exit 2 ;;
esac

FILE="Hy-MT3-7B-${QUANT}.gguf"
FINAL="${DEST}/${FILE}"
PART="${FINAL}.part"

ms_url() { printf 'https://www.modelscope.cn/api/v1/models/%s/repo?Revision=master&FilePath=%s' "$REPO_MS" "$FILE"; }
hfmirror_url() { printf 'https://hf-mirror.com/%s/resolve/main/%s' "$REPO_HF" "$FILE"; }
hf_url() { printf 'https://huggingface.co/%s/resolve/main/%s' "$REPO_HF" "$FILE"; }

check_complete() {
  [ -f "$FINAL" ] || return 1
  local actual
  actual=$(stat -c %s "$FINAL" 2>/dev/null || echo 0)
  [ "$actual" = "$SIZE" ]
}

if check_complete; then
  echo "✓ 高质量模型已存在：$FINAL（$((SIZE / 1000000)) MB）"
  echo "  在界面「模型」下拉框选择「高质量 · Hy-MT3 7B」，或运行： ./scripts/yi model set quality"
  exit 0
fi
if [ "$CHECK_ONLY" = "1" ]; then
  echo "✗ 尚未下载完整模型：$FINAL"
  echo "  运行 ./scripts/download_model.sh 下载 ${QUANT}（约 $((SIZE / 1000000)) MB）"
  exit 1
fi

command -v curl >/dev/null 2>&1 || { echo "需要 curl 才能下载模型" >&2; exit 1; }
mkdir -p "$DEST"
AVAIL_KB=$(df -Pk "$DEST" | awk 'NR==2 {print $4}')
NEED_KB=$((SIZE / 1024 + 262144))
if [ "${AVAIL_KB:-0}" -lt "$NEED_KB" ]; then
  echo "磁盘空间不足：需要约 $((NEED_KB / 1024)) MB，可用 $((AVAIL_KB / 1024)) MB（目录 $DEST）" >&2
  exit 1
fi

download_from() {
  local label="$1" url="$2"
  echo "→ [$label] 下载 ${FILE}（约 $((SIZE / 1000000)) MB，支持断点续传）"
  local progress=(-sS)
  if [ -t 2 ]; then progress=(--progress-bar); fi
  if curl -L --fail --retry 8 --retry-delay 3 -C - "${progress[@]}" -o "$PART" "$url"; then
    return 0
  fi
  echo "  [$label] 下载中断/失败" >&2
  return 1
}

case "$MIRROR" in
  modelscope) CANDIDATES=("modelscope $(ms_url)") ;;
  hf-mirror)  CANDIDATES=("hf-mirror $(hfmirror_url)") ;;
  huggingface) CANDIDATES=("huggingface $(hf_url)") ;;
  auto)       CANDIDATES=("modelscope $(ms_url)" "hf-mirror $(hfmirror_url)" "huggingface $(hf_url)") ;;
  *) echo "未知 --mirror：$MIRROR（auto/modelscope/hf-mirror/huggingface）" >&2; exit 2 ;;
esac

OK=0
for entry in "${CANDIDATES[@]}"; do
  label="${entry%% *}"
  url="${entry#* }"
  if download_from "$label" "$url"; then OK=1; break; fi
done
if [ "$OK" != "1" ]; then
  echo "下载失败：可尝试加 --mirror hf-mirror 或 --mirror modelscope，或检查网络/代理设置" >&2
  exit 1
fi

ACTUAL=$(stat -c %s "$PART" 2>/dev/null || echo 0)
if [ "$ACTUAL" != "$SIZE" ]; then
  echo "文件大小不匹配：期望 $SIZE 字节，实际 $ACTUAL 字节。可重新运行本脚本续传。" >&2
  exit 1
fi
if command -v sha256sum >/dev/null 2>&1; then
  echo "→ 校验 SHA256…"
  GOT=$(sha256sum "$PART" | awk '{print $1}')
  if [ "$GOT" != "$SHA" ]; then
    echo "SHA256 校验失败（$GOT ≠ $SHA）。文件可能损坏，已删除 .part，请重试。" >&2
    rm -f "$PART"
    exit 1
  fi
fi
mv -f "$PART" "$FINAL"
echo "✓ 下载完成：$FINAL"
echo "  在界面「模型」下拉框选择「高质量 · Hy-MT3 7B」，或运行： ./scripts/yi model set quality"
echo "  若自定义了 --dest 路径，请同步修改项目根目录 config.json 的 models.quality（支持相对路径）"
