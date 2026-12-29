"""冻结 Markdown 的原文范围和可确认的同次解析位置。"""

from __future__ import annotations

import math
import re
import unicodedata
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable
from html import unescape

from yuxi.knowledge.chunking.paper import PANEL_LABEL
from yuxi.knowledge.chunking.source import SourceDocument

_HEADING = re.compile(r"^(#{1,6})[^\S\r\n]+([^\n\r]+)")
_BIBLIOGRAPHY_HEADINGS = {"references", "bibliography", "literature cited", "参考文献", "引用文献"}
_EXCLUDED_SECTIONS = {
    *_BIBLIOGRAPHY_HEADINGS,
    "acknowledgments", "acknowledgements", "author contributions", "致谢",
}
_CAPTION = re.compile(
    r"^(?:\*\*|__)?(?P<kind>table|fig(?:ure)?\.?|图|表)\s*"
    r"(?P<number>(?:[a-z]?\d+(?:[.-]\d+)*[a-z]?|[ivxlcdm]+)(?:\s*\([a-z]\))?)"
    r"(?=[\s.(：:、。*_\u4e00-\u9fff-]|$)", re.I,
)
_CAPTION_PROSE = re.compile(
    r"^(?:shows?|provides?|lists?|compares?|presents?|indicates?|illustrates?|depicts?|"
    r"reveals?|displays?|demonstrates?|summari[sz]es|delineates?|is|was|and|or)\b|"
    r"^(?:所示|可见|可以看出|显示|表明|给出|中|为|是|示出|展示了)", re.I,
)
_FIGURE_REFERENCE = re.compile(
    r"(?:图|\bfig(?:ure)?s?\.?)\s*((?:[a-z]?\d+(?:[.-]\d+)*[a-z]?|[ivxlcdm]+)(?:\s*\([a-z]\))?)"
    r"(?![a-z0-9]|[.-]\d|\s*\([a-z]\))", re.I | re.ASCII,
)
_FIGURE_LIST = re.compile(
    r"\s*(?:[,、，;/&]|与|和|至|[-~～–—]|and\b|or\b|to\b)\s*(?:(?:图|fig(?:ure)?s?\.?)\s*)?"
    r"(?:[a-z]?\d|[ivxlcdm]+(?![a-z]))", re.I,
)
_IMAGE = re.compile(r"^(?:!\[|<img\b)", re.I)
PDF_FIGURE_PLACEHOLDER = re.compile(r"【插图见原 PDF 第 ([1-9]\d*) 页】")
_INLINE_IMAGE = re.compile(
    r"`[^`\n]*`|(?<!\\)(?:!\[[^\]\n]*+\]\([^()\n]*+(?:\([^()\n]*+\)[^()\n]*+)*+\)|<img\b[^>\n]*+>)", re.I,
)
_PIPE_DIVIDER = re.compile(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*")
_DISPLAY_ENV = re.compile(r"\\begin\{((?:equation|align|gather|displaymath)\*?)\}")


def read_markdown_paper_sources(
    markdown: str, parse_assets: dict | None, chunks: list[dict],
) -> tuple[dict[str, dict], list[str], dict[str, int], bool, int]:
    """覆盖 Markdown 内容并仅在确认时附加物理页，跳过明确排除的章节。"""
    assets = parse_assets or {}
    blocks, figures = assets.get("blocks", []), assets.get("figures", [])
    if any(not isinstance(items, list) or not all(isinstance(item, dict) for item in items)
           for items in (blocks, figures)) or any(not isinstance(block.get("type"), str) for block in blocks):
        raise ValueError("冻结正文的解析块或图表附属数据格式无效")
    spans, excluded = _source_sections(markdown)
    parsed = _align_split_captions(markdown, spans, _parsed_spans(markdown, blocks, figures))
    starts = [left for left, _, _ in parsed]
    document = SourceDocument(markdown)
    chunk_ranges = _chunk_ranges(chunks, len(markdown))
    chunk_bounds = sorted({bound for start, end, _, _ in chunk_ranges for bound in (start, end)})
    entries = []
    for start, end, section in spans:
        anchored = [span for span in parsed[bisect_left(starts, start):bisect_left(starts, end)] if span[1] <= end]
        whole = next((block for left, right, block in anchored if (left, right) == (start, end)), None)
        entry = _source_entry(document, start, end, section, whole)
        if whole or entry["origin"] != "text" or entry["quote"].startswith(("#", "```", "~~~")):
            entries.append(entry)
            continue
        cursor = start
        for left, right, block in anchored:
            if left < cursor:
                continue
            _append_markdown_spans(entries, document, cursor, left, section, chunk_bounds)
            entries.append(_source_entry(document, left, right, section, block))
            cursor = right
        _append_markdown_spans(entries, document, cursor, end, section, chunk_bounds)

    _link_visual_sources(markdown, entries, figures)
    by_page = defaultdict(list)
    sources = {}
    for entry in entries:
        containing = [
            (index, page) for left, right, index, page in chunk_ranges
            if left <= entry["start_char"] and entry["end_char"] <= right
        ]
        owners = {index for index, _ in containing}
        if len(owners) == 1:
            entry["chunk_index"] = owners.pop()
        if entry["page"] is None:
            mapped = {page for _, page in containing if page is not None}
            if len(mapped) == 1:
                entry["page"] = mapped.pop()
        if entry["origin"] == "figure" and (placeholder := PDF_FIGURE_PLACEHOLDER.fullmatch(entry["quote"])):
            if entry["page"] is None and len(placeholder[1]) <= 9:
                entry["page"] = int(placeholder[1])
            if str(entry["page"]) != placeholder[1]:
                entry["page_conflict"] = True
        if entry["page"] is not None:
            by_page[entry["page"]].append(entry["quote"])
        parent, *fragments = _attribution_fragments(document, entry)
        parent_ref = f"ev:source-{len(sources) + 1}"
        sources[parent_ref] = parent
        if fragments:
            parent["attribution_refs"] = []
            for fragment in fragments:
                ref = f"ev:source-{len(sources) + 1}"
                sources[ref] = fragment
                parent["attribution_refs"].append(ref)
    if not sources:
        raise ValueError("冻结 Markdown 没有可引用的正文")
    page_numbers = sorted(by_page)
    pages = (
        ["\n\n".join(by_page[page]) for page in page_numbers]
        if page_numbers == list(range(1, len(by_page) + 1)) else []
    )
    return sources, pages, {}, False, excluded


def compact_source(text: str) -> str:
    """折叠题录核对所需的排版空白与连字符。"""
    folded = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2212]", "-", text)
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", folded).replace("\u00ad", "")).casefold()


