# ocean-sport (`smon` / `sctl` / `sports`)

一套面向嵌入式开发的**轻量、零冲突、多项目通用命令行串口工具箱**，适用于任意单片机（STM32 / ESP32 / RISC-V）、RTOS 开发板、Linux 单板及 4G/Wi-Fi AT 模组。

## 为什么做这个工具？

日常调试嵌入式板子时，传统图形化串口助手（CuteCom / IDE Serial Monitor）常见几个痛点：

- **串口独占冲突**：开着日志窗口就没法在另一个终端或脚本里发 AT 指令，必须关掉窗口再开。
- **刷屏废话淹没关键信息**：周期性心跳日志不停滚动，很难输入指令，也很难一眼看到真正报错。
- **板子一重启就断连**：重新上电或拔插 USB 转串口线后需要手动重连，甚至 `/dev/ttyUSB0` 和 `/dev/ttyUSB1` 编号还会互换。
- **每个项目波特率和常用指令都不同**：换一块板子就要重新翻文档记波特率和长指令。

`ocean-sport` 通过三个极简命令解决以上问题：

| 命令 | 定位 | 典型用途 |
| --- | --- | --- |
| `smon` | 串口日志监听 | 自动去噪、按模块过滤、断线重连、自动落盘、十六进制抓包、逐行耗时、崩溃地址翻译 |
| `sctl` | 串口指令发送 | 发送配置快捷指令或任意原始指令、一键组合体检、交互模式、插件化格式化回显 |
| `sports` | 串口状态面板 | 列出所有串口及其 USB 芯片/硬件序列号、查看谁占着端口、一键礼貌释放 `smon` 占用的串口 |

## 核心特性

- **零冲突共享复用**：`smon` 监听串口时自动在 `/tmp/smon-<dev>.sock` 建立本地共享通道；另一个终端运行 `sctl` 时自动通过该通道并发收发指令，彻底告别“串口被占用”。
- **多项目 JSON 配置**：把不同板子的波特率、换行符、去噪规则、模块过滤标签和常用快捷指令写进 `~/.config/smon/profiles/<项目名>.json`，或在项目代码目录放一份 `.smon.json` 自动生效。
- **硬件序列号自动认口**：通过 Linux `/dev/serial/by-id` 读取 USB 转串口芯片型号与唯一序列号，配置 `device_prefer_by_id` 后即使插拔导致 `ttyUSB0`/`ttyUSB1` 编号互换也能准确连对板子。
- **断线自动重连**：默认开启。板子硬重启、掉电或拔插 USB 线后自动在原地探测并在 0.5 秒内无缝续连。
- **烧录前一键礼貌让口**：执行 `sports --free /dev/ttyUSB0` 只会温和关闭我们自己的 `smon` 监听进程，绝不误杀其他外部软件。
- **十六进制抓包（`--hex`）与逐行时间差（`--delta`）**：支持直接查看原始二进制协议字节流，以及精确到毫秒的相邻日志间隔。
- **崩溃地址实时翻译（`--elf`）**：检测到崩溃堆栈中的十六进制地址时，自动调用本机 `llvm-addr2line` / `arm-none-eabi-addr2line` / `riscv32-unknown-elf-addr2line` / `addr2line` 实时翻译为函数名与源码行号。
- **私有解析器插件机制（安全隔离）**：自动加载 `~/.config/smon/parsers/*.py` 里的自定义回显解析器，公司/项目私有协议解析脚本留在本地目录即可，无需写进公共仓库；解析不匹配时自动 fail-closed 原样输出。
- **自定义命令别名**：可在 `~/.config/smon/config.json` 中把任意自定义软链接命令（如 `esp-log` / `esp-at`）绑定到指定项目配置。

## 快速安装

环境要求：Linux + Python 3.10+ + `pyserial >= 3.5`（脚本会自动检查并安装）。

```bash
git clone https://github.com/oceanghy/ocean-sport.git
cd ocean-sport

# 标准安装（复制代码到 ~/.local/lib/smon，安装命令到 ~/.local/bin）
./install.sh

# 或者开发模式安装（用软链接直接指向本仓库，拉取更新后立即生效）
./install.sh --dev
```

如果你习惯 `pip` 管理，也可以直接执行：

```bash
python3 -m pip install --user -e .
```

> 请确保 `~/.local/bin` 已加入你的 `PATH`（可在 `~/.bashrc` 或 `~/.zshrc` 中添加 `export PATH="$HOME/.local/bin:$PATH"`）。

## 快速上手

### 1. 查看接入的串口设备

```bash
sports                      # 列出所有串口、USB 芯片/序列号、占用情况与匹配的配置
sports --free /dev/ttyUSB0  # 烧录固件前一键释放 smon 占用的串口
sports --free               # 释放全部由 smon 占用的串口
```

### 2. 监听日志（`smon`）

```bash
smon                              # 按默认配置或当前目录 .smon.json 监听（自动去噪 + 自动重连）
smon err                          # 只看配置里 err 标签匹配的报错/告警行
smon -p esp32 -d /dev/ttyUSB0     # 指定配置名与串口
smon --delta                      # 每行显示距上一行的毫秒耗时差（+12ms）
smon --hex -b 115200              # 十六进制 + ASCII 抓包（适合看二进制协议）
smon --raw                        # 关闭去噪，查看全部原始输出
smon --elf build/firmware.elf     # 崩溃日志中的 0x... 地址实时翻译为函数和行号
smon -o /tmp/debug.log            # 额外保存原始日志到指定文件
```

### 3. 发送指令（`sctl`）

```bash
sctl list                         # 查看当前配置的所有快捷指令、组合体检与模块标签
sctl ping                         # 执行快捷指令
sctl AT+CSQ                       # 直接发送任意原始指令
sctl ping --raw                   # 跳过格式化解析，查看板子原始回显
sctl -i                           # 进入交互模式（支持上下键翻历史记录）
```

### 4. 为新项目一键生成配置

```bash
smon profiles                                         # 查看已有配置列表
smon init stm32 --baud 115200 --by-id CP210           # 生成全局配置 ~/.config/smon/profiles/stm32.json
smon init myboard --baud 115200 --local               # 在当前代码仓库生成 .smon.json（进目录自动生效）
```

更多配置样例可参考仓库内的 [profiles/examples/at-modem.json](profiles/examples/at-modem.json) 和 [profiles/examples/esp32.json](profiles/examples/esp32.json)。

## 进阶定制

### 1. 编写本地自定义解析器插件

如果你希望把某块板子的专有回显（比如内存、传感器、任务栈）翻译成清晰易读的中文报表，可以把解析脚本放到 `~/.config/smon/parsers/` 目录下（示例见 [examples/parsers/custom_kv_example.py](examples/parsers/custom_kv_example.py)）：

1. 在 `~/.config/smon/parsers/my_board.py` 中定义 `PARSERS = {"myboard.sensor": render_fn}`。
2. 在对应项目配置 JSON 的 `commands` 里加上 `"parser": "myboard.sensor"`。
3. 运行 `sctl sensor` 即可自动调用；如果板子输出格式变化导致 `render_fn` 返回 `False`，`sctl` 会自动安全回退为原始输出。

### 2. 配置专属快捷命令别名

在 `~/.config/smon/config.json` 中添加 `aliases` 并建立指向 `~/.local/bin/smon` 的软链接，即可拥有项目专属短命令：

```json
{
  "default_profile": "generic",
  "log_dir": "~/serial-logs",
  "aliases": {
    "esp-log": { "mode": "mon", "profile": "esp32" },
    "esp-at": { "mode": "ctl", "profile": "esp32" }
  }
}
```

```bash
ln -sf ~/.local/bin/smon ~/.local/bin/esp-log
ln -sf ~/.local/bin/smon ~/.local/bin/esp-at
```

## 运行单元测试

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT License
