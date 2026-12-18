"""
ocean-sport (smon / sctl / sports) 主引擎。

核心能力：
1. 多项目 JSON 配置（~/.config/smon/profiles/*.json + 项目内 .smon.json 覆盖 + smon init 生成）
2. 硬件序列号识别与绑定（/dev/serial/by-id）+ sports --free 礼貌释放串口
3. 断线自动重连（--reconnect，默认开启，板子重启/插拔 USB 自动无缝恢复）
4. 零冲突串口共享复用（Unix 域套接字 /tmp/smon-<dev>.sock，smon 与 sctl 可同时运行）
5. 十六进制抓包（--hex）、逐行时间差（--delta）、自动落盘存日志（~/serial-logs/）
6. 崩溃地址实时翻译（--elf，自动调用 llvm-addr2line / addr2line）
7. 可扩展插件解析器（自动加载 ~/.config/smon/parsers/*.py，fail-closed 回退原文）
8. 数据驱动命令别名（在 ~/.config/smon/config.json 的 aliases 中任意绑定快捷命令）
"""

import argparse
import datetime
import glob
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time

try:
    import readline  # noqa: F401
except Exception:
    pass

try:
    import serial
except ImportError:
    sys.stderr.write("缺少 pyserial 依赖，请先执行: python3 -m pip install --user pyserial\n")
    sys.exit(1)

from smon.parsers import (
    C_BOLD,
    C_CYAN,
    C_DIM,
    C_GREEN,
    C_MAGENTA,
    C_RED,
    C_RESET,
    C_YELLOW,
    c_wrap,
    get_parser,
)
from smon.symbols import Symbolizer

CONFIG_DIR = os.path.expanduser("~/.config/smon")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
PROFILES_DIR = os.path.join(CONFIG_DIR, "profiles")
DEFAULT_LOG_DIR = os.path.expanduser("~/serial-logs")
HISTORY_FILE = os.path.expanduser("~/.cache/smon_history")

NEWLINE_MAP = {
    "crlf": "\r\n",
    "lf": "\n",
    "cr": "\r",
}

DEFAULT_GENERIC_PROFILE = {
    "name": "generic",
    "description": "通用嵌入式串口配置（115200 8N1）",
    "baud": 115200,
    "newline": "\r\n",
    "auto_reconnect": True,
    "auto_log": False,
    "noise_patterns": [r"^\s*$"],
    "highlight_patterns": [],
    "tags": {
        "err": r"ERROR|ERR\b|FAIL|fail|PANIC|panic|HardFault|WARN|warn|timeout|assert",
    },
    "macros": {},
    "commands": {
        "ping": {"cmd": "AT", "desc": "基础串口连通探测", "wait": 0.8},
    },
}


# ---------------------------------------------------------------------------
# 配置与 Profile 加载
# ---------------------------------------------------------------------------


def load_global_config() -> dict:
    cfg = {
        "default_profile": "generic",
        "log_dir": DEFAULT_LOG_DIR,
        "aliases": {},
    }
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
        except Exception as e:
            sys.stderr.write(f"[警告] 读取全局配置失败 ({CONFIG_FILE}): {e}\n")
    cfg["log_dir"] = os.path.expanduser(cfg.get("log_dir") or DEFAULT_LOG_DIR)
    if not isinstance(cfg.get("aliases"), dict):
        cfg["aliases"] = {}
    return cfg


def find_local_profile_file() -> str | None:
    """从当前目录向上查找 .smon.json（到家目录或根目录为止）。"""
    cur = os.path.abspath(os.getcwd())
    home = os.path.abspath(os.path.expanduser("~"))
    while True:
        cand = os.path.join(cur, ".smon.json")
        if os.path.isfile(cand):
            return cand
        if cur == home or cur == os.path.dirname(cur):
            return None
        cur = os.path.dirname(cur)