def reported_figure_ids(text: str) -> set[str]:
    """读取原文明确写出的图号及子图编号，列举多图时不指派唯一图号。"""
    text = unicodedata.normalize("NFKC", text)
    matches = list(_FIGURE_REFERENCE.finditer(text))
    if any(_FIGURE_LIST.match(text, match.end()) for match in matches):
        return set()
    return {compact_source(match[1]) for match in matches}


def normalize_figure_label(label: str) -> str:
    """将曲线来源中的裸图号转为与正文图号相同的写法。"""
    label = unicodedata.normalize("NFKC", label)
    if re.match(r"^\s*(?:[a-z]?\d|[ivxlcdm]+\b)", label, re.I):
        return "Figure " + label
    return label


def figure_label_matches(label: str | None, location: str) -> bool:
    """核对曲线声明的单一图号，允许总图下的分图，拒绝多号及分图互换。"""
    if not label:
        return True
    label = normalize_figure_label(label)
    if not _FIGURE_REFERENCE.search(label):
        return True
    numbers = reported_figure_ids(label)
    if len(numbers) != 1:
        return False
    expected = reported_figure_ids(location)
    if not expected:
        return True
    number = numbers.pop().replace("(", "").replace(")", "")
    parent = re.sub(r"(?<=\d)[a-z]$", "", number)
    return any(item.replace("(", "").replace(")", "") in {number, parent} for item in expected)


def is_visual_caption(source: dict) -> bool:
    """判断已定位的图表证据是题注还是本体。"""
    if source.get("is_caption"):
        return True
    location = _caption_location(source["quote"], explicit=True)
    return location == (source["origin"], source["location"])


