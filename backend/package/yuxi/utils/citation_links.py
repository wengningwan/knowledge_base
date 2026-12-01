"""知识来源链接修复守卫。

模型偶尔会把工具结果中的相对 source_url 自行拼接出畸形绝对 URL
（如 ``https://=/knowledge-source?...`` 或 ``https:///knowledge-source?...``），
浏览器无法解析导致引用链接打不开。守卫在 assistant 正文落库前把这类
主机部分缺失或非法、但路径确为本站知识来源的链接规范化回相对路径；
合法主机（域名、localhost）不在此处理，由前端按 pathname 兜底拦截。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

# 只捕获 markdown 链接括号内的 http(s) 绝对 URL；本项目 source_url 为 urlencode
# 产物，不含括号与空白，嵌套括号的外部 wiki 风格链接不进入本守卫的职责范围。
_MARKDOWN_ABSOLUTE_LINK_URL = re.compile(r"\]\((https?://[^()\s]+)\)")

_KNOWLEDGE_SOURCE_PATH = "/knowledge-source"


def repair_knowledge_source_links(content: str) -> tuple[str, int]:
    """修复正文中畸形主机的知识来源链接，返回 (修复后文本, 修复数量)。

    判定为畸形的标准：URL 主机部分不含任何字母或数字（空串、"=" 等），
    且路径精确等于 /knowledge-source。任何合法主机与其它路径一律不改写。
    """
    if "](http" not in content:
        return content, 0

    replacements: list[tuple[int, int, str]] = []
    for match in _MARKDOWN_ABSOLUTE_LINK_URL.finditer(content):
        raw_url = match.group(1)
        parts = urlsplit(raw_url)
        if parts.path != _KNOWLEDGE_SOURCE_PATH:
            continue
        if any(char.isalnum() for char in parts.netloc):
            continue
        repaired = parts.path + (f"?{parts.query}" if parts.query else "")
        replacements.append((match.start(1), match.end(1), repaired))

    if not replacements:
        return content, 0

    output: list[str] = []
    cursor = 0
    for start, end, repaired in replacements:
        output.append(content[cursor:start])
        output.append(repaired)
        cursor = end
    output.append(content[cursor:])
    return "".join(output), len(replacements)
