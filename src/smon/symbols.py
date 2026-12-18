"""
通用串口崩溃地址实时翻译器（借鉴 esp-idf-monitor）
支持 llvm-addr2line / riscv / arm-none-eabi-addr2line / addr2line，带缓存零卡顿。
"""

import os
import re
import shutil
import subprocess
from functools import lru_cache

HEX_ADDR_RE = re.compile(r"\b0x([0-9a-fA-F]{6,8})\b")
CRASH_HINT_RE = re.compile(
    r"HardFault|exception|panic|backtrace|call\s*trace|callerRA|TaskEntryAddr|\b(pc|ra|lr|epc|mepc|mtval)\s*[:=]",
    re.IGNORECASE,
)


def find_addr2line(configured: str | None = None) -> str | None:
    if configured and os.path.isfile(configured) and os.access(configured, os.X_OK):
        return configured
    for cand in ("llvm-addr2line", "riscv32-unknown-elf-addr2line", "arm-none-eabi-addr2line", "addr2line"):
        found = shutil.which(cand)
        if found:
            return found
    return None


class Symbolizer:
    def __init__(self, elf_path: str | None, addr2line_bin: str | None = None, prefixes: list[str] | None = None):
        self.elf_path = elf_path if (elf_path and os.path.isfile(elf_path)) else None
        self.tool = find_addr2line(addr2line_bin) if self.elf_path else None
        # 允许限定需要解析的代码段地址前缀（例如 0x08 / 0x40），避免误把普通数据数当代码地址
        self.prefixes = tuple(p.lower().removeprefix("0x") for p in (prefixes or []))

    @property
    def enabled(self) -> bool:
        return bool(self.elf_path and self.tool)

    @lru_cache(maxsize=512)
    def resolve(self, hex_addr: str) -> str | None:
        if not self.enabled:
            return None
        try:
            res = subprocess.run(
                [self.tool, "-e", self.elf_path, "-f", "-C", "-p", f"0x{hex_addr}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
            )
            out = res.stdout.strip()
            if not out or ("??" in out and ":?" in out):
                return None
            parts = out.split(" at ")
            if len(parts) == 2:
                func, loc = parts[0].strip(), parts[1].strip()
                loc_parts = loc.split("/")
                if len(loc_parts) > 3:
                    loc = "/".join(loc_parts[-3:])
                return f"{func} @ {loc}"
            return out
        except Exception:
            return None

    def annotate_line(self, line: str) -> list[str]:
        if not self.enabled or not CRASH_HINT_RE.search(line):
            return []
        notes: list[str] = []
        seen: set[str] = set()
        for m in HEX_ADDR_RE.finditer(line):
            raw = m.group(1).lower()
            if raw in seen:
                continue
            if self.prefixes and not raw.startswith(self.prefixes):
                continue
            seen.add(raw)
            resolved = self.resolve(raw)
            if resolved:
                notes.append(f"↳ 0x{raw} => {resolved}")
        return notes