def figure_image_source(quote: str) -> str | None:
    """从单个 HTML 或 Markdown 图片标记中读取唯一地址，交由读取方校验。"""
    quote = quote.strip()
    if quote[:4].lower() == "<img":
        from yuxi.knowledge.parser.pdf_structure import HtmlImageSources

        parser = HtmlImageSources()
        parser.feed(quote)
        return parser.sources[0] if len(parser.sources) == 1 else None
    match = re.fullmatch(
        r"""!\[[^\]]*]\(\s*(?:<([^<>]+)>|([^\s()]+))(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)""", quote,
    )
    return (match[1] or match[2]) if match else None


def same_visual_column(body: list[float] | None, caption: list[float] | None) -> bool:
    """对有版面坐标的相邻块核对栏位和垂直距离。"""
    if not body or not caption:
        return True
    overlap = min(body[2], caption[2]) - max(body[0], caption[0])
    distance = max(body[1] - caption[3], caption[1] - body[3], 0)
    return overlap > 0 and distance <= 0.12


def reported_sample_names(state: dict) -> set[str]:
    """取登记名称和可在正文中独立识别样品的名称括注。"""
    reported = unicodedata.normalize("NFKC", state["reported_name"])
    names = {label for label in (state["reported_name"], state.get("state"), *state.get("source_aliases", ())) if label}
    base = re.sub(r"\([^()]+\)", "", reported).strip()
    if base != reported and base:
        names.add(base)
    for match in re.finditer(r"\(([^()]+)\)", reported):
        alias = match[1].strip()
        if re.fullmatch(r"[A-Z][A-Z0-9_-]+", alias) or (
            re.fullmatch(r"[\u3400-\u9fff]{3,}", alias) and alias[-2:] in base
        ):
            names.add(alias)
    return names


def printed_page_map(document: dict, pages: list[str], parse_assets: dict | None) -> dict[str, int]:
    """从首页字面页范围与同次解析页序恢复可核对的印刷页码。"""
    page_range = re.fullmatch(r"\s*(\d+)\s*[-–—−]\s*(\d+)\s*", document.get("pages") or "")
    if not pages or not page_range:
        return {}
    first, last = map(int, page_range.groups())
    physical_pages = {
        block["page"] for block in (parse_assets or {}).get("blocks", [])
        if type(block.get("page")) is int and block["page"] >= 1
    }
    if first < 1 or not physical_pages or last - first + 1 != len(physical_pages):
        return {}
    if max(physical_pages) != len(physical_pages):
        return {}
    initial = compact_source(pages[0])
    title = compact_source(document["title"])
    if not title or title not in initial or not re.search(rf"(?<!\d){first}-{last}(?!\d)", initial):
        return {}
    return {str(page): first + page - 1 for page in sorted(physical_pages)}


def link_bibliography_evidence(document: dict, hints: list[dict], sources: dict) -> tuple[dict, dict, set[str]]:
    """从与题录值吻合的字面原文生成字段引用和摘录，题名可跨紧邻正文条目拼接定位。"""
    links, excerpts, identities = {}, {}, {}
    confirmed = defaultdict(set)
    for field in ("title", "doi"):
        if document.get(field):
            fallback = _bibliography_fallback(field, document[field], sources)
            if fallback and not any(
                hint["field"] == field and hint["quote"].strip() in sources[hint["evidence_ids"][0]]["quote"]
                and _bibliography_contains(field, hint["quote"], document[field]) for hint in hints
            ):
                refs, quote = fallback
                hints.append({"field": field, "evidence_ids": refs, "quote": quote})
    for hint in hints:
        field, quote = hint["field"], hint["quote"].strip()
        hint_refs = hint["evidence_ids"]
        value = document.get(field)
        source = sources[hint_refs[0]]
        if len(hint_refs) > 1:
            last = sources[hint_refs[-1]]
            source = {**source, "quote": quote, "end_char": last["end_char"], "line_end": last["line_end"],
                      "location": f"Markdown lines {source['line_start']}-{last['line_end']}"}
        offset = source["quote"].find(quote)
        if field == "year" and quote and offset >= 0 and not _bibliography_contains(field, quote, value):
            quote = next((
                line.strip() for line in source["quote"].splitlines()
                if quote in line and _bibliography_contains(field, line, value)
            ), quote)
            offset = source["quote"].find(quote)
        values = value if isinstance(value, list) else [value]
        matched = {item for item in values if _bibliography_contains(field, quote, item)}
        if not quote or offset < 0 or not matched:
            continue
        confirmed[field].update(matched)
        key = (tuple(hint_refs), quote)
        if key not in identities:
            identity = f"ev:bibliography-{len(identities) + 1}"
            identities[key] = identity
            first_line = source["quote"].count("\n", 0, offset) + source["line_start"]
            last_line = first_line + quote.count("\n")
            start = source["start_char"] + offset
            excerpts[identity] = {
                **source, "quote": quote, "location": f"Markdown lines {first_line}-{last_line}",
                "start_char": start, "end_char": start + len(quote), "line_start": first_line, "line_end": last_line,
            }
        refs = links.setdefault(field, {"evidence_ids": []})["evidence_ids"]
        if identities[key] not in refs:
            refs.append(identities[key])
    unlinked = set()
    for field, value in list(document.items()):
        if field in {"document_id", "pdf_page_to_printed_page"}:
            continue
        if isinstance(value, list):
            remaining = [item for item in value if item in confirmed[field]]
            if len(remaining) != len(value):
                unlinked.add(field)
            if remaining:
                document[field] = remaining
            else:
                document.pop(field)
        elif field not in links:
            if field == "title":
                raise ValueError("论文题名缺少可定位的 Markdown 原文")
            unlinked.add(field)
            document.pop(field)
    return links, excerpts, unlinked


