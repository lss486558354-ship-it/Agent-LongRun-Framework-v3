"""危险操作识别：flash 模式不放行，必须 /yes 显式授权。

只做**保守的字符串特征匹配**，不解析 shell。宁可多拦（要求 /yes），
不可漏放 —— 漏放的代价是不可逆的系统修改。

匹配不到不等于安全；这里只负责给 flash 模式设一道最低门槛。
"""

from __future__ import annotations

import re

# (正则, 说明)
DANGEROUS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # 递归/强制删除
    (re.compile(r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+", re.I), "rm -r/-f 递归或强制删除"),
    (re.compile(r"\brmdir\s+/s\b", re.I), "rmdir /s 递归删除目录"),
    (re.compile(r"\bRemove-Item\b[^\n|]*-Recurse", re.I), "Remove-Item -Recurse"),
    (re.compile(r"\bdel\s+/[sf]\b", re.I), "del /s 或 /f"),
    (re.compile(r"\bformat\s+[a-z]:", re.I), "格式化磁盘"),
    # Git 破坏性操作
    (re.compile(r"\bgit\s+push\b", re.I), "git push（影响远端）"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.I), "git reset --hard"),
    (re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*[fdx]", re.I), "git clean -f/-d/-x"),
    (re.compile(r"\bgit\s+branch\s+-D\b", re.I), "git branch -D"),
    (re.compile(r"\bgit\s+checkout\s+--\s+\.", re.I), "git checkout -- . 丢弃改动"),
    # 权限与所有权
    (re.compile(r"\bchmod\s+(-R\s+)?777\b", re.I), "chmod 777"),
    (re.compile(r"\bchown\s+-R\b", re.I), "chown -R"),
    (re.compile(r"\bicacls\b[^\n|]*/(grant|deny|reset)", re.I), "icacls 改权限"),
    # 注册表 / 系统
    (re.compile(r"\breg\s+(add|delete)\b", re.I), "注册表修改"),
    (re.compile(r"\bshutdown\b|\bRestart-Computer\b", re.I), "关机/重启"),
    (re.compile(r"\bStop-Process\b[^\n|]*-Force", re.I), "强制结束进程"),
    (re.compile(r"\btaskkill\b[^\n|]*/F", re.I), "taskkill /F"),
    # 磁盘 / 分区
    (re.compile(r"\bdiskpart\b|\bFormat-Volume\b|\bClear-Disk\b", re.I), "磁盘操作"),
    # 覆盖块设备
    (re.compile(r">\s*/dev/(sd|nvme|hd)", re.I), "覆盖块设备"),
    # 包管理器全局卸载
    (re.compile(r"\bpip\s+uninstall\b[^\n|]*-y", re.I), "pip uninstall -y"),
    (re.compile(r"\bnpm\s+uninstall\b[^\n|]*-g", re.I), "npm 全局卸载"),
    # 远程执行
    (re.compile(r"\b(curl|wget|irm|iwr)\b[^\n|]*\|\s*(ba)?sh\b", re.I), "下载并直接执行脚本"),
    (re.compile(r"\bInvoke-Expression\b|\biex\b", re.I), "Invoke-Expression 动态执行"),
]


def detect(command: str) -> str | None:
    """返回匹配到的危险操作说明；None 表示未命中。"""
    if not command:
        return None
    for pattern, label in DANGEROUS_PATTERNS:
        if pattern.search(command):
            return label
    return None