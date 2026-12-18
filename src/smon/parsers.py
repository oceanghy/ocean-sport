"""
可扩展回显解析器注册表（内置通用解析器 + 自动加载 ~/.config/smon/parsers/*.py 插件）。
解析器约定签名：render(lines: list[str], use_color: bool) -> bool
返回 False 时框架自动 fail-closed 回退为原始行输出，绝不伪造字段。
"""

import importlib.util
import os
import re
import sys
from typing import Callable

C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_DIM = "\033[90m"
C_RED = "\033[91m"
C_YELLOW = "\033[93m"
C_CYAN = "\033[96m"
C_GREEN = "\033[92m"
C_MAGENTA = "\033[95m"

ParserFn = Callable[[list[str], bool], bool]


def fmt_bytes(b: int) -> str:
    if b >= 1024 * 1024:
        return f"{b / (1024 * 1024):.2f} MB"
    if b >= 1024:
        return f"{b / 1024:.1f} KB"
    return f"{b} B"


def fmt_bytes_detail(b: int) -> str:
    if b >= 1024 * 1024:
        return f"{b / (1024 * 1024):.2f} MB ({b:,} B)"
    if b >= 1024:
        return f"{b / 1024:.1f} KB ({b:,} B)"
    return f"{b} B"


def c_wrap(text: str, color: str, use_color: bool) -> str:
    return f"{color}{text}{C_RESET}" if use_color else text


def render_generic_kv(lines: list[str], use_color: bool) -> bool:
    """通用 key=value / +TAG:k1=v1,k2=v2 键值格式化解析器。"""
    items: list[tuple[str, str]] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("+") and ":" in s:
            s = s.split(":", 1)[1].strip()
        for part in re.split(r"[,;]\s*", s):
            if "=" in part:
                k, v = part.split("=", 1)
                k, v = k.strip(), v.strip()
                if k and re.match(r"^[A-Za-z0-9_.-]+$", k):
                    items.append((k, v))
    if not items:
        return False
    width = min(28, max(len(k) for k, _ in items) + 2)
    for k, v in items:
        print(f"  {c_wrap(k.ljust(width), C_CYAN, use_color)}: {v}")
    return True


BUILTIN_PARSERS: dict[str, ParserFn] = {
    "generic.kv": render_generic_kv,
}

PARSERS: dict[str, ParserFn] = dict(BUILTIN_PARSERS)
_LOADED_DIRS: set[str] = set()


def load_external_parsers(plugin_dirs: list[str] | None = None) -> dict[str, ParserFn]:
    """扫描插件目录中的 *.py，加载其中的 PARSERS 字典或 register_parsers(registry) 函数。"""
    dirs = plugin_dirs if plugin_dirs is not None else [os.path.expanduser("~/.config/smon/parsers")]
    for d in dirs:
        abs_d = os.path.abspath(os.path.expanduser(d))
        if abs_d in _LOADED_DIRS or not os.path.isdir(abs_d):
            continue
        _LOADED_DIRS.add(abs_d)
        for fn in sorted(os.listdir(abs_d)):
            if not fn.endswith(".py") or fn.startswith("_"):
                continue
            fpath = os.path.join(abs_d, fn)
            mod_name = f"smon_ext_parser_{os.path.splitext(fn)[0]}"
            try:
                spec = importlib.util.spec_from_file_location(mod_name, fpath)
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if hasattr(mod, "register_parsers") and callable(mod.register_parsers):
                    mod.register_parsers(PARSERS)
                if hasattr(mod, "PARSERS") and isinstance(mod.PARSERS, dict):
                    PARSERS.update(mod.PARSERS)
            except Exception as e:
                sys.stderr.write(f"[警告] 加载外部解析器插件失败 ({fpath}): {e}\n")
    return PARSERS


def get_parser(name: str | None) -> ParserFn | None:
    if not name:
        return None
    if name not in PARSERS:
        load_external_parsers()
    return PARSERS.get(name)