def _bibliography_fallback(field: str, value: str, sources: dict) -> tuple[list[str], str] | None:
    """单条原文优先定位题录值，其次拼接紧邻正文条目，供题名跨块场景兜底。"""
    for ref, source in sources.items():
        if _bibliography_contains(field, source["quote"], value):
            return [ref], source["quote"]
    for refs in _contiguous_text_runs(sources):
        joined = "\n".join(sources[ref]["quote"] for ref in refs)
        if _bibliography_contains(field, joined, value):
            return refs, joined
    return None


def _contiguous_text_runs(sources: dict, limit: int = 3) -> Iterable[list[str]]:
    """按原文位置产出紧邻正文条目的拼接窗口，中间隔其他段落或图表即断开。"""
    ordered = sorted(
        (item for item in sources.items() if item[1].get("origin") == "text"),
        key=lambda item: (item[1]["start_char"], item[1]["end_char"]),
    )
    run: list[str] = []
    end = None
    for ref, source in ordered:
        if end is not None and source["start_char"] - end > 2:
            run = []
        run.append(ref)
        end = source["end_char"]
        for size in range(2, min(len(run), limit) + 1):
            yield run[-size:]


def _bibliography_contains(field: str, quote: str, value: str | int | None) -> bool:
    """允许题录排版差异，数量型字段仍按完整数字核对。"""
    if value is None or not (text := compact_source(str(value))):
        return False
    excerpt = _comparison_key(quote)
    if field == "year" and re.fullmatch(r"\d{4}", text):
        year = re.escape(text)
        original = unicodedata.normalize("NFKC", quote)
        return bool(re.search(
            rf"(?<![\d./-]){year}(?!\d)(?:\s*[,，]\s*\d+\s*(?:\(\s*\d+\s*\))?\s*:\s*\d"
            rf"|\s*[,，]?\s*(?:Vol\b|第\s*\d+\s*卷))"
            rf"|^\s*{year}\s*年\s*\d{{1,2}}\s*月\s*$"
            rf"|^\s*(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?"
            rf"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+{year}\s*$"
            rf"|(?:出版(?:年(?:份|度)?|时间)|发表(?:年(?:份|度)?|时间)|publication year|published)\s*[:：]?\s*{year}(?!\d)",
            original, re.I,
        ))
    if field in {"year", "volume", "pages"} and text.isdecimal():
        match = rf"(?<!\d)(?<!\d[.,]){re.escape(text)}(?!\d|[.,]\d)"
        return excerpt != text and re.search(match, unicodedata.normalize("NFKC", quote)) is not None
    if field.endswith("_date") and (date := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)):
        year, month, day = map(int, date.groups())
        date_pattern = rf"(?<!\d){year}(?:年0?{month}月0?{day}日|[-/.]0?{month}[-/.]0?{day}(?!\d))"
        return re.search(date_pattern, excerpt) is not None
    return text in excerpt


