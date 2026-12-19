#!/usr/bin/env bash
# 把 template/ 中缺失的文件铺进 <main-dir>; 已存在的文件一律跳过并报告.
# <main-dir> 不存在时, 先创建并 git init -b main (新建项目); 已存在时只补文件 (收编项目).
# 用法: scaffold.sh <main-dir> [项目名, 默认取 <main-dir> 上一级目录名]
set -euo pipefail

main_dir=$1
template_dir=$(cd "$(dirname "$0")/../template" && pwd)

if [[ ! -e $main_dir ]]; then
  mkdir -p "$main_dir"
  git -C "$main_dir" init -q -b main
  echo "初始化 git: $main_dir"
fi
main_dir=$(cd "$main_dir" && pwd)
name=${2:-$(basename "$(dirname "$main_dir")")}

# 逐个复制模板文件, 替换项目名占位符
cd "$template_dir"
find . -type f | sort | while read -r rel; do
  rel=${rel#./}
  dest=$main_dir/$rel
  if [[ -e $dest ]]; then
    echo "跳过 (已存在): $rel"
    continue
  fi
  mkdir -p "$(dirname "$dest")"
  sed "s|{{PROJECT}}|$name|g" "$rel" > "$dest"
  echo "创建: $rel"
done
