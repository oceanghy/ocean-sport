#!/usr/bin/env bash
set -euo pipefail

# ocean-sport (smon / sctl / sports) 一键安装脚本
# 用法:
#   ./install.sh          # 复制源码到 ~/.local/lib/smon 并安装命令
#   ./install.sh --dev    # 用软链接指向当前仓库（改代码立即生效，适合维护开发）

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
LIB_DIR="${HOME}/.local/lib"
CFG_DIR="${HOME}/.config/smon"
DEV_MODE=0

if [[ "${1:-}" == "--dev" ]]; then
  DEV_MODE=1
fi

echo "==> 检查 pyserial 依赖..."
if ! python3 -c "import serial" >/dev/null 2>&1; then
  echo "    未检测到 pyserial，尝试自动安装..."
  python3 -m pip install --user pyserial
fi

mkdir -p "${BIN_DIR}" "${LIB_DIR}" "${CFG_DIR}/profiles" "${CFG_DIR}/parsers"

echo "==> 安装库文件到 ${LIB_DIR}/smon ..."
rm -rf "${LIB_DIR}/smon"
if [[ "${DEV_MODE}" -eq 1 ]]; then
  ln -s "${REPO_DIR}/src/smon" "${LIB_DIR}/smon"
  echo "    (开发模式：软链接 -> ${REPO_DIR}/src/smon)"
else
  cp -r "${REPO_DIR}/src/smon" "${LIB_DIR}/smon"
fi

echo "==> 安装启动命令到 ${BIN_DIR} ..."
cat > "${BIN_DIR}/smon" <<'EOF'
#!/usr/bin/env python3
"""ocean-sport (smon / sctl / sports) 统一启动入口。"""

import os
import sys

LIB_DIR = os.path.expanduser("~/.local/lib")
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

from smon.cli import main

if __name__ == "__main__":
    main()
EOF
chmod +x "${BIN_DIR}/smon"
ln -sf "${BIN_DIR}/smon" "${BIN_DIR}/sctl"
ln -sf "${BIN_DIR}/smon" "${BIN_DIR}/sports"

echo "==> 初始化默认配置（已有配置不会覆盖）..."
if [[ ! -f "${CFG_DIR}/config.json" ]]; then
  cat > "${CFG_DIR}/config.json" <<'EOF'
{
  "default_profile": "generic",
  "log_dir": "~/serial-logs",
  "aliases": {}
}
EOF
fi

if [[ ! -f "${CFG_DIR}/profiles/generic.json" ]]; then
  cp "${REPO_DIR}/profiles/generic.json" "${CFG_DIR}/profiles/generic.json"
fi

if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]]; then
  echo ""
  echo "[提示] 你的 PATH 尚未包含 ${BIN_DIR}，请把下面这行加入 ~/.bashrc 或 ~/.zshrc："
  echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
fi

echo ""
echo "✅ 安装完成！可以运行以下命令验证："
echo "  sports          # 查看本机串口设备"
echo "  smon profiles   # 查看已有配置"
echo "  sctl list       # 查看当前配置可用指令"