def _parsed_spans(markdown: str, blocks: list[dict], figures: list[dict]) -> list[tuple[int, int, dict]]:
    """用解析渲染器对齐版面块，重文仅在完整重现正文时按块顺序配对。"""
    from yuxi.knowledge.parser.pdf_structure import render_document

    urls = {
        figure["asset_id"]: figure["image_url"] for figure in figures
        if figure.get("asset_id") and figure.get("image_url")
    }
    by_rendered_text = defaultdict(list)
    for block in blocks:
        page = block.get("page")
        if type(page) is not int or page < 1:
            continue
        if block.get("type") in {"page_header", "page_footer"}:
            continue
        rendered = render_document([block], urls)
        if rendered:
            by_rendered_text[rendered].append(block)

    exact_order = bool(blocks) and render_document(blocks, urls) == markdown
    positions = []
    for rendered, matches in by_rendered_text.items():
        literal = re.escape(rendered)
        boundary = rf"(?<!\S)({literal})(?!\S)" if exact_order else rf"(?m)^[ \t]*({literal})[ \t\r]*$"
        locations = list(re.finditer(boundary, markdown))
        if len(locations) != len(matches):
            continue
        if len(matches) > 1 and (not exact_order or any(block.get("recognition_join") for block in matches)):
            continue
        positions.extend(
            (located.start(1), located.end(1), block) for located, block in zip(locations, matches, strict=True)
        )
    return sorted(positions, key=lambda item: (item[0], -item[1]))


def _align_split_captions(
    markdown: str, spans: list[tuple[int, int, str]], parsed: list[tuple[int, int, dict]],
) -> list[tuple[int, int, dict]]:
    """仅让完整覆盖同一解析图注的同节片段共享块信息。"""
    starts = [left for left, _, _ in spans]
    aligned = []
    previous_end = 0
    for index, (start, end, block) in enumerate(parsed):
        # 解析范围按起点排序，嵌套或部分重叠时不能把子段交给任一外层块。
        overlap = start < previous_end or (index + 1 < len(parsed) and parsed[index + 1][0] < end)
        previous_end = max(previous_end, end)
        if block["type"] != "caption" or overlap:
            aligned.append((start, end, block))
            continue

        parts = spans[bisect_left(starts, start):bisect_left(starts, end)]
        cursor = start
        for left, right, section in parts:
            label = _caption_location(markdown[left:right])
            if section != parts[0][2] or markdown[cursor:left].strip() or not label or label[0] != "figure":
                break
            cursor = right
        if len(parts) > 1 and cursor == end:
            aligned.extend((left, right, block) for left, right, _ in parts)
        else:
            aligned.append((start, end, block))
    return aligned


def _chunk_ranges(chunks: list[dict], length: int) -> list[tuple[int, int, int, int | None]]:
    """读取当前 Paper 分块中合法的 Markdown 范围。"""
    ranges = []
    for chunk in chunks:
        if not isinstance(spans := chunk["source_spans"], list):
            continue
        for span in spans:
            if not isinstance(span, dict):
                continue
            start, end = span.get("start_char"), span.get("end_char")
            if type(start) is int and type(end) is int and 0 <= start < end <= length:
                page = span.get("page")
                ranges.append((start, end, chunk["chunk_index"], page if type(page) is int and page > 0 else None))
    return ranges


def _append_markdown_spans(
    entries: list[dict], document: SourceDocument, start: int, end: int, section: str, chunk_bounds: list[int],
) -> None:
    """按已有分块边界读取正文，包括未被分块覆盖的文字。"""
    inner = chunk_bounds[bisect_left(chunk_bounds, start):bisect_left(chunk_bounds, end)]
    boundaries = [start, *inner, end]
    for left, right in zip(boundaries, boundaries[1:]):
        original = document.text[left:right]
        if original.strip():
            entries.append(_source_entry(
                document, left + len(original) - len(original.lstrip()), left + len(original.rstrip()), section,
            ))