def merge_profile(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if k in ("tags", "commands", "macros") and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged = dict(out[k])
            merged.update(v)
            out[k] = merged
        else:
            out[k] = v
    return out


def load_profile_by_name(name: str) -> dict | None:
    path = os.path.join(PROFILES_DIR, f"{name}.json")
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return None
    base = dict(DEFAULT_GENERIC_PROFILE)
    if data.get("extends"):
        parent = load_profile_by_name(data["extends"])
        if parent:
            base = parent
    merged = merge_profile(base, data)
    merged.setdefault("name", name)
    merged["_source"] = path
    return merged


def load_active_profile(cli_profile: str | None, forced_default: str | None = None) -> dict:
    cfg = load_global_config()

    # 1. 命令行显式 -p <profile>（也允许直接传 .json 路径）
    if cli_profile:
        if os.path.isfile(cli_profile):
            with open(cli_profile, "r", encoding="utf-8") as f:
                data = json.load(f)
            base = dict(DEFAULT_GENERIC_PROFILE)
            if data.get("extends"):
                parent = load_profile_by_name(data["extends"])
                if parent:
                    base = parent
            prof = merge_profile(base, data)
            prof["_source"] = os.path.abspath(cli_profile)
            return prof
        prof = load_profile_by_name(cli_profile)
        if prof is None:
            sys.stderr.write(
                f"找不到配置 '{cli_profile}'（请运行 smon profiles 查看可用配置，或用 smon init {cli_profile} 新建）\n"
            )
            sys.exit(2)
        return prof

    # 2. 别名绑定的默认配置（如 config.json 中配置的 aliases）
    if forced_default:
        prof = load_profile_by_name(forced_default)
        if prof is not None:
            return prof

    # 3. 项目根目录的 .smon.json
    local_file = find_local_profile_file()
    if local_file:
        try:
            with open(local_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            base = dict(DEFAULT_GENERIC_PROFILE)
            if data.get("extends"):
                parent = load_profile_by_name(data["extends"])
                if parent:
                    base = parent
            prof = merge_profile(base, data)
            prof.setdefault("name", os.path.basename(os.path.dirname(local_file)))
            prof["_source"] = local_file
            return prof
        except Exception as e:
            sys.stderr.write(f"[警告] 解析本地配置 {local_file} 失败，将回退全局默认: {e}\n")

    # 4. 全局配置中的 default_profile
    default_name = cfg.get("default_profile") or "generic"
    prof = load_profile_by_name(default_name)
    if prof is not None:
        return prof

    # 5. 内置 generic 兜底
    prof = dict(DEFAULT_GENERIC_PROFILE)
    prof["_source"] = "builtin"
    return prof


def list_all_profiles() -> list[dict]:
    items = []
    if os.path.isdir(PROFILES_DIR):
        for fn in sorted(os.listdir(PROFILES_DIR)):
            if not fn.endswith(".json"):
                continue
            name = fn[:-5]
            try:
                p = load_profile_by_name(name)
                if p:
                    items.append(p)
            except Exception:
                pass
    return items


# ---------------------------------------------------------------------------
# 硬件端口扫描、by-id 识别与占用检测
# ---------------------------------------------------------------------------


def scan_serial_by_id() -> dict[str, list[str]]:
    """返回 { '/dev/ttyUSB0': ['usb-FTDI_FT232R_USB_UART_XXXX-if00-port0'] }。"""
    mapping: dict[str, list[str]] = {}
    by_id_dir = "/dev/serial/by-id"
    if not os.path.isdir(by_id_dir):
        return mapping
    for name in sorted(os.listdir(by_id_dir)):
        full = os.path.join(by_id_dir, name)
        if os.path.islink(full):
            real = os.path.realpath(full)
            mapping.setdefault(real, []).append(name)
    return mapping


def humanize_by_id(by_id_names: list[str]) -> str:
    if not by_id_names:
        return "未提供 USB 硬件标识"
    s = by_id_names[0]
    if s.startswith("usb-"):
        s = s[4:]
    s = re.sub(r"-if\d+-port\d+$", "", s)
    s = re.sub(r"-if\d+$", "", s)
    return s.replace("_", " ")


def sock_path_for(dev: str) -> str:
    real = os.path.realpath(dev) if os.path.exists(dev) else dev
    base = os.path.basename(real)
    return f"/tmp/smon-{base}.sock"


def pid_path_for(dev: str) -> str:
    real = os.path.realpath(dev) if os.path.exists(dev) else dev
    base = os.path.basename(real)
    return f"/tmp/smon-{base}.pid"


def read_smon_pid_info(dev: str) -> dict | None:
    pfile = pid_path_for(dev)
    if not os.path.isfile(pfile):
        return None
    try:
        with open(pfile, "r", encoding="utf-8") as f:
            info = json.load(f)
        pid = int(info.get("pid", 0))
        if pid <= 0:
            return None
        cmdline_path = f"/proc/{pid}/cmdline"
        if not os.path.isfile(cmdline_path):
            return None
        with open(cmdline_path, "rb") as cf:
            cmd = cf.read().decode("utf-8", errors="ignore")
        cfg = load_global_config()
        mon_names = {"smon"} | {
            k for k, v in cfg.get("aliases", {}).items() if isinstance(v, dict) and v.get("mode") == "mon"
        }
        if "python" in cmd and any(n in cmd for n in mon_names):
            return info
        return None
    except Exception:
        return None


def get_port_holders(dev: str) -> list[tuple[int, str]]:
    """返回占用 dev 的 [(pid, comm), ...]。"""
    holders: list[tuple[int, str]] = []
    try:
        res = subprocess.run(
            ["fuser", dev],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
        pids = [int(tok) for tok in res.stdout.strip().split() if tok.isdigit()]
        for pid in pids:
            comm = "unknown"
            try:
                with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as f:
                    comm = f.read().strip()
            except Exception:
                pass
            holders.append((pid, comm))
    except Exception:
        pass
    return holders


def resolve_device(cli_dev: str | None, profile: dict) -> tuple[str, str]:
    """返回 (dev_path, reason_desc)。"""
    if cli_dev:
        real = os.path.realpath(cli_dev) if os.path.exists(cli_dev) else cli_dev
        return real, "命令行指定"

    by_id_map = scan_serial_by_id()
    prefers = profile.get("device_prefer_by_id") or []
    for kw in prefers:
        kw_low = kw.lower()
        for real_dev, names in sorted(by_id_map.items()):
            if any(kw_low in n.lower() for n in names):
                if os.path.exists(real_dev):
                    return real_dev, f"按硬件标识自动匹配 ({kw})"

    prof_dev = profile.get("device")
    if prof_dev and os.path.exists(prof_dev):
        return os.path.realpath(prof_dev), "配置文件默认端口"

    cands = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    if prof_dev:
        return prof_dev, "配置文件默认端口（当前未接入）"
    if cands:
        return cands[0], "自动探测首个可用串口"
    return "/dev/ttyUSB0", "默认兜底端口"


# ---------------------------------------------------------------------------
# 噪声过滤与着色
# ---------------------------------------------------------------------------


def compile_patterns(patterns: list[str]) -> list[re.Pattern]:
    out = []
    for p in patterns:
        try:
            out.append(re.compile(p))
        except re.error:
            pass
    return out


def is_noise_line(line: str, noise_res: list[re.Pattern]) -> bool:
    for r in noise_res:
        if r.search(line):
            return True
    return False


def colorize_log_line(line: str, use_color: bool, highlight_res: list[re.Pattern] | None = None) -> str:
    if not use_color:
        return line
    if re.search(r"ERROR|ERR\||FAIL|HardFault|exception|PANIC|panic|OOM|timeout", line, re.IGNORECASE):
        return f"{C_RED}{line}{C_RESET}"
    if re.search(r"WARN|retry|fallback|drop|slow", line, re.IGNORECASE):
        return f"{C_YELLOW}{line}{C_RESET}"
    if highlight_res:
        for r in highlight_res:
            if r.search(line):
                return f"{C_CYAN}{line}{C_RESET}"
    return line


def format_hex_lines(data: bytes, ts_prefix: str) -> list[str]:
    out = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        hex_part = " ".join(f"{b:02x}" for b in chunk)
        ascii_part = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        out.append(f"{ts_prefix}{off:04x}: {hex_part:<47}  |{ascii_part}|")
    return out


# ---------------------------------------------------------------------------
# 共享复用服务端（让 smon 监听时 sctl 零冲突发指令）
# ---------------------------------------------------------------------------


class SerialHub:
    def __init__(self, dev: str, baud: int, newline: str):
        self.dev = dev
        self.baud = baud
        self.newline = newline
        self.ser: serial.Serial | None = None
        self.ser_lock = threading.Lock()
        self.collector_lock = threading.Lock()
        self.collectors: list[list[str]] = []

    def set_serial(self, ser: serial.Serial | None):
        with self.ser_lock:
            self.ser = ser

    def on_line(self, line: str):
        with self.collector_lock:
            for buf in self.collectors:
                buf.append(line)

    def send_and_collect(self, cmd: str, wait_sec: float, newline: str | None = None) -> tuple[bool, list[str], str]:
        nl = newline if newline is not None else self.newline
        buf: list[str] = []
        with self.collector_lock:
            self.collectors.append(buf)
        try:
            with self.ser_lock:
                if self.ser is None or not self.ser.is_open:
                    return False, [], "串口当前正在等待重连，暂时无法发送指令"
                payload = (cmd + nl).encode("utf-8", errors="ignore")
                self.ser.write(payload)
                self.ser.flush()
            deadline = time.monotonic() + max(0.2, wait_sec)
            while time.monotonic() < deadline:
                time.sleep(0.05)
            with self.collector_lock:
                captured = list(buf)
            return True, captured, ""
        except Exception as e:
            return False, [], f"发送失败: {e}"
        finally:
            with self.collector_lock:
                if buf in self.collectors:
                    self.collectors.remove(buf)


def start_mux_server(hub: SerialHub, sock_path: str, stop_ev: threading.Event) -> socket.socket | None:
    try:
        if os.path.exists(sock_path):
            os.unlink(sock_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        os.chmod(sock_path, 0o600)
        srv.listen(8)
        srv.settimeout(0.5)
    except Exception as e:
        sys.stderr.write(f"[警告] 启动共享通道失败（不影响纯看日志）: {e}\n")
        return None

    def serve():
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=_handle_mux_client, args=(conn, hub), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return srv


def _handle_mux_client(conn: socket.socket, hub: SerialHub):
    try:
        conn.settimeout(3.0)
        chunks = []
        while True:
            b = conn.recv(4096)
            if not b:
                break
            chunks.append(b)
            if b"\n" in b:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return
        req = json.loads(raw)
        cmd = str(req.get("cmd", ""))
        wait_sec = float(req.get("wait", 1.2))
        nl = req.get("newline")
        ok, lines, err = hub.send_and_collect(cmd, wait_sec, newline=nl)
        resp = json.dumps({"ok": ok, "lines": lines, "error": err}, ensure_ascii=False) + "\n"
        conn.sendall(resp.encode("utf-8"))
    except Exception as e:
        try:
            err_resp = json.dumps({"ok": False, "lines": [], "error": str(e)}, ensure_ascii=False) + "\n"
            conn.sendall(err_resp.encode("utf-8"))
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def query_via_mux(dev: str, cmd: str, wait_sec: float, newline: str) -> tuple[bool, list[str], str] | None:
    """若 smon 正在监听此串口，走共享通道发送指令；未监听则返回 None。"""
    sp = sock_path_for(dev)
    if not os.path.exists(sp):
        return None
    cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        cli.settimeout(wait_sec + 4.0)
        cli.connect(sp)
        req = json.dumps({"cmd": cmd, "wait": wait_sec, "newline": newline}, ensure_ascii=False) + "\n"
        cli.sendall(req.encode("utf-8"))
        chunks = []
        while True:
            b = cli.recv(8192)
            if not b:
                break
            chunks.append(b)
        data = json.loads(b"".join(chunks).decode("utf-8", errors="replace").strip())
        return bool(data.get("ok")), list(data.get("lines", [])), str(data.get("error", ""))
    except Exception:
        return None
    finally:
        try:
            cli.close()
        except Exception:
            pass


def query_direct(dev: str, baud: int, cmd: str, wait_sec: float, newline: str) -> tuple[bool, list[str], str]:
    try:
        ser = serial.Serial(dev, baudrate=baud, timeout=0.1, write_timeout=1.5)
    except Exception as e:
        holders = get_port_holders(dev)
        hint = ""
        if holders:
            who = ", ".join(f"{c}(PID {p})" for p, c in holders)
            hint = f"\n  提示：当前串口正被 {who} 占用，可先运行 sports 查看或释放。"
        return False, [], f"无法打开串口 {dev} @ {baud}: {e}{hint}"

    try:
        ser.reset_input_buffer()
        ser.write((cmd + newline).encode("utf-8", errors="ignore"))
        ser.flush()
        lines: list[str] = []
        buf = bytearray()
        deadline = time.monotonic() + max(0.2, wait_sec)
        while time.monotonic() < deadline:
            data = ser.read(4096)
            if not data:
                continue
            buf.extend(data)
            while b"\n" in buf:
                raw_ln, _, rest = buf.partition(b"\n")
                buf = bytearray(rest)
                lines.append(raw_ln.decode("utf-8", errors="replace").rstrip("\r"))
        if buf:
            lines.append(buf.decode("utf-8", errors="replace").rstrip("\r"))
        return True, lines, ""
    except Exception as e:
        return False, [], f"串口读写异常: {e}"
    finally:
        try:
            ser.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 子命令 1：smon profiles / smon init
# ---------------------------------------------------------------------------


def cmd_profiles(use_color: bool):
    cfg = load_global_config()
    default_name = cfg.get("default_profile", "generic")
    local_file = find_local_profile_file()
    profs = list_all_profiles()

    print(c_wrap("可用串口配置文件（~/.config/smon/profiles/）:", C_BOLD + C_CYAN, use_color))
    if not profs:
        print("  （暂无配置文件，内置 generic 可用；可用 smon init <项目名> 新建）")
    for p in profs:
        name = p.get("name", "?")
        mark = c_wrap(" [默认]", C_GREEN, use_color) if name == default_name else ""
        baud = p.get("baud", 115200)
        desc = p.get("description", "")
        cmds_n = len(p.get("commands", {})) + len(p.get("macros", {}))
        tags_n = len(p.get("tags", {}))
        print(f"  - {c_wrap(name, C_BOLD, use_color)}{mark:<10} 波特率 {baud:<7} | 指令 {cmds_n:>2} 个 | 模块过滤 {tags_n} 个")
        if desc:
            print(c_wrap(f"      {desc}", C_DIM, use_color))
    if local_file:
        print(c_wrap(f"\n当前目录检测到项目本地配置（优先级高于全局默认）: {local_file}", C_YELLOW, use_color))
    print(c_wrap("\n新建任意项目配置示例: smon init stm32 --baud 115200  或  smon init myproj --local", C_DIM, use_color))


def cmd_init(argv: list[str], use_color: bool):
    ap = argparse.ArgumentParser(prog="smon init", description="为任意嵌入式项目快速生成串口配置文件")
    ap.add_argument("name", help="配置名称（如 stm32 / esp32 / linux-board / modem）")
    ap.add_argument("-b", "--baud", type=int, default=115200, help="波特率，默认 115200")
    ap.add_argument("-d", "--dev", default="", help="默认串口路径（可选，如 /dev/ttyUSB0）")
    ap.add_argument("--by-id", default="", help="按 USB 转串口芯片或序列号自动匹配关键字（如 CP210 / CH340 / FT232R）")
    ap.add_argument("--newline", choices=["crlf", "lf", "cr"], default="crlf", help="指令换行符，默认 crlf (\\r\\n)")
    ap.add_argument("--local", action="store_true", help="写入当前目录的 .smon.json（随项目自动生效）")
    ap.add_argument("--force", action="store_true", help="允许覆盖已存在的同名配置")
    args = ap.parse_args(argv)

    target = os.path.abspath(".smon.json") if args.local else os.path.join(PROFILES_DIR, f"{args.name}.json")
    if os.path.exists(target) and not args.force:
        sys.stderr.write(f"文件已存在: {target}（如需覆盖请加 --force）\n")
        sys.exit(2)

    os.makedirs(os.path.dirname(target), exist_ok=True)
    tpl = {
        "name": args.name,
        "description": f"{args.name} 项目串口配置（{args.baud} 波特率）",
        "baud": args.baud,
        "newline": NEWLINE_MAP[args.newline],
        "auto_reconnect": True,
        "auto_log": True,
        "noise_patterns": [r"^\s*$"],
        "highlight_patterns": [],
        "tags": {
            "err": r"ERROR|ERR\b|FAIL|fail|PANIC|panic|HardFault|WARN|warn|timeout|assert",
        },
        "macros": {},
        "commands": {
            "ping": {"cmd": "AT", "desc": "基础串口连通探测", "wait": 0.8},
        },
    }
    if args.dev:
        tpl["device"] = args.dev
    if args.by_id:
        tpl["device_prefer_by_id"] = [args.by_id]

    with open(target, "w", encoding="utf-8") as f:
        json.dump(tpl, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(c_wrap(f"已生成配置: {target}", C_GREEN + C_BOLD, use_color))
    if args.local:
        print("  在该项目目录下直接敲 smon 或 sctl 就会自动启用这份配置。")
    else:
        print(f"  使用方式: smon -p {args.name}  或  sctl -p {args.name} list")


# ---------------------------------------------------------------------------
# 子命令 2：sports
# ---------------------------------------------------------------------------


def cmd_ports(argv: list[str], use_color: bool):
    ap = argparse.ArgumentParser(prog="sports", description="查看本机串口设备、USB 硬件序列号与占用情况")
    ap.add_argument(
        "--free",
        nargs="?",
        const="all",
        metavar="DEV",
        help="礼貌释放我们自己的 smon 监听进程（可指定 /dev/ttyUSB0 或省略释放全部）",
    )
    args = ap.parse_args(argv)

    if args.free:
        _free_smon_ports(args.free, use_color)
        return

    devs = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    by_id_map = scan_serial_by_id()
    profs = list_all_profiles()

    if not devs:
        print(c_wrap("未检测到任何 USB 串口设备（/dev/ttyUSB* 或 /dev/ttyACM*）", C_YELLOW, use_color))
        return

    print(c_wrap("当前接入的串口设备：", C_BOLD + C_CYAN, use_color))
    for dev in devs:
        hw = humanize_by_id(by_id_map.get(dev, []))
        matched_profs = []
        for p in profs:
            prefers = p.get("device_prefer_by_id") or []
            names = by_id_map.get(dev, [])
            if any(kw.lower() in n.lower() for kw in prefers for n in names):
                matched_profs.append(p.get("name", "?"))
        prof_hint = c_wrap(f" [自动匹配配置: {', '.join(matched_profs)}]", C_CYAN, use_color) if matched_profs else ""

        smon_info = read_smon_pid_info(dev)
        holders = get_port_holders(dev)
        if smon_info:
            st = c_wrap(
                f"smon 共享监听中 (PID {smon_info['pid']}, 配置 {smon_info.get('profile', '?')}, {smon_info.get('baud', '?')} 波特率) — sctl 可直接并发使用",
                C_CYAN,
                use_color,
            )
        elif holders:
            who = ", ".join(f"{c}(PID {p})" for p, c in holders)
            st = c_wrap(f"被占用: {who}", C_YELLOW, use_color)
        else:
            st = c_wrap("空闲", C_GREEN, use_color)

        print(f"  {c_wrap(dev, C_BOLD, use_color):<16} {hw}{prof_hint}")
        print(f"    状态: {st}")


def _free_smon_ports(target: str, use_color: bool):
    pid_files = sorted(glob.glob("/tmp/smon-*.pid"))
    if target != "all":
        pid_files = [pid_path_for(target)]

    freed = 0
    for pf in pid_files:
        if not os.path.isfile(pf):
            continue
        try:
            with open(pf, "r", encoding="utf-8") as f:
                info = json.load(f)
            dev = info.get("dev", pf)
            pid = int(info.get("pid", 0))
            if not read_smon_pid_info(dev):
                os.unlink(pf)
                continue
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                if not os.path.exists(f"/proc/{pid}"):
                    break
                time.sleep(0.1)
            print(c_wrap(f"已释放 {dev}（结束 smon PID {pid}）", C_GREEN, use_color))
            freed += 1
        except Exception as e:
            sys.stderr.write(f"释放 {pf} 失败: {e}\n")

    if freed == 0:
        if target != "all":
            holders = get_port_holders(target)
            if holders:
                who = ", ".join(f"{c}(PID {p})" for p, c in holders)
                print(c_wrap(f"{target} 当前不是由 smon 占用（占用者: {who}），为防误伤不会强杀外部程序。", C_YELLOW, use_color))
            else:
                print(f"{target} 当前本身就是空闲的。")
        else:
            print("当前没有正在运行的 smon 监听进程。")


# ---------------------------------------------------------------------------
# 子命令 3：smon
# ---------------------------------------------------------------------------


def cmd_monitor(argv: list[str], forced_default: str | None, prog_name: str):
    if argv and argv[0] == "profiles":
        cmd_profiles(sys.stdout.isatty())
        return
    if argv and argv[0] == "init":
        cmd_init(argv[1:], sys.stdout.isatty())
        return

    ap = argparse.ArgumentParser(
        prog=prog_name,
        description="通用嵌入式串口日志监听工具（支持自动去噪、断线重连、十六进制、逐行耗时、崩溃地址翻译与并发共享通道）",
    )
    ap.add_argument("tag", nargs="?", default=None, help="按配置的模块过滤关键字（如 err / all）")
    ap.add_argument("-p", "--profile", default=None, help="指定项目配置名（如 generic）或 JSON 路径")
    ap.add_argument("-d", "--dev", default=None, help="指定串口路径（默认按配置自动匹配）")
    ap.add_argument("-b", "--baud", type=int, default=None, help="覆盖波特率")
    ap.add_argument("-g", "--grep", default=None, help="额外只看匹配此正则的行")
    ap.add_argument("-v", "--exclude", default=None, help="额外屏蔽匹配此正则的行")
    ap.add_argument("-o", "--out", default=None, help="把原始日志同步保存到指定文件")
    ap.add_argument("--no-auto-log", action="store_true", help="关闭配置里的自动存盘日志")
    ap.add_argument("--raw", action="store_true", help="关闭去噪，显示全部原始行")
    ap.add_argument("--hex", action="store_true", help="十六进制 + ASCII 抓包模式（适合看 MCU 二进制协议）")
    ap.add_argument("--delta", action="store_true", help="每行显示距离上一行的毫秒时间差（+12ms）")
    ap.add_argument("--elf", default=None, help="指定固件 .elf 文件路径，崩溃堆栈自动翻译成函数名和源码行号")
    ap.add_argument("--addr2line", default=None, help="指定 addr2line / llvm-addr2line 路径（可选）")
    ap.add_argument("--no-reconnect", action="store_true", help="关闭断线自动重连")
    ap.add_argument("--no-color", action="store_true", help="禁用终端彩色输出")
    args = ap.parse_args(argv)

    use_color = (not args.no_color) and sys.stdout.isatty()
    cfg = load_global_config()
    prof = load_active_profile(args.profile, forced_default=forced_default)

    baud = args.baud if args.baud is not None else int(prof.get("baud", 115200))
    newline = prof.get("newline", "\r\n")
    auto_reconnect = (not args.no_reconnect) and bool(prof.get("auto_reconnect", True))

    tags: dict[str, str] = prof.get("tags") or {}
    tag_re = None
    if args.tag and args.tag != "all":
        if args.tag not in tags:
            avail = ", ".join(sorted(tags.keys())) or "无"
            sys.stderr.write(f"配置 '{prof['name']}' 中没有模块标签 '{args.tag}'（可选: {avail}，或传 all 看全部）\n")
            sys.exit(2)
        tag_re = re.compile(tags[args.tag], re.IGNORECASE)

    grep_re = re.compile(args.grep, re.IGNORECASE) if args.grep else None
    excl_re = re.compile(args.exclude, re.IGNORECASE) if args.exclude else None
    noise_res = [] if args.raw else compile_patterns(prof.get("noise_patterns") or [])
    highlight_res = compile_patterns(prof.get("highlight_patterns") or [])

    elf_path = args.elf or prof.get("elf")
    symbolizer = Symbolizer(elf_path, args.addr2line, prefixes=prof.get("addr_prefixes"))

    dev, dev_reason = resolve_device(args.dev, prof)
    sock_path = sock_path_for(dev)
    pid_path = pid_path_for(dev)

    log_fp = None
    log_file_path = args.out
    if not log_file_path and (not args.no_auto_log) and prof.get("auto_log", False):
        os.makedirs(cfg["log_dir"], exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        log_file_path = os.path.join(cfg["log_dir"], f"{prof['name']}-{stamp}.log")
    if log_file_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_file_path)), exist_ok=True)
        log_fp = open(log_file_path, "a", encoding="utf-8", buffering=1)

    stop_ev = threading.Event()

    def _on_signal(_sig, _frame):
        stop_ev.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    hub = SerialHub(dev, baud, newline)
    srv = start_mux_server(hub, sock_path, stop_ev)

    try:
        with open(pid_path, "w", encoding="utf-8") as pf:
            json.dump({"pid": os.getpid(), "dev": dev, "profile": prof["name"], "baud": baud}, pf)
    except Exception:
        pass

    mode_desc = "十六进制抓包" if args.hex else ("原始全量" if args.raw else "自动去噪")
    if args.tag and args.tag != "all":
        mode_desc += f" + 仅看模块 [{args.tag}]"
    print(c_wrap(f"=== 串口监听已启动 [{prof['name']}] {dev} @ {baud} ({dev_reason}) ===", C_BOLD + C_CYAN, use_color))
    extras = [f"模式: {mode_desc}", f"断线重连: {'开' if auto_reconnect else '关'}"]
    if args.delta:
        extras.append("耗时差: 开")
    if symbolizer.enabled:
        extras.append(f"崩溃翻译: 开 ({os.path.basename(symbolizer.elf_path)})")
    elif args.elf:
        extras.append("崩溃翻译: 失败（请检查 --elf 路径或是否安装 addr2line）")
    if log_file_path:
        extras.append(f"落盘日志: {log_file_path}")
    print(c_wrap("  " + " | ".join(extras), C_DIM, use_color))
    print(c_wrap("  提示: 另开窗口可直接运行 sctl 发指令（零冲突共享通道），按 Ctrl+C 退出", C_DIM, use_color))

    last_line_ts: float | None = None
    waiting_msg_shown = False

    try:
        while not stop_ev.is_set():
            if not args.dev:
                dev_now, _ = resolve_device(None, prof)
                if os.path.exists(dev_now):
                    dev = dev_now

            try:
                ser = serial.Serial(dev, baudrate=baud, timeout=0.15, write_timeout=1.5)
            except Exception as e:
                if not auto_reconnect:
                    sys.stderr.write(f"无法打开串口 {dev}: {e}\n")
                    sys.exit(1)
                if not waiting_msg_shown:
                    holders = get_port_holders(dev) if os.path.exists(dev) else []
                    if holders:
                        who = ", ".join(f"{c}(PID {p})" for p, c in holders)
                        msg = f"[串口 {dev} 正被 {who} 占用，等待释放后自动接入...]"
                    else:
                        msg = f"[串口 {dev} 暂不可用，等待设备接入/板子重启...]"
                    print(c_wrap(msg, C_YELLOW, use_color), flush=True)
                    waiting_msg_shown = True
                stop_ev.wait(0.5)
                continue

            if waiting_msg_shown:
                print(c_wrap(f"[已自动重连 {dev} @ {baud}]", C_GREEN + C_BOLD, use_color), flush=True)
                waiting_msg_shown = False

            hub.set_serial(ser)
            buf = bytearray()
            try:
                while not stop_ev.is_set():
                    data = ser.read(4096)
                    if not data:
                        continue
                    now_dt = datetime.datetime.now()
                    now_mono = time.monotonic()

                    if args.hex:
                        ts = now_dt.strftime("%H:%M:%S.%f")[:-3]
                        prefix = f"[{ts}] "
                        for hl in format_hex_lines(data, prefix):
                            print(hl, flush=True)
                            if log_fp:
                                log_fp.write(hl + "\n")
                        buf.extend(data)
                        while b"\n" in buf:
                            raw_ln, _, rest = buf.partition(b"\n")
                            buf = bytearray(rest)
                            hub.on_line(raw_ln.decode("utf-8", errors="replace").rstrip("\r"))
                        continue

                    buf.extend(data)
                    while b"\n" in buf:
                        raw_ln, _, rest = buf.partition(b"\n")
                        buf = bytearray(rest)
                        line = raw_ln.decode("utf-8", errors="replace").rstrip("\r")
                        hub.on_line(line)

                        ts = now_dt.strftime("%H:%M:%S.%f")[:-3]
                        if log_fp:
                            log_fp.write(f"[{ts}] {line}\n")

                        if is_noise_line(line, noise_res):
                            continue
                        if tag_re and not tag_re.search(line):
                            continue
                        if grep_re and not grep_re.search(line):
                            continue
                        if excl_re and excl_re.search(line):
                            continue

                        delta_str = ""
                        if args.delta:
                            if last_line_ts is None:
                                delta_str = " +0ms"
                            else:
                                d_ms = int((now_mono - last_line_ts) * 1000)
                                delta_str = f" +{d_ms}ms" if d_ms < 10000 else f" +{d_ms/1000:.1f}s"
                            last_line_ts = now_mono

                        ts_part = c_wrap(f"[{ts}{delta_str}]", C_DIM, use_color)
                        print(f"{ts_part} {colorize_log_line(line, use_color, highlight_res)}", flush=True)

                        if symbolizer.enabled:
                            for note in symbolizer.annotate_line(line):
                                print(c_wrap(f"    {note}", C_MAGENTA, use_color), flush=True)
                                if log_fp:
                                    log_fp.write(f"    {note}\n")
            except (serial.SerialException, OSError):
                hub.set_serial(None)
                try:
                    ser.close()
                except Exception:
                    pass
                if not auto_reconnect:
                    print(c_wrap("\n[串口已断开，退出监听]", C_YELLOW, use_color))
                    break
                print(c_wrap("\n[检测到串口断开（可能是板子重启或拔插 USB），正在自动等待重连...]", C_YELLOW, use_color), flush=True)
                waiting_msg_shown = True
                stop_ev.wait(0.5)
    finally:
        hub.set_serial(None)
        if srv is not None:
            try:
                srv.close()
            except Exception:
                pass
        for p in (sock_path, pid_path):
            try:
                if os.path.exists(p):
                    os.unlink(p)
            except Exception:
                pass
        if log_fp:
            try:
                log_fp.close()
            except Exception:
                pass
        print(c_wrap("\n已停止串口监听并释放端口。", C_DIM, use_color))


# ---------------------------------------------------------------------------
# 子命令 4：sctl
# ---------------------------------------------------------------------------


def print_profile_commands(prof: dict, use_color: bool):
    print(c_wrap(f"当前配置 [{prof['name']}]（波特率 {prof.get('baud', 115200)}）", C_BOLD + C_CYAN, use_color))
    if prof.get("description"):
        print(c_wrap(f"  {prof['description']}", C_DIM, use_color))

    macros = prof.get("macros") or {}
    if macros:
        print(c_wrap("\n一键组合体检：", C_BOLD, use_color))
        for k, v in macros.items():
            print(f"  {c_wrap(k, C_GREEN, use_color):<12} {v.get('desc', '')}")

    cmds = prof.get("commands") or {}
    if cmds:
        print(c_wrap("\n快捷指令：", C_BOLD, use_color))
        for k, v in cmds.items():
            raw_c = v.get("cmd", "")
            desc = v.get("desc", "")
            print(f"  {c_wrap(k, C_CYAN, use_color):<12} {desc}  {c_wrap(f'({raw_c})', C_DIM, use_color)}")

    tags = prof.get("tags") or {}
    if tags:
        print(c_wrap("\nsmon 模块过滤标签：", C_BOLD, use_color))
        print("  " + "  ".join(c_wrap(t, C_YELLOW, use_color) for t in tags.keys()))

    print(c_wrap("\n提示: 任何未列出的原始指令也可以直接敲，例如 sctl AT；加 --raw 可看未翻译的原始回显；加 -i 进入交互模式。", C_DIM, use_color))


def exec_one_command(
    dev: str,
    baud: int,
    newline: str,
    cmd_str: str,
    wait_sec: float,
    parser_name: str | None,
    noise_res: list[re.Pattern],
    raw_mode: bool,
    use_color: bool,
    title: str | None = None,
) -> bool:
    via_mux = True
    res = query_via_mux(dev, cmd_str, wait_sec, newline)
    if res is None:
        via_mux = False
        res = query_direct(dev, baud, cmd_str, wait_sec, newline)

    ok, lines, err = res
    if not ok:
        sys.stderr.write(c_wrap(f"错误: {err}\n", C_RED, use_color))
        return False

    chan = "共享通道" if via_mux else "直连模式"
    header = title or f"执行 {cmd_str}"
    print(c_wrap(f"▶ {header}  ({dev} @ {baud} · {chan})", C_BOLD + C_CYAN, use_color))

    parser_fn = None if raw_mode else get_parser(parser_name)
    if parser_fn is not None:
        try:
            if parser_fn(lines, use_color):
                return True
            print(c_wrap("  [提示] 回显格式与预期不符，已自动回退原始输出：", C_YELLOW, use_color))
        except Exception as e:
            print(c_wrap(f"  [提示] 解析器异常 ({e})，已自动回退原始输出：", C_YELLOW, use_color))

    shown = 0
    for ln in lines:
        if not raw_mode and is_noise_line(ln, noise_res):
            continue
        if ln.strip() == cmd_str.strip():
            continue
        print(f"  {ln}")
        shown += 1
    if shown == 0:
        print(c_wrap("  （板子在等待窗口内未返回有效内容，可加 -w 3.0 延长等待或加 --raw 查看全部回显）", C_DIM, use_color))
    return True


def run_command_token(
    tokens: list[str],
    prof: dict,
    dev: str,
    baud: int,
    newline: str,
    override_wait: float | None,
    raw_mode: bool,
    use_color: bool,
):
    noise_res = compile_patterns(prof.get("noise_patterns") or [])
    macros = prof.get("macros") or {}
    cmds = prof.get("commands") or {}

    if len(tokens) == 1 and tokens[0] in macros:
        macro = macros[tokens[0]]
        print(c_wrap(f"=== {macro.get('desc', tokens[0])} ===", C_BOLD + C_GREEN, use_color))
        for step in macro.get("steps", []):
            w = override_wait if override_wait is not None else float(step.get("wait", 1.2))
            exec_one_command(
                dev, baud, newline, step["cmd"], w, step.get("parser"), noise_res, raw_mode, use_color
            )
            print()
        return

    if len(tokens) == 1 and tokens[0] in cmds:
        entry = cmds[tokens[0]]
        w = override_wait if override_wait is not None else float(entry.get("wait", 1.2))
        exec_one_command(
            dev,
            baud,
            newline,
            entry["cmd"],
            w,
            entry.get("parser"),
            noise_res,
            raw_mode,
            use_color,
            title=f"{tokens[0]} → {entry['cmd']}",
        )
        return

    raw_cmd = " ".join(tokens)
    w = override_wait if override_wait is not None else 1.2
    exec_one_command(dev, baud, newline, raw_cmd, w, None, noise_res, raw_mode, use_color)


def cmd_control(argv: list[str], forced_default: str | None, prog_name: str):
    ap = argparse.ArgumentParser(
        prog=prog_name,
        description="通用嵌入式串口指令控制工具（支持配置快捷指令、一键中文体检与共享通道并发发送）",
    )
    ap.add_argument("command", nargs="*", help="快捷指令名（如 ping / stat）或任意原始串口指令")
    ap.add_argument("-p", "--profile", default=None, help="指定项目配置名（如 generic）")
    ap.add_argument("-d", "--dev", default=None, help="指定串口路径")
    ap.add_argument("-b", "--baud", type=int, default=None, help="覆盖波特率")
    ap.add_argument("-w", "--wait", type=float, default=None, help="等待板子回显的秒数")
    ap.add_argument("--raw", action="store_true", help="原样输出未翻译的原始回显")
    ap.add_argument("--newline", choices=["crlf", "lf", "cr"], default=None, help="覆盖发送换行符")
    ap.add_argument("-i", "--interactive", action="store_true", help="进入交互式命令行（支持上下键历史记录）")
    ap.add_argument("--no-color", action="store_true", help="禁用终端彩色输出")
    args = ap.parse_args(argv)

    use_color = (not args.no_color) and sys.stdout.isatty()
    prof = load_active_profile(args.profile, forced_default=forced_default)
    baud = args.baud if args.baud is not None else int(prof.get("baud", 115200))
    newline = NEWLINE_MAP[args.newline] if args.newline else prof.get("newline", "\r\n")
    dev, _ = resolve_device(args.dev, prof)

    if args.interactive:
        _run_interactive(prof, dev, baud, newline, args.wait, args.raw, use_color)
        return

    if not args.command or (len(args.command) == 1 and args.command[0] in ("list", "help")):
        print_profile_commands(prof, use_color)
        return

    run_command_token(args.command, prof, dev, baud, newline, args.wait, args.raw, use_color)


def _run_interactive(
    prof: dict,
    dev: str,
    baud: int,
    newline: str,
    override_wait: float | None,
    raw_mode: bool,
    use_color: bool,
):
    try:
        os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
        if os.path.isfile(HISTORY_FILE):
            readline.read_history_file(HISTORY_FILE)
    except Exception:
        pass

    print(c_wrap(f"=== 进入交互模式 [{prof['name']}] {dev} @ {baud} ===", C_BOLD + C_CYAN, use_color))
    print(c_wrap("  输入快捷词或原始指令回车；输入 list 看菜单，raw 切换原文模式，quit 退出。", C_DIM, use_color))

    try:
        while True:
            try:
                line = input(c_wrap(f"{prof['name']}> ", C_GREEN, use_color)).strip()
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                continue
            if not line:
                continue
            if line in ("quit", "exit", "q"):
                break
            if line in ("list", "help", "?"):
                print_profile_commands(prof, use_color)
                continue
            if line == "raw":
                raw_mode = not raw_mode
                print(f"原始输出模式已切换为: {'开' if raw_mode else '关'}")
                continue
            run_command_token(line.split(), prof, dev, baud, newline, override_wait, raw_mode, use_color)
    finally:
        try:
            readline.write_history_file(HISTORY_FILE)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 统一入口分发（支持 config.json 中的自定义命令别名）
# ---------------------------------------------------------------------------


def resolve_invocation(prog: str, cfg: dict) -> tuple[str, str | None]:
    """返回 (mode: 'mon'|'ctl'|'ports', forced_profile_or_none)。"""
    aliases = cfg.get("aliases") or {}
    if prog in aliases and isinstance(aliases[prog], dict):
        spec = aliases[prog]
        mode = spec.get("mode", "mon")
        if mode in ("mon", "ctl", "ports"):
            return mode, spec.get("profile")

    if prog == "sports":
        return "ports", None
    if prog == "sctl":
        return "ctl", None
    return "mon", None


def main():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    prog = os.path.basename(sys.argv[0])
    argv = sys.argv[1:]
    cfg = load_global_config()
    mode, forced_profile = resolve_invocation(prog, cfg)

    if mode == "ports":
        cmd_ports(argv, sys.stdout.isatty())
    elif mode == "ctl":
        cmd_control(argv, forced_default=forced_profile, prog_name=prog)
    else:
        cmd_monitor(argv, forced_default=forced_profile, prog_name=prog)


def main_mon():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    cmd_monitor(sys.argv[1:], forced_default=None, prog_name="smon")


def main_ctl():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    cmd_control(sys.argv[1:], forced_default=None, prog_name="sctl")


def main_ports():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    cmd_ports(sys.argv[1:], sys.stdout.isatty())
