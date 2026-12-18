"""
自定义解析器插件示例。

使用方法：
1. 把本文件复制到 ~/.config/smon/parsers/ 目录（任意 *.py 文件名，不能以下划线开头）
2. 在你的配置 JSON 里给某条指令写上 "parser": "example.sensor"
3. 运行 sctl <指令名> 时，smon 会自动加载并调用此函数把原始串口回显翻成清晰中文。
   如果返回 False，smon 会自动安全回退为原始回显，绝不乱编数据。
"""

import re
from smon.parsers import C_BOLD, C_CYAN, C_GREEN, C_RED, c_wrap


def render_sensor_status(lines: list[str], use_color: bool) -> bool:
    """示例：解析形如 '+SENSOR:temp=36.5,volt=12.4,ok=1' 的板子回显。"""
    for ln in lines:
        m = re.match(r"^\+SENSOR:(.*)$", ln.strip())
        if not m:
            continue
        kv = dict(item.split("=", 1) for item in m.group(1).split(",") if "=" in item)
        if not kv:
            continue
        temp = kv.get("temp", "?")
        volt = kv.get("volt", "?")
        ok = kv.get("ok", "0") == "1"
        print(c_wrap("  【传感器状态】", C_BOLD + C_CYAN, use_color))
        print(f"    温度 : {temp} °C")
        print(f"    电压 : {volt} V")
        print("    自检 : " + c_wrap("正常" if ok else "异常", C_GREEN if ok else C_RED, use_color))
        return True
    return False


PARSERS = {
    "example.sensor": render_sensor_status,
}