def _source_entry(
    document: SourceDocument, start: int, end: int, section: str, block: dict | None = None,
) -> dict:
    """创建字面原文、偏移量和可用的原件位置。"""
    quote = document.text[start:end]
    span = document.span(start, end)
    kind = (block or {}).get("type", "")
    caption = _caption_location(quote, explicit=kind == "caption") if kind in {"caption", ""} else None
    if kind == "text" and (label := _caption_location(quote)) and label[0] == "figure":
        caption = label
    if kind == "table" or re.match(r"<table\b", quote, re.I) or any(
        _PIPE_DIVIDER.fullmatch(line) for line in quote.splitlines()[1:2]
    ):
        origin = "table"
    elif kind in {"formula", "chemical_equation"} or quote.startswith(("$$", r"\[")) or _DISPLAY_ENV.match(quote):
        origin = "formula"
    elif kind in {"picture", "chemical_structure"} or _IMAGE.match(quote) or PDF_FIGURE_PLACEHOLDER.fullmatch(quote):
        origin = "figure"
    else:
        origin = caption[0] if caption else "text"
    entry = {
        **span, "page": block["page"] if block else None, "quote": quote, "section": section or "article",
        "origin": origin,
        "location": caption[1] if caption else f"Markdown lines {span['line_start']}-{span['line_end']}",
    }
    if block:
        if kind == "caption":
            entry["is_caption"] = True
        if block_id := block.get("id") or block.get("block_id"):
            entry["block_id"] = block_id
        if bbox := _normalized_bbox(block.get("bbox")):
            entry["bbox"] = bbox
        if figure_text := _image_ocr(block):
            entry["figure_text"] = figure_text
    return entry


def _link_visual_sources(markdown: str, entries: list[dict], figures: list[dict]) -> None:
    """用同次解析的唯一图表补充图号、图中文字和已完成解释。"""
    counts = Counter(figure.get("id") for figure in figures)
    blocks = Counter(entry.get("block_id") for entry in entries)
    markers = {
        entry["block_id"] for entry in entries
        if entry.get("block_id") and entry["origin"] == "text" and PANEL_LABEL.fullmatch(entry["quote"])
    }
    figures_by_id = {
        figure["id"]: figure for figure in figures
        if (key := figure.get("id")) and counts[key] == blocks[key] == 1
    }
    figures_by_caption = defaultdict(list)
    figures_by_caption_id = defaultdict(list)
    for figure in figures_by_id.values():
        if figure.get("type") == "table" and (caption := figure.get("caption")):
            figures_by_caption[(figure.get("page"), _comparison_key(caption))].append(figure)
        if caption_block_id := figure.get("caption_block_id"):
            figures_by_caption_id[caption_block_id].append(figure)

    for entry in entries:
        if entry.get("block_id") in markers:
            continue
        if entry.get("is_caption") and entry["origin"] == "text" and any(
            item.get("page") == entry["page"] and item.get("type") in {"picture", "chemical_structure"}
            for item in figures_by_caption_id.get(entry.get("block_id"), ())
        ):
            entry["origin"] = "figure"
        if entry["origin"] not in {"table", "figure"}:
            continue
        figure = None if is_visual_caption(entry) else figures_by_id.get(entry.get("block_id"))
        if figure and figure.get("page") == entry["page"]:
            caption = _caption_location(figure.get("caption") or "", explicit=True)
            caption_id = figure.get("caption_block_id")
            if entry["origin"] == "figure" and caption_id and caption_id not in markers:
                entry["caption_block_id"] = caption_id
            elif caption and caption[0] == entry["origin"] == "table":
                entry["location"] = caption[1]
            if not entry.get("bbox") and (bbox := _normalized_bbox(figure.get("bbox"))):
                entry["bbox"] = bbox
        elif entry["origin"] == "table" and is_visual_caption(entry):
            matching = figures_by_caption_id.get(entry.get("block_id")) or figures_by_caption.get(
                (entry["page"], _comparison_key(entry["quote"])), [],
            )
            figure = matching[0] if len(matching) == 1 else None
        if not figure or entry["page"] is None or figure.get("page") != entry["page"]:
            continue
        if figure_text := _image_ocr(figure):
            entry["figure_text"] = figure_text
        if (
            entry["origin"] == "figure" and figure.get("analysis_status") == "completed"
            and isinstance(analysis := figure.get("analysis"), str) and analysis.strip()
        ):
            entry["figure_analysis"] = analysis.strip()

    nearby_bodies = defaultdict(list)
    for index, entry in enumerate(entries):
        if entry["origin"] != "table" or not entry["location"].startswith("Markdown lines "):
            continue
        nearby = entries[max(index - 1, 0):index] + entries[index + 1:index + 2]
        captions = []
        for item in nearby:
            left = min(entry["end_char"], item["end_char"])
            right = max(entry["start_char"], item["start_char"])
            pages = {item["page"], entry["page"]} - {None}
            caption = (item["origin"], item["location"]) if is_visual_caption(item) else None
            if caption is None and item["origin"] == "text" and _HEADING.match(item["quote"]):
                caption = _caption_location(item["quote"])
            if (
                len(pages) <= 1 and caption and caption[0] == entry["origin"] and not markdown[left:right].strip()
                and same_visual_column(entry.get("bbox"), item.get("bbox"))
            ):
                captions.append((item["start_char"], caption[1]))
        if len(captions) == 1:
            start, location = captions[0]
            nearby_bodies[start].append((entry, location))
    for candidates in nearby_bodies.values():
        if len(candidates) == 1:
            entry, location = candidates[0]
            entry["location"] = location


