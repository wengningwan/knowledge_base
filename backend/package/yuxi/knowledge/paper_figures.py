"""按冻结原文位置组织论文插图与图注，使用规范证据编号。"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict

from yuxi.knowledge.chunking.paper import PANEL_LABEL, Evidence, bind_captions, prepare_visual_units
from yuxi.knowledge.paper_grounding import reported_subject_pattern
from yuxi.knowledge.paper_sources import compact_source, is_visual_caption, reported_figure_ids, same_visual_column

PANEL_MARKER = re.compile(r"\((?:[a-z]|\d{1,2})\)")


def build_figure_groups(markdown: str, sources: dict[str, dict]) -> list[dict]:
    """先采用同页解析关系，再用 Paper 的整条相邻链确定唯一图注。"""
    fragments = {ref for source in sources.values() for ref in source.get("attribution_refs", [])}
    ordered = sorted((ref for ref in sources if ref not in fragments), key=lambda ref: sources[ref]["start_char"])
    refs = {}
    units = []
    for ref in ordered:
        source = sources[ref]
        if source["origin"] == "figure":
            kind = "figure_caption" if is_visual_caption(source) else "figure"
        elif source["origin"] == "text" and PANEL_LABEL.fullmatch(source["quote"]):
            kind = "text"
        else:
            continue
        span = source["start_char"], source["end_char"]
        refs[span] = ref
        units.append(Evidence(kind, [span], ()))

    units = prepare_visual_units(markdown, units)
    units, required = _parsed_groups(markdown, units, refs, sources)
    blocked = {span for index in _ambiguous_neighbors(markdown, units) for span in units[index].ranges}
    resolved = []
    for unit in bind_captions(markdown, units):
        if unit.kind == "text":
            continue
        members = [refs[span] for span in unit.ranges]
        # 解析索引只约束归属，不能跳过正文、竞争图注或相邻图片。
        spans = set(unit.ranges)
        complete = all(required[span] <= spans for span in spans)
        if not complete or blocked.intersection(spans) or not _compatible([sources[ref] for ref in members]):
            resolved.extend([ref] for ref in members if sources[ref]["origin"] == "figure")
        else:
            resolved.append(members)
    resolved.sort(key=lambda members: sources[members[0]]["start_char"])
    groups = [_figure_group(members, sources) for members in resolved]
    _link_body_references(groups, ordered, sources)
    return groups


def figure_group_refs(group: dict) -> list[str]:
    """收集图组及其原文成员需要保留的证据。"""
    return list(dict.fromkeys([
        group["anchor"], *group["image_ids"], *group["caption_ids"], *group["marker_ids"], *group["text_ids"],
    ]))


def verified_panels(group, assignment, inputs):
    """逐格核对同图出处和实验，保留模型给出的名称、位置及顺序。"""
    panels = assignment.get("panels", ())
    locators = defaultdict(set)
    for item in panels:
        locators[item["evidence_id"]].add(_panel_text(item["locator"]))
    accepted = []
    counts = defaultdict(int)
    for item in panels:
        ref = item["evidence_id"]
        if ref not in group["evidence_ids"] or set(item["run_ids"]) - set(assignment["run_ids"]):
            continue
        source = inputs[ref]
        texts = [source.get("figure_analysis", ""), source.get("figure_text", "")]
        if ref in group["caption_ids"] or ref in group["marker_ids"] or ref in group["text_ids"]:
            texts.append(source.get("text", ""))
        quote, locator = _panel_text(item["quote"]), _panel_text(item["locator"])
        if not quote or not locator:
            continue
        for text in map(_panel_text, texts):
            if quote not in text:
                continue
            marker = PANEL_MARKER.match(locator)
            if marker:
                span = _marked_span(text, marker[0], quote)
                if not span:
                    continue
                start, end = span
            else:
                start = text.index(quote)
                end = start + len(quote)

            # 方位可综合同图多处说明。只有可核实的条件才能用来排除其他格。
            if "condition" in item and not _panel_condition(
                text, start, end, locator, locators[ref], item["condition"]
            ):
                item = {k: v for k, v in item.items() if k != "condition"}
            key = compact_source(locator)
            counts[key] += 1
            accepted.append((key, item))
            break
    unique = [item for key, item in accepted if counts[key] == 1]
    if len(unique) < 2:
        return []
    return [{**item, "panel_id": f"panel:{index}"} for index, item in enumerate(unique, 1)]


def _marked_span(text, marker, quote):
    """在所引原文中核对标记和摘录，允许摘录位于对应分图标题下。"""
    marks, headings = [], []
    for match in re.finditer(r"(?<![a-z0-9_])\(([a-z]|\d{1,2})(?:\s*[-–—]\s*([a-z]))?\)", text):
        prefix = text[:match.start()]
        explicit = re.search(r"(?:子图|分图|面板|\b(?:subfigure|panel))\s*$", prefix)
        heading = re.search(r"(?:^|\n)[ #>*-]*(?:子图|分图|图|面板|subfigure|panel)?\s*$", prefix)
        if not explicit and (match[1].isdigit() or re.search(
            r"(?:图例|横轴|纵轴|\blegend\b|\baxis\b)[^。.\n]*$", prefix
        )):
            continue
        if heading:
            headings.append(match)
        if explicit or heading or match[2] or "(a)" in text:
            marks.append(match)
    # 按标题分段的读图说明中，段内的单位和对其他格的引用不划分段落。
    if len(headings) >= 2:
        marks = headings
    for index, match in enumerate(marks):
        if not match[1] <= marker[1:-1] <= (match[2] or match[1]):
            continue
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        # 共用图注可以覆盖多个编号，条件只取本格内的原文。
        offset = text.find(quote, max(0, match.end() - len(quote)))
        if offset < 0 or offset >= end or (offset > match.start() and match not in headings):
            continue
        return max(match.end(), offset), min(end, offset + len(quote))


def _panel_condition(text, start, end, locator, locators, condition):
    """按原文边界核对条件，避免借用相邻格或截短样品编号。"""
    if not compact_source(condition):
        return False
    pattern = reported_subject_pattern(condition)
    match = pattern.search(text, start)
    position = text.find(locator, start, end)
    if position >= 0:
        for other in locators - {locator}:
            after = text.find(other, position + len(locator), end)
            if after >= 0:
                end = after
            before = text.find(other, start, position)
            if match and 0 <= before < match.end() and match.start() < position:
                match = pattern.search(text, position)
    if not match or match.end() > end:
        return False
    prefix = text[:match.start()]
    if match[0][0].isdigit() and re.search(r"\d\.$", prefix):
        return False
    return not re.search(r"(?:图例|\blegend\b)[^。\n;；]*$", prefix)


def _panel_text(value: str) -> str:
    """规范排版字符，保留对象间的空白边界及读图字段的行界。"""
    text = unicodedata.normalize("NFKC", value).casefold().replace("−", "-")
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)
    return re.sub(r"[^\S\n]+", " ", text).strip()


def _parsed_groups(
    markdown: str, units: list[Evidence], refs: dict, sources: dict,
) -> tuple[list[Evidence], dict]:
    """只预合并连续且共用明确图注的图片，保留图与注双向的必需成员。"""
    captions = defaultdict(list)
    for unit in units:
        if unit.kind == "figure_caption":
            # 同一双语单元可能来自一个或两个解析块，每个块只计一次。
            blocks = {sources[refs[span]].get("block_id") for span in unit.ranges}
            for block in blocks - {None}:
                captions[block].append(unit)
    for matches in captions.values():
        if len(matches) > 1:
            for match in matches:
                match.warnings.append("ambiguous_caption")

    required = defaultdict(set)
    combined = []
    previous_target = None
    for unit in units:
        target = None
        if unit.kind == "figure":
            for span in unit.ranges:
                if not (block := sources[refs[span]].get("caption_block_id")):
                    continue
                matches = captions[block]
                if len(matches) != 1:
                    unit.warnings.append("ambiguous_caption")
                    continue
                caption = matches[0].ranges
                required[span].update(caption)
                for part in caption:
                    required[part].add(span)
                if len(unit.ranges) == 1:
                    target = caption
        if target and target == previous_target and not markdown[combined[-1].ranges[-1][1]:unit.ranges[0][0]].strip():
            combined[-1].ranges.extend(unit.ranges)
        else:
            combined.append(unit)
        previous_target = target
    return combined, required


def _ambiguous_neighbors(markdown: str, units: list[Evidence]) -> set[int]:
    """拒绝子图跳号后的单图回退，以及只有一侧有图的连续竞争图注。"""
    adjacent = {
        i for i, (left, right) in enumerate(zip(units, units[1:]))
        if not markdown[left.ranges[-1][1]:right.ranges[0][0]].strip()
    }
    blocked = {index for index, unit in enumerate(units) if "ambiguous_caption" in unit.warnings}
    for i in adjacent:
        left, right = units[i:i + 2]
        if left.kind == "figure" and right.kind == "text" and i + 1 in adjacent and units[i + 2].kind == "figure":
            blocked.update({i, i + 2})
        if left.kind == right.kind and left.kind in {"figure", "figure_caption"}:
            opposite = "figure" if left.kind == "figure_caption" else "figure_caption"
            before = i - 1 in adjacent and units[i - 1].kind == opposite
            after = i + 1 in adjacent and units[i + 2].kind == opposite
            if not (before and after):
                blocked.update({i, i + 1})
    return blocked


def _compatible(members: list[dict]) -> bool:
    """逐张核对图片与总图注的共同栏位，纵向距离按整幅图计算。"""
    if len({item["section"] for item in members}) > 1 or len({item["page"] for item in members} - {None}) > 1:
        return False
    captions = [item for item in members if item["origin"] == "figure" and is_visual_caption(item)]
    if not captions:
        return len(members) == 1
    if len({compact_source(item["location"]) for item in captions}) > 1:
        return False
    labels = [item["bbox"] for item in captions if item.get("bbox")]
    if len(labels) == 2 and not same_visual_column(*labels):
        return False
    boxes = [item["bbox"] for item in members if item not in captions and item.get("bbox")]
    if not boxes or not labels:
        return True
    top, bottom = min(box[1] for box in boxes), max(box[3] for box in boxes)
    left, right = max(box[0] for box in labels), min(box[2] for box in labels)
    label = [left, min(box[1] for box in labels), right, max(box[3] for box in labels)]
    return all(same_visual_column([box[0], top, box[2], bottom], label) for box in boxes)


def _figure_group(members: list[str], sources: dict) -> dict:
    """以首张原图或独立图注为锚点，保留每个成员的出处和顺序。"""
    markers = [ref for ref in members if sources[ref]["origin"] == "text"]
    captions = [ref for ref in members if ref not in markers and is_visual_caption(sources[ref])]
    images = [ref for ref in members if ref not in captions and ref not in markers]
    anchor = (images or captions)[0]
    location = sources[(captions or images)[0]]["location"]
    if location.startswith("Figure "):
        for ref in images:
            sources[ref]["location"] = location
    group = {
        "anchor": anchor, "image_ids": images, "caption_ids": captions, "marker_ids": markers, "text_ids": [],
        "location": location, "page": next((sources[key]["page"] for key in members if sources[key]["page"]), None),
    }
    if any(sources[ref].get("page_conflict") for ref in images):
        group["warning"] = "插图占位页码与解析页位不一致或无效，请核对原文。"
    elif not images or not captions:
        group["warning"] = "未能确认图片与图注的对应关系，请核对原文。"
    return group


def _link_body_references(groups: list[dict], ordered: list[str], sources: dict) -> None:
    """图号只用于核对正文引用，重号或列举多个图号时不推断出处。"""
    by_number = defaultdict(list)
    for group in groups:
        if group["caption_ids"] and group["location"].startswith("Figure "):
            by_number[compact_source(group["location"].removeprefix("Figure "))].append(group)
    for matches in by_number.values():
        if len(matches) > 1:
            for group in matches:
                group["warning"] = "原文存在同号图注，无法唯一确认正文引用，请核对原文。"
    markers = {ref for group in groups for ref in group["marker_ids"]}
    for ref in ordered:
        source = sources[ref]
        if ref in markers or source["origin"] != "text" or source["quote"].startswith(("#", "```", "~~~")):
            continue
        numbers = reported_figure_ids(source["quote"])
        if len(numbers) == 1 and len(matches := by_number.get(numbers.pop(), [])) == 1:
            matches[0]["text_ids"].append(ref)