def _source_sections(markdown: str) -> tuple[list[tuple[int, int, str]], int]:
    """跟踪正文标题与不可拆分的表格、公式和围栏，剔除参考文献等栏目。"""
    blocks = []
    offset = start = 0
    fence = ""
    closing = ""
    pipe_table = False
    closed_block = False
    lines = markdown.splitlines(keepends=True)
    for index, line in enumerate(lines):
        value = line.strip()
        end = offset + len(line)
        caption = _caption_location(value)
        if pipe_table and ("|" not in value or caption or _section_heading(line)):
            blocks.append((start, offset))
            start = offset
            pipe_table = False
        if not (fence or closing or pipe_table):
            if not caption and _section_heading(line):
                blocks.extend(((start, offset), (offset, end)))
                start = end
                offset = end
                continue
            if marker := re.match(r"^(`{3,}|~{3,})", value):
                fence = marker[0]
            elif re.match(r"<table\b", value, re.I):
                closing = "</table>"
            elif value.startswith(("$$", r"\[")):
                closing = "$$" if value.startswith("$$") else r"\]"
            elif environment := _DISPLAY_ENV.match(value):
                closing = rf"\end{{{environment[1]}}}"
            elif "|" in value and index + 1 < len(lines) and _PIPE_DIVIDER.fullmatch(lines[index + 1].strip()):
                pipe_table = True
            placeholder = PDF_FIGURE_PLACEHOLDER.fullmatch(value)
            if fence or closing or pipe_table or placeholder or caption or _CAPTION.match(value):
                blocks.append((start, offset))
                start = offset
                closed_block = bool(placeholder)
            if not (fence or closing or pipe_table):
                for image in _INLINE_IMAGE.finditer(line):
                    if image[0].startswith("`"):
                        continue
                    left, right = offset + image.start(), offset + image.end()
                    blocks.extend(((start, left), (left, right)))
                    start = right
        elif fence and value.startswith(fence) and not value.strip(fence[0]):
            fence, closed_block = "", True
        if closing == "$$" and (offset > start and "$$" in value or "$$" in value[2:]):
            closing, closed_block = "", True
        elif closing and closing != "$$" and closing in value.casefold():
            closed_block = True
            closing = ""
        if closed_block or (not value and not fence and not closing):
            blocks.append((start, end))
            start = end
            closed_block = False
        offset = end
    blocks.append((start, len(markdown)))

    spans = []
    section = ""
    excluded_level = None
    excluded = 0
    for start, end in blocks:
        block = markdown[start:end]
        heading = _section_heading(block) if not _caption_location(block.strip()) else None
        if heading:
            level, section = heading
            if excluded_level is None or level <= excluded_level:
                excluded_level = level if section.casefold() in _EXCLUDED_SECTIONS else None
        if excluded_level is not None:
            excluded += end - start
        elif block.strip():
            spans.append((start + len(block) - len(block.lstrip()), start + len(block.rstrip()), section))
    return spans, excluded


def _section_heading(line: str) -> tuple[int, str] | None:
    """同时识别 Markdown 标题和没有标题标记的参考文献栏目。"""
    marked = _HEADING.match(line)
    title = re.sub(r"^\d+(?:\.\d+)*[.)、]?\s+", "", marked[2] if marked else line.strip()).strip(" #.：:")
    normalized = unicodedata.normalize("NFKC", title).casefold()
    if bilingual := re.fullmatch(r"(.+?)\s*\(\s*(.+?)\s*\)", normalized):
        if all(label in _BIBLIOGRAPHY_HEADINGS for label in bilingual.groups()):
            title = bilingual[1]
    if marked:
        return len(marked[1]), title
    if title.casefold() in _BIBLIOGRAPHY_HEADINGS:
        return 2, title
    return None


def _comparison_key(text: str) -> str:
    """移除题录与图注文字比对时不需要的 Markdown 标记。"""
    text = _HEADING.sub(r"\2", text)
    if _IMAGE.match(text):
        return ""
    if text.startswith("$$") and text.endswith("$$"):
        text = text[2:-2]
    elif text.startswith(r"\[") and text.endswith(r"\]"):
        text = text[2:-2]
    elif environment := _DISPLAY_ENV.match(text):
        closing = rf"\end{{{environment[1]}}}"
        if text.endswith(closing):
            text = text[environment.end():-len(closing)]
    if re.match(r"<table\b", text, re.I):
        text = re.sub(r"</?[a-z][^>]*>", " ", text, flags=re.I)
    elif any(_PIPE_DIVIDER.fullmatch(line) for line in text.splitlines()[1:2]):
        text = "\n".join(line.replace("|", " ") for line in text.splitlines() if not _PIPE_DIVIDER.fullmatch(line))
    text = re.sub(r"</?(?:sup|sub)\b[^>]*>|\*\*|__", "", text, flags=re.I)
    return compact_source(unescape(text))


def _caption_location(text: str, *, explicit: bool = False) -> tuple[str, str] | None:
    """保留题注编号，跳过以编号起句的常见正文表达。"""
    text = _HEADING.sub(r"\2", text)
    match = _CAPTION.match(text)
    if not match:
        return None
    kind = "table" if match["kind"].casefold() in {"table", "表"} else "figure"
    if not explicit:
        tail = text[match.end():].lstrip(" *_(:：")
        if _CAPTION_PROSE.match(tail) or (kind == "figure" and _FIGURE_LIST.match(tail)):
            return None
    number = re.sub(r"\s+", "", match["number"])
    return kind, f"{'Table' if kind == 'table' else 'Figure'} {number}"


def _normalized_bbox(value: object) -> list[float] | None:
    """只传递解析侧车中有正面积的归一页面区域。"""
    if not isinstance(value, (list, tuple)) or len(value) != 4 or not all(
        type(item) in {int, float} and math.isfinite(item) and 0 <= item <= 1 for item in value
    ):
        return None
    x0, y0, x1, y1 = value
    return list(value) if x0 < x1 and y0 < y1 else None


def _image_ocr(block: dict) -> str:
    """只收录图中实际识别的文字。"""
    text = block.get("image_ocr")
    if not isinstance(text, list):
        return ""
    return "\n".join(item for item in text if isinstance(item, str) and item.strip())


def _attribution_fragments(document: SourceDocument, entry: dict) -> list[dict]:
    """在带引文的段落另外给出句级出处，保留完整段落作上下文。"""
    quote = entry["quote"]
    if entry["origin"] != "text" or quote.startswith(("|", "<", "#")) or not re.search(
        r"\[\s*\d+(?:[\d, −–-]*\d)?\s*\]|\bet al\.", unicodedata.normalize("NFKC", quote),
    ):
        return [entry]
    offset = entry["start_char"]
    fragments = [entry]
    for start, end in _sentence_ranges(quote):
        if start or end < len(quote):
            span = document.span(offset + start, offset + end)
            fragments.append({
                **entry, **span, "quote": quote[start:end],
                "location": f"Markdown lines {span['line_start']}-{span['line_end']}",
            })
    return fragments


def _sentence_ranges(quote: str) -> Iterable[tuple[int, int]]:
    """按句末标点切分，保留 Markdown 句子的原文偏移。"""
    edges = [0, *(match.end() for match in re.finditer(r"[。！？]|[.!?](?=\s+[A-Z])", quote)), len(quote)]
    for left, right in zip(edges, edges[1:]):
        fragment = quote[left:right]
        start = left + len(fragment) - len(fragment.lstrip())
        end = left + len(fragment.rstrip())
        if start < end:
            yield start, end
