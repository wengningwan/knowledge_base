"""原生字符位置提取与有界原文件区域渲染。"""

from __future__ import annotations

import asyncio
import ctypes
import io
import math
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median


def count_pdf_pages(file_path: str) -> int:
    """在共同 PDFium 锁内读取真实页数，不提取文字或预渲染页面。"""
    import pypdfium2 as pdfium

    from yuxi.knowledge.utils.pdf_utils import PDFIUM_LOCK

    with PDFIUM_LOCK:
        document = pdfium.PdfDocument(str(file_path))
        try:
            count = len(document)
            if count < 1:
                raise ValueError("PDF 没有可读取的页面")
            return count
        finally:
            document.close()


async def read_native_page_async(file_path: str, page: int) -> list[dict]:
    """读取指定页，取消时等待 PDFium 释放源文件。"""
    return await _run_pdfium(read_native_blocks, file_path, page_number=page)


def read_native_blocks(
    file_path: str, *, page_info: dict | None = None, page_number: int | None = None
) -> list[dict]:
    """在共同 PDFium 锁内按行聚合原生字符，坐标匹配可见页面。"""
    import pypdfium2 as pdfium

    from yuxi.knowledge.utils.pdf_utils import PDFIUM_LOCK

    blocks = []
    with PDFIUM_LOCK:
        document = pdfium.PdfDocument(str(file_path))
        try:
            if page_info is not None:
                page_info["page_count"] = len(document)
            pages = range(len(document)) if page_number is None else (page_number - 1,)
            for page_index in pages:
                page = document[page_index]
                try:
                    position, device_width, device_height = _page_position(pdfium, page)
                    textpage = page.get_textpage()
                    try:
                        count = textpage.count_chars()
                        limit = 100_000 if page_number is not None else 2_000_000
                        if count > limit:
                            raise ValueError("PDF 单页原生字符数超过处理上限")
                        line = []
                        for index in range(count):
                            codepoint = pdfium.raw.FPDFText_GetUnicode(textpage, index)
                            char = chr(codepoint) if codepoint else ""
                            if char in {"\r", "\n"}:
                                _append_line(blocks, line, page_index + 1)
                                line = []
                                continue
                            if not char:
                                continue
                            left, bottom, right, top = textpage.get_charbox(index)
                            corners = [(x, y) for x in (left, right) for y in (bottom, top)]
                            bbox = _visible_bbox(position, device_width, device_height, corners)
                            angle = float(pdfium.raw.FPDFText_GetCharAngle(textpage, index))
                            # 在原始文字基线的法向上分行，页面 Rotate 不改变分行。
                            normal = -(left + right) / 2 * math.sin(angle) + (bottom + top) / 2 * math.cos(angle)
                            extent = abs(math.sin(angle)) * (right - left) + abs(math.cos(angle)) * (top - bottom)
                            if line and not char.isspace():
                                previous = next((item for item in reversed(line) if not item["text"].isspace()), None)
                                if previous is not None:
                                    old_normal, old_extent, old_angle = previous["baseline"]
                                    distance = abs(normal - old_normal)
                                    line_height = max(old_extent, extent, 0.001)
                                    if abs(math.sin(angle - old_angle)) > 0.25 or distance > line_height * 0.7:
                                        _append_line(blocks, line, page_index + 1)
                                        line = []
                            origin_x, origin_y = ctypes.c_double(), ctypes.c_double()
                            has_origin = pdfium.raw.FPDFText_GetCharOrigin(textpage, index, ctypes.byref(origin_x), ctypes.byref(origin_y))
                            origin_normal = -origin_x.value * math.sin(angle) + origin_y.value * math.cos(angle) if has_origin else None
                            font_size = float(pdfium.raw.FPDFText_GetFontSize(textpage, index))
                            line.append({
                                "index": index, "text": char, "bbox": bbox, "baseline": (normal, extent, angle),
                                "font_size": font_size if math.isfinite(font_size) and font_size > 0 else None,
                                "origin_normal": origin_normal if origin_normal is not None and math.isfinite(origin_normal) else None,
                            })
                        _append_line(blocks, line, page_index + 1)
                    finally:
                        textpage.close()
                finally:
                    page.close()
        finally:
            document.close()
    return blocks


def read_native_image_regions(file_path: str, *, diagnostics: list[dict] | None = None) -> list[dict]:
    """按 PDF 绘制实例返回原图区域，重复资源保留每次位置且不提取字节。"""
    return _read_native_images(file_path, diagnostics)


async def read_native_image_regions_async(file_path: str, diagnostics: list[dict]) -> list[dict]:
    """异步获取不含图像字节的全部区域，结束后再释放源文件。"""
    return await _run_pdfium(_read_native_images, file_path, diagnostics)


def native_figure_context(blocks: list[dict], lines: list[tuple[str, list]]) -> dict:
    """用同页印刷行校准取图视图中的图注、正文和编号公式。"""
    title = re.compile(r"(?:图|fig(?:ure)?\.?)s?\d+")
    captions = {}
    headers = []
    article = {}
    formulas = defaultdict(list)
    # 只在定位文字行时忽略横线字形差异，保留正文和公式中的实际字符。
    dashes = str.maketrans("−–‐‑", "----")
    for block in blocks:
        text = unicodedata.normalize("NFKC", "".join(block["content"].split())).casefold()
        if block["type"] == "caption" and title.match(text):
            captions[block["id"]] = text
        elif block["type"] == "page_header":
            headers.append(text.translate(dashes))
        elif block["type"] in {"text", "title"} and block.get("bbox"):
            article[block["id"]] = (text.translate(dashes), block["bbox"])
        elif block["type"] == "formula" and block.get("bbox"):
            number = re.search(r"\\(?:(?:quad|qquad)\((\d+)\)|tag\*?\{(\d+)\})$", text.removesuffix("$$"))
            if number:
                formulas[number[1] or number[2]].append(block["id"])

    boundaries = []
    matches = defaultdict(list)
    labels = defaultdict(list)
    panel_rows = []
    rows = []
    for content, box in lines:
        text = unicodedata.normalize("NFKC", "".join(content.split())).casefold()
        if text.startswith(("(a)", "(b)")):
            panel_rows.append((text, box))
        if box[3] <= 0.15 and len(text) >= 10 and any(text.translate(dashes) in header for header in headers):
            boundaries.append(box)
            continue
        if formulas and (label := re.search(r"\((\d+)\)$", text)):
            # 式号可能独占一段，也可能和等式在同一印刷行。正文末尾的“参见式（4）”不作定位依据。
            prefix = text[:label.start()]
            if not prefix or ("=" in prefix and not re.search(r"[\u4e00-\u9fff]", prefix)):
                labels[label[1]].append(box)
        if len(text) < 5:
            continue
        if (number := title.match(text)) and number.end() < len(text):
            keys = [key for key, caption in captions.items() if _matches_printed_caption(caption, text)]
            if len(keys) == 1:
                matches[keys[0]].append(box)
            # 双语图注可共用一个模型块，英文行同样界定下一幅图的搜索范围。
            if keys or any(text in caption for caption in captions.values()):
                boundaries.append(box)
                continue
        rows.append((text.translate(dashes), box))
    context, paragraph_ends = _article_figure_context(article, rows)
    for number, keys in formulas.items():
        if len(keys) == 1 and len(labels[number]) == 1:
            context[keys[0]] = {"native_formula_label": labels[number][0]}
    # 段首只用于纠正正文位置，不据此排除 Form 上方可能独立绘制的图例。
    boundaries.extend(paragraph_ends)
    for block in blocks:
        boxes = matches.get(block["id"], ())
        if len(boxes) == 1:
            context[block["id"]] = {
                "bbox": boxes[0], "predicted_bbox": block.get("bbox"), "native_boundaries": boundaries,
                "panel_rows": panel_rows,
            }
    return context


def _matches_printed_caption(caption: str, line: str) -> bool:
    """核对图注印刷行，容许温度符号缺字和一个相邻重复汉字。"""
    # 部分符号字体缺少度号的 Unicode 映射，仍须核对温度数值和其余图注。
    if "°c" in caption:
        caption = re.sub(r"(?<=\d)°c", "c", caption)
        line = re.sub(r"(?<=\d)[°\x01\ufffd]c", "c", line)
    if len(caption) < len(line):
        return False
    for index, char in enumerate(line):
        extra = caption[index]
        if extra != char:
            return (
                index > 0 and "\u4e00" <= extra <= "\u9fff" and extra == caption[index - 1]
                and caption.startswith(line[index:], index + 1)
            )
    return True


def _article_figure_context(article: dict, rows: list) -> tuple[dict, list]:
    """分别核对同栏段首和段尾，行内公式拆行时只使用可确认的一端。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    # 用足够长的连续原文区分正文和短词图例，短段尾须有终止标点且贴近原预测框。
    starts, ends = defaultdict(list), defaultdict(list)
    for text, box in rows:
        if len(text) >= 10:
            starts[text[:10]].append((text, box))
        if len(text) >= 10 or text.endswith(("。", ".", "!", "?")):
            ends[text[-10:]].append(box)

    def unique_row(boxes: list, area: list) -> list | None:
        """同一印刷位置须唯一，并与对应栏对齐。"""
        if len(boxes) == 1 and overlap_fraction(boxes[0], area) >= 0.5:
            return boxes[0]
        return None

    context, paragraph_ends = {}, []
    for key, (text, box) in article.items():
        left, top, right, bottom = box
        column = [left, top - 0.15, right, bottom + 0.15]
        first = starts.get(text[:10], [])
        head = None
        if len(first) == 1:
            line, area = first[0]
            if text.startswith(line) and overlap_fraction(area, column) >= 0.5:
                head = area
        tail = unique_row(ends.get(text[-10:], []), column) if len(text) >= 10 else None
        if not tail and text.endswith(("。", ".", "!", "?")):
            close = [left, head[1] if head else top, right, bottom + 0.04]
            for size in range(min(9, len(text)), 4, -1):
                tail = unique_row(ends.get(text[-size:], []), close)
                if tail:
                    break
        if not head and not tail:
            continue
        if head and tail and head[1] >= tail[3]:
            continue
        if tail:
            paragraph_ends.append(tail)
        verified = [head] if head else []
        if tail and tail != head:
            verified.append(tail)
        top = head[1] if head else min(top, tail[1])
        bottom = tail[3] if tail else max(bottom, head[3])
        context[key] = {"bbox": [left, top, right, bottom], "native_text_rows": verified}
        if not tail:
            context[key]["search_bottom"] = box[3]
    return context, paragraph_ends


async def extract_native_figures(
    file_path: str, blocks: list[dict], figures: list[dict], diagnostics: list[dict], *, locations: dict | None = None
) -> dict:
    """按原生对象还原模型识别到的插图，取消时等待源文件释放。"""
    figure_pages = {f["page"] for f in figures if locations is None or f["id"] in locations}
    by_page = {}
    for block in blocks:
        if block["page"] in figure_pages:
            by_page.setdefault(block["page"], []).append(block)
    caption_ids = {figure["id"]: figure.get("caption_block_id") for figure in figures}
    records = await _run_pdfium(_read_native_images, file_path, diagnostics, by_page, caption_ids, locations)
    return {record["id"]: record for record in records}


def _read_native_images(
    file_path: str,
    diagnostics: list[dict] | None,
    figure_pages: dict[int, list[dict]] | None = None,
    caption_ids: dict[str, str | None] | None = None,
    locations: dict | None = None,
) -> list[dict]:
    """在页面关闭前读取位图位置或生成已定位插图的资产。"""
    import pypdfium2 as pdfium

    from yuxi.knowledge.utils.pdf_utils import PDFIUM_LOCK

    regions = []
    with PDFIUM_LOCK:
        document = pdfium.PdfDocument(str(file_path))
        try:
            for page_index in range(len(document)):
                if figure_pages is not None and page_index + 1 not in figure_pages:
                    continue
                page = document[page_index]
                try:
                    position, device_width, device_height = _page_position(pdfium, page)
                    page_images = []
                    image_roots = {}
                    page_objects = []
                    layout = []
                    form_contents = defaultdict(Counter)
                    root = None
                    regions_complete = True
                    layout_complete = True
                    for index, item in enumerate(page.get_objects(max_depth=16)):
                        if index >= 100_000:
                            message = "PDF 单页对象数超过区域遍历上限"
                            if diagnostics is None:
                                raise ValueError(message)
                            diagnostics.append({"kind": "native_image_object_limit", "page": page_index + 1, "message": message})
                            regions_complete = False
                            break
                        if item.type == pdfium.raw.FPDF_PAGEOBJ_FORM and item.level >= 15:
                            message = {
                                "kind": "native_image_depth_limit",
                                "page": page_index + 1,
                                "message": "Form 嵌套超过 16 层，不能保证图位完整",
                            }
                            if diagnostics is None:
                                raise ValueError(message["message"])
                            diagnostics.append(message)
                            regions_complete = False
                        is_image = item.type == pdfium.raw.FPDF_PAGEOBJ_IMAGE
                        if figure_pages is not None:
                            if item.level == 0:
                                root = item
                                page_objects.append(item)
                            else:
                                form_contents[id(root)][item.type] += 1
                        if not is_image and (figure_pages is None or item.level != 0):
                            continue
                        try:
                            bbox = _page_object_bbox(item, position, device_width, device_height, is_image=is_image)
                            if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
                                continue
                            if figure_pages is None:
                                regions.append({
                                    "id": f"native_image_p{page_index + 1}_o{index}",
                                    "page": page_index + 1,
                                    "order": len(regions),
                                    "bbox": bbox,
                                })
                            else:
                                if is_image:
                                    page_images.append((item, bbox))
                                    image_roots[id(item)] = id(root)
                                if item.level == 0:
                                    layout.append((item, bbox))
                        except (ValueError, pdfium.PdfiumError) as exc:
                            if diagnostics is None:
                                raise ValueError(f"第 {page_index + 1} 页图像 {index} 位置无法读取") from exc
                            diagnostics.append(
                                {
                                    "kind": "native_image_region_failed" if is_image else "native_object_region_failed",
                                    "page": page_index + 1,
                                    "object_index": index,
                                    "message": "原生对象无法定位，未猜测替代位置",
                                }
                            )
                            if is_image:
                                regions_complete = False
                            if item.level == 0:
                                layout_complete = False
                    if figure_pages is not None and regions_complete and layout_complete:
                        raw = pdfium.raw
                        graphical_forms = {
                            form_id for form_id, kinds in form_contents.items()
                            if kinds[raw.FPDF_PAGEOBJ_PATH] or kinds[raw.FPDF_PAGEOBJ_SHADING]
                            or kinds[raw.FPDF_PAGEOBJ_IMAGE] > 1
                            or (kinds[raw.FPDF_PAGEOBJ_IMAGE] and kinds[raw.FPDF_PAGEOBJ_TEXT])
                        }
                        independent_images = [
                            (item, bbox) for item, bbox in page_images
                            if image_roots[id(item)] not in graphical_forms
                        ]
                        regions.extend(_extract_page_figures(
                            page, figure_pages[page_index + 1], caption_ids or {}, independent_images,
                            page_objects, layout, graphical_forms, locations,
                        ))
                finally:
                    page.close()
        finally:
            document.close()
    return regions


def _page_object_bbox(item, position, width, height, *, is_image: bool) -> list[float]:
    """沿 Form 的坐标变换将对象范围投影到可见页面。"""
    if is_image:
        corners = [(0, 0), (1, 0), (1, 1), (0, 1)]
        current = item
        while current is not None:
            matrix = current.get_matrix()
            corners = [matrix.on_point(x, y) for x, y in corners]
            current = current.container
    else:
        left, bottom, right, top = item.get_bounds()
        corners = [(left, bottom), (right, bottom), (left, top), (right, top)]
    if not all(math.isfinite(value) for point in corners for value in point):
        raise ValueError("原生对象包含非有限坐标")
    return _visible_bbox(position, width, height, corners)


def _extract_page_figures(
    page, blocks, caption_ids, page_images, page_objects, layout, graphical_forms, locations
) -> list[dict]:
    """优先渲染完整 Form，其次取独立位图，再用原生版面定位分散绘图。"""
    from pypdfium2 import PdfiumError, raw

    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    form_objects = [(item, box) for item, box in layout if id(item) in graphical_forms and not _page_background(box)]
    form_boxes = [box for _, box in form_objects]
    image_layout = [(item, box) for item, box in page_images if not _page_background(box)]
    image_boxes = [box for _, box in image_layout]
    blocks = _group_form_panels(blocks, caption_ids, form_boxes)
    by_id = {block["id"]: block for block in blocks}
    captions = {}
    for index, block in enumerate(blocks):
        if "native_formula_label" in block:
            blocks[index] = _align_formula_to_form(block, form_boxes)
            continue
        if block["id"] not in caption_ids:
            continue
        caption = block.get("main_caption") or by_id.get(caption_ids[block["id"]])
        if not caption and index + 1 < len(blocks) and "native_boundaries" in blocks[index + 1]:
            caption = blocks[index + 1]
        captions[block["id"]] = caption
        if caption and caption.get("predicted_bbox"):
            blocks[index] = _align_figure_to_caption(block, caption, form_boxes, image_boxes)
    figures = [block for block in blocks if block["id"] in caption_ids]
    forms = {}
    for item, box in form_objects:
        matches = [
            block for block in figures
            if _form_matches_figure(box, block["bbox"], captions[block["id"]])
        ]
        for block in matches:
            shared = len(matches) > 1 or any(
                other is not block and overlap_fraction(other["bbox"], box) >= 0.5 for other in figures
            )
            forms.setdefault(block["id"], []).append((item, box, shared))

    images = _match_page_images(figures, image_layout, forms.keys())
    overlays = [
        (item, box) for item, box in layout
        if not _page_background(box) and (
            item.type in (raw.FPDF_PAGEOBJ_PATH, raw.FPDF_PAGEOBJ_SHADING, raw.FPDF_PAGEOBJ_TEXT)
            or id(item) in graphical_forms
        )
    ]
    drawings = [box for item, box in overlays if item.type != raw.FPDF_PAGEOBJ_TEXT]
    labels = [box for item, box in overlays if item.type == raw.FPDF_PAGEOBJ_TEXT]
    label_ids = {id(box) for box in labels}
    margin_rules = [
        box
        for item, box in layout
        if item.type == raw.FPDF_PAGEOBJ_PATH
        and box[2] - box[0] >= 0.7
        and box[3] - box[1] <= 0.003
        and (box[3] <= 0.15 or box[1] >= 0.85)
    ]
    records = []
    for block in figures:
        block_id = block["id"]
        if locations is not None and block_id not in locations:
            continue
        candidates = forms.get(block_id, [])
        # 未取得资产时仍把本轮匹配位置传给补定位请求及其回执校验。
        source = {"id": block_id, "bbox": block["bbox"]}
        caption = captions[block_id]
        search = _figure_search_area(block, caption, blocks)
        evidence = search or block["bbox"].copy()
        # 图像占据大部分页面时，图框外已经识别的正文仍属于原页。
        competing = []
        for other in blocks:
            if other is block or not other.get("bbox"):
                continue
            # 模型图框可能已经压住正文。核实过的印刷行始终参与冲突检查。
            competing.extend((other, row) for row in other.get("native_text_rows", ()))
            if (
                other["id"] in caption_ids or other["type"] == "caption"
                or overlap_fraction(other["bbox"], block["bbox"]) < 0.5
            ):
                competing.append((other, other["bbox"]))
        external_graphics = []
        if locations is not None:
            search = locations[block_id].copy()
        if block_id in images:
            bounds, parts = images[block_id]
            single = len(parts) == 1 and parts[0][0].level == 0
            bitmap_caption = None
            if single and _has_native_caption(bounds, block["bbox"], caption, max_gap=0.05):
                bitmap_caption = caption
                evidence = _figure_evidence(bounds, evidence, *_figure_text_bounds(bounds, caption))
            # 与位图分离的标注不会触发跨界检查。两轮都要核对它们没有被区域回退遗漏。
            external_graphics = [bounds] + [
                box for box in drawings + labels + image_boxes
                if overlap_fraction(box, evidence) >= 0.5 and not overlap_fraction(box, bounds)
            ]
            if locations is None:
                try:
                    image = _extract_embedded_image(
                        page, bounds, parts, image_layout, overlays, bitmap_caption, evidence, competing
                    )
                    if image.get("data"):
                        records.append({**source, **image})
                        continue
                    source["reason"] = image["reason"]
                except (PdfiumError, OSError, ValueError, ZeroDivisionError) as exc:
                    source["reason"] = f"位图提取或对照渲染失败（{type(exc).__name__}）"
        try:
            if len(candidates) == 1 and not candidates[0][2]:
                item, form_box, _ = candidates[0]
                if _has_native_caption(form_box, block["bbox"], caption):
                    # 预测框可能伸进下方图注、甚至下一段正文，以实际印刷行界定图外证据。
                    top, bottom = _figure_text_bounds(form_box, caption)
                    evidence = _figure_evidence(form_box, evidence, top, bottom)
                    if locations is None:
                        search = evidence
                    else:
                        # 补定位只提示图在哪里，不能越过已核实的段尾和图注。
                        search[1], search[3] = max(search[1], top), min(search[3], bottom)
                    source["main_caption"] = caption
                # 页眉页脚可能没有模型块，只用完整 Form 外的通栏分隔线限制查找。
                for rule in margin_rules:
                    if not rule[0] <= (form_box[0] + form_box[2]) / 2 <= rule[2]:
                        continue
                    if rule[3] <= form_box[1]:
                        evidence[1] = max(evidence[1], rule[3])
                    elif rule[1] >= form_box[3]:
                        evidence[3] = min(evidence[3], rule[1])
                external_graphics = [
                    other
                    for other in drawings + labels + image_boxes
                    if overlap_fraction(other, evidence) >= 0.5 and overlap_fraction(other, form_box) < 0.9
                ]
                conflict = next((b["id"] for b, box in competing if overlap_fraction(box, form_box) >= 0.5), None)
                text_only = all(id(box) in label_ids for box in external_graphics)
                if conflict:
                    source["reason"] = f"Form 范围内还有其他正文、图注或插图（{conflict}）"
                # 空白排版也可能有文字边框。连同图外文字一起比较，不能只看图内像素。
                elif external_graphics and not (
                    locations is None and text_only and "main_caption" in source
                    and _render_verified_form(page, page_objects, item, _bounding_box([form_box, *external_graphics]))
                ):
                    kind = "文字" if text_only else "绘图或文字"
                    source["reason"] = f"同栏范围内存在 Form 外的{kind}（共 {len(external_graphics)} 个对象）"
                elif locations is None:
                    data = _render_verified_form(page, page_objects, item, form_box)
                    if data:
                        records.append({**source, "bbox": form_box, "data": data, "image_source": "pdf_form"})
                        continue
                    source["reason"] = "隔离 Form 与原页同一区域的图像不一致"
            elif candidates:
                source["reason"] = "多个 Form 或独立图块的归属冲突"
            box, failure = _native_figure_region(
                block, search, blocks, drawings + image_boxes, labels, relocated=locations is not None
            ) if search else (None, "缺少同栏图注限定的查找范围")
            # 区域回退也必须保留原生插图和独立图例。
            if box and all(overlap_fraction(other, box) == 1 for other in external_graphics):
                data = _render_pdf_page_region(page, box, scale=3)
                origin = "pdf_relocated_region" if locations is not None else "pdf_native_region"
                records.append({**source, "bbox": box, "data": data, "image_source": origin})
                continue
            source.setdefault("reason", failure or "成图范围遗漏了原图或独立图例")
        except (PdfiumError, OSError, ValueError) as exc:
            source["reason"] = f"原生插图渲染失败（{type(exc).__name__}）"
        records.append(source)

    grouped = []
    for source in records:
        owner = by_id[source["id"]]
        if "main_caption" not in owner:
            continue
        source["main_caption"] = owner["main_caption"]
        if source.get("data"):
            member = {"grouped_into": owner["id"]}
        else:
            member = {"retry_with": owner["id"], "reason": source.get("reason", "无法定位组合插图的完整范围")}
        grouped.extend({"id": panel_id, **member} for panel_id in owner["panel_ids"])
    records.extend(grouped)
    return records


def _group_form_panels(blocks: list[dict], caption_ids: dict, form_boxes: list) -> list[dict]:
    """只在匹配视图合并同一 Form 内连续且共用总图注的子图，保留原文块。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    members = defaultdict(list)
    ambiguous = set()
    for index, block in enumerate(blocks):
        if block["id"] not in caption_ids:
            continue
        hits = [i for i, box in enumerate(form_boxes) if overlap_fraction(block["bbox"], box) >= 0.5]
        if len(hits) == 1:
            members[hits[0]].append(index)
        else:
            ambiguous.update(hits)

    replacements = {}
    hidden = set()
    for form_index, positions in members.items():
        form = form_boxes[form_index]
        panels = [blocks[i] for i in positions]
        if form_index in ambiguous or any(
            b["type"] != "picture" or overlap_fraction(b["bbox"], form) < 0.75 for b in panels
        ):
            continue
        bounds = _bounding_box([b["bbox"] for b in panels])
        if overlap_fraction(form, bounds) < 0.5:
            continue
        panel_ids = [b["id"] for b in panels]
        links = {caption_ids[pid] for pid in panel_ids}
        caption, labels = _panel_caption(blocks, positions, form, links)
        if not caption:
            continue
        owner = panels[0]
        replacements[owner["id"]] = {
            **owner, "bbox": bounds, "main_caption": caption, "panel_ids": panel_ids[1:],
        }
        hidden.update(labels)
        hidden.update(panel_ids[1:])
    return [replacements.get(b["id"], b) for b in blocks if b["id"] not in hidden]


def _panel_caption(blocks: list[dict], positions: list[int], form: list, links: set) -> tuple[dict | None, set]:
    """核对连续子图序号与紧邻的同号总图注，兼容中英文图注各占一块。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    labels = set()
    panels = set(positions)
    titles = {}
    number = None
    for index in range(positions[0], len(blocks)):
        if index in panels:
            continue
        block = blocks[index]
        box = block.get("bbox")
        content = block["content"].strip()
        marker = re.match(r"(?:[(（]([a-z])[)）]|©)", content, re.I)
        if not titles and marker and block["type"] in {"caption", "text"}:
            # 一些回执将 (c) 转写为 ©，仅在第三个子图位置接受。
            letter = (marker[1] or "c").lower()
            if letter != chr(ord("a") + len(labels)):
                break
            if len(panels) > 1 and (len(labels) >= len(panels) or index != positions[len(labels)] + 1):
                break
            if (not box and block["type"] == "text") or (box and overlap_fraction(box, form) < 0.5):
                break
            labels.add(block["id"])
            continue
        if index < positions[-1] or block["type"] != "caption":
            break
        title = re.match(r"(?:图|Fig(?:ure)?[.．]?)\s*(S?\d+(?:[.-]\d+)*)", content, re.I)
        if not title:
            break
        if box:
            width = min(form[2], box[2]) - max(form[0], box[0])
            max_gap = 0.07 if titles else 0.04
            if width < 0.5 * min(form[2] - form[0], box[2] - box[0]) or not -0.01 <= box[1] - form[3] <= max_gap:
                break
        if number and number != title[1].lower():
            return None, set()
        number = title[1].lower()
        titles[block["id"]] = block

    if not titles or links - labels - {None} - titles.keys():
        return None, set()
    shared = len(panels) > 1 and links.issubset(titles)
    if not shared and len(labels) < max(2, len(panels)):
        return None, set()
    return next(iter(titles.values())), labels


def _align_formula_to_form(block: dict, form_boxes: list) -> dict:
    """只用同栏独立小型 Form 右端的唯一式号校准公式位置。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    label = block["native_formula_label"]
    left, top, right, bottom = block["bbox"]
    candidates = []
    for form in form_boxes:
        if overlap_fraction(label, form) < 0.9 or label[2] < form[0] + 0.8 * (form[2] - form[0]):
            continue
        width = min(right, form[2]) - max(left, form[0])
        if width < 0.75 * max(right - left, form[2] - form[0]):
            continue
        if form[3] - form[1] <= min(0.08, 2 * (bottom - top)) and abs(form[1] - top) <= 0.1:
            candidates.append(form)
    if len(candidates) != 1:
        return block
    # 即使模型图框盖住了公式，实际公式仍须作为独立边界参与冲突检查。
    return {**block, "bbox": candidates[0], "native_text_rows": candidates}


def _align_figure_to_caption(block: dict, caption: dict, form_boxes: list, image_boxes: list) -> dict:
    """图框与图注一起上下偏移时，用印刷图注校准未匹配的图位。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    figure = block["bbox"]
    left, top, right, bottom = figure
    predicted = caption["predicted_bbox"]
    printed = caption["bbox"]
    if not 0 <= predicted[1] - bottom <= 0.035:
        return block
    if any(not left <= (box[0] + box[2]) / 2 <= right for box in (predicted, printed)):
        return block
    # 通栏图框能同时覆盖左右栏的图注，仍需核对两个图注本身属于同一栏。
    width = min(predicted[2], printed[2]) - max(predicted[0], printed[0])
    if width < 0.5 * min(predicted[2] - predicted[0], printed[2] - printed[0]):
        return block

    offset = printed[1] - predicted[1]
    shifted = [left, top + offset, right, bottom + offset]
    if abs(offset) > 0.15 or shifted[1] < 0 or shifted[3] > 1:
        return block
    # 原图框已有候选时保留原有归属和冲突检查。
    if any(_form_matches_figure(form, figure, caption) for form in form_boxes):
        return block
    if any(overlap_fraction(figure, box) >= 0.5 for box in image_boxes):
        return block
    parts = [box for box in image_boxes if overlap_fraction(box, figure) >= 0.5]
    if parts and overlap_fraction(figure, _bounding_box(parts)) >= 0.5:
        return block
    matches = [form for form in form_boxes if _form_matches_figure(form, shifted, caption)]
    matches.extend(box for box in image_boxes if _has_native_caption(box, shifted, caption))
    if len(matches) != 1 or not _has_native_caption(matches[0], shifted, caption):
        return block
    return {**block, "bbox": shifted}


def _extract_embedded_image(page, bounds, parts, image_layout, overlays, caption, evidence, competing) -> dict:
    """核对位图的归属和图外内容，必要时把独立印刷的子图标注合入成图。"""
    from pypdfium2 import raw

    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    image_ids = {id(item) for item, _ in parts}
    panels = _bitmap_panel_rows(bounds, caption) if caption else []
    labels = [
        box for item, box in overlays
        if panels and item.type == raw.FPDF_PAGEOBJ_TEXT and any(overlap_fraction(box, row) >= 0.5 for row in panels)
    ]
    region = _bounding_box([bounds, *panels, *labels])
    if panels and (not labels or region[3] >= caption["bbox"][1]):
        return {"reason": "子图标注无法与总图注分离"}
    if _page_background(region):
        return {"reason": "位图与标注覆盖整页"}
    for other, box in competing:
        prediction = box is other.get("bbox") and "native_boundaries" not in other
        if overlap_fraction(box, region) < (0.5 if prediction else 0.1):
            continue
        # 同步上移的表题和表格会压住上一幅图。只放行原先排在预测图注下方的表格，再核对原生对象。
        if caption and prediction and (predicted := caption.get("predicted_bbox")) and box[1] >= predicted[3]:
            if other["type"] == "table" or (
                other["type"] == "caption" and re.match(r"^(表|Table)\s*\d+", other["content"].strip(), re.I)
            ):
                continue
        if panels and other["type"] == "text":
            text = unicodedata.normalize("NFKC", "".join(other["content"].split())).casefold()
            # 纯 (a)、(b) 太短，无法形成段首或段尾证据，须直接核对文字和双向位置。
            if any(
                text == label and row in panels and (
                    row in other.get("native_text_rows", ())
                    or (overlap_fraction(box, row) >= 0.5 and overlap_fraction(row, box) >= 0.5)
                )
                for label, row in caption["panel_rows"]
            ):
                continue
        return {"reason": f"位图范围与其他版面块冲突（{other['id']}）"}
    if any(
        id(item) not in image_ids and (overlap_fraction(box, evidence) >= 0.5 or overlap_fraction(box, region) > 0)
        for item, box in image_layout
    ):
        return {"reason": "位图范围内还有独立图块"}

    # 背景路径的外框可能一直延伸到图注。对照覆盖路径的完整范围，避免误删图例或可见遮罩。
    label_ids = {id(box) for box in labels}
    hidden = [
        (item, box) for item, box in overlays if id(box) not in label_ids
        and (overlap_fraction(box, evidence) >= 0.5 or overlap_fraction(box, region) > 0)
    ]
    if hidden:
        if len(parts) != 1 or parts[0][0].level != 0:
            return {"reason": "组合或嵌套位图还包含绘图或文字"}
        area = _bounding_box([region, *(box for _, box in hidden)])
        if not _render_unchanged_without(page, (item for item, _ in hidden), area):
            return {"reason": "位图之外还有可见绘图或文字"}
    if panels:
        data = _render_pdf_page_region(page, region, scale=3)
        return {"bbox": region, "data": data, "image_source": "pdf_native_region"}
    return {"bbox": bounds, "data": _figure_png(parts, bounds), "image_source": "pdf_embedded_image"}


def _bitmap_panel_rows(bounds: list, caption: dict) -> list:
    """只接纳原图和总图注之间同一行的成对子图标注。"""
    rows = sorted(
        (box, text) for text, box in caption["panel_rows"]
        if bounds[3] <= box[1] and box[3] < caption["bbox"][1]
        and bounds[0] <= box[0] < box[2] <= bounds[2]
    )
    boxes = [box for box, _ in rows]
    if not boxes or max(box[1] for box in boxes) >= min(box[3] for box in boxes):
        return []
    center = (bounds[0] + bounds[2]) / 2
    if not boxes[0][0] < center < boxes[-1][2]:
        return []
    if not re.match(r"^\(a\).*\(b\)", "".join(text for _, text in rows)):
        return []
    return boxes


def _has_native_caption(form, figure, caption, *, max_gap: float = 0.035) -> bool:
    """原生总图注须紧邻对象下方，且同栏图位与对象仍有实际交集。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    if not caption or "native_boundaries" not in caption:
        return False
    box = caption["bbox"]
    if not 0 <= box[1] - form[3] <= max_gap:
        return False
    if not form[0] <= (box[0] + box[2]) / 2 <= form[2]:
        return False
    return overlap_fraction(figure, form) >= 0.25 and overlap_fraction(form, figure) >= 0.25


def _figure_text_bounds(form: list, caption: dict) -> tuple[float, float]:
    """取同栏最近的上方印刷行和下方图注，约束两轮查找。"""
    top = 0.0
    for box in caption["native_boundaries"]:
        width = min(box[2], form[2]) - max(box[0], form[0])
        if width >= 0.5 * min(box[2] - box[0], form[2] - form[0]) and box[3] <= form[1]:
            top = max(top, box[3])
    return top, caption["bbox"][1]


def _figure_evidence(form: list, evidence: list, top: float, bottom: float) -> list:
    """按原生正文和图注收紧纵向搜索，保留图外标注与图形的核对范围。"""
    left, start, right, _ = evidence
    left, right = min(left, form[0]), max(right, form[2])
    # 图框整体下移时仍要检查原图上方的独立图例。
    start = min(start, form[1] - 0.025)
    return [left, max(start, top), right, bottom]


def _form_matches_figure(form, figure, caption) -> bool:
    """用模型位置匹配 Form，模型框偏小时允许对应图注提供归属证据。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    if _has_native_caption(form, figure, caption):
        return True
    if overlap_fraction(figure, form) < 0.5:
        return False
    if overlap_fraction(form, figure) >= 0.5:
        return True
    box = caption.get("bbox") if caption else None
    if not box or overlap_fraction(figure, form) < 0.8:
        return False
    width = min(form[2], box[2]) - max(form[0], box[0])
    gap = max(box[1] - form[3], form[1] - box[3])
    return width >= 0.5 * min(form[2] - form[0], box[2] - box[0]) and 0 <= gap <= 0.035


def _render_verified_form(page, objects, form, bbox: list[float]) -> bytes | None:
    """隔离渲染目标 Form，恢复原页后仅接受与同一区域完全一致的结果。"""
    return _render_unchanged_without(page, (item for item in objects if item is not form), bbox)


def _render_unchanged_without(page, objects, bbox: list[float]) -> bytes | None:
    """临时隐藏指定对象，仅返回与原页同一区域像素一致的结果。"""
    from pypdfium2 import PdfiumError, raw

    disabled = []
    try:
        for item in objects:
            active = raw.FPDF_BOOL()
            if not raw.FPDFPageObj_GetIsActive(item, ctypes.byref(active)):
                raise PdfiumError("无法读取 PDF 绘图对象状态")
            if active.value:
                if not raw.FPDFPageObj_SetIsActive(item, False):
                    raise PdfiumError("无法隔离 PDF 绘图对象")
                disabled.append(item)
        isolated = _render_pdf_page_region(page, bbox, scale=3, draw_annots=False)
    finally:
        for item in disabled:
            raw.FPDFPageObj_SetIsActive(item, True)
    return isolated if isolated == _render_pdf_page_region(page, bbox, scale=3) else None


def _figure_search_area(block: dict, caption: dict | None, blocks: list[dict]) -> list[float] | None:
    """用图注和同栏相邻版面块约束散落子图的查找范围。"""
    seed = block["bbox"]
    caption_box = caption.get("bbox") if caption else None
    if not caption_box:
        return None
    width = min(seed[2], caption_box[2]) - max(seed[0], caption_box[0])
    if width < 0.5 * min(seed[2] - seed[0], caption_box[2] - caption_box[0]):
        return None
    corridor = [min(seed[0], caption_box[0]), seed[1], max(seed[2], caption_box[2]), seed[3]]
    search = _crop_with_boundaries(corridor, block, blocks, 0.018)
    top, bottom = 0.0, 1.0
    for other in blocks:
        box = other.get("bbox")
        if other is block or not box or box[0] >= search[2] or box[2] <= search[0]:
            continue
        if box[3] <= seed[1]:
            # 只有段首匹配时，仍按原预测段尾搜索上方图例。
            top = max(top, other.get("search_bottom", box[3]))
        if box[1] >= seed[3]:
            bottom = min(bottom, box[1])
    if caption_box[1] >= seed[3]:
        search[1], search[3] = top, min(caption_box[1], bottom)
    elif caption_box[3] <= seed[1]:
        search[1], search[3] = max(caption_box[3], top), bottom
    else:
        return None
    return search


def _native_figure_region(
    block: dict, search: list[float], blocks: list[dict], visuals: list, labels: list, *, relocated: bool
) -> tuple[list[float] | None, str | None]:
    """按真实图形及图内文字确定范围，多个图框争用时留待查阅原页。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    seed = search if relocated else block["bbox"]
    shapes = [box for box in visuals if not _page_background(box) and overlap_fraction(box, search) >= 0.25]
    if not shapes or overlap_fraction(seed, _bounding_box(shapes)) < 0.5:
        return None, "查找范围内缺少足够的原生图形"
    text_area = _crop_with_boundaries(_bounding_box(shapes), block, blocks, 0.018)
    shapes.extend(
        box for box in labels
        if overlap_fraction(box, text_area) >= 0.5 or (relocated and overlap_fraction(box, search) >= 0.5)
    )
    region = _crop_with_boundaries(_bounding_box(shapes), block, blocks, 0.004)
    if _page_background(region):
        return None, "原生图形范围覆盖整页"
    if relocated and (
        overlap_fraction(search, region) < 0.8 or overlap_fraction(region, search) < 0.5
        or overlap_fraction(block["bbox"], region) < 0.25
    ):
        return None, "原生图形范围与补定位框或原图位不符"
    for other in blocks:
        if other["id"] == block["id"]:
            continue
        boundaries = (other.get("bbox"), *other.get("native_text_rows", ()))
        if any(overlap_fraction(box, region) >= 0.10 for box in boundaries):
            return None, f"成图与其他版面块重叠（{other['id']}）"
    if any(
        0 < overlap_fraction(box, region) < 1
        for box in visuals + labels if not _page_background(box)
    ):
        return None, "成图边界截断了原生图形或文字"
    return region, None


def _page_background(box) -> bool:
    """避开扫描底图和横跨整页的背景对象。"""
    return box[2] - box[0] >= 0.9 and box[3] - box[1] >= 0.9


def _bounding_box(boxes: list) -> list[float]:
    """计算页面原生对象的联合范围。"""
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _match_page_images(blocks: list[dict], page_images: list, with_forms) -> dict:
    """为每个内嵌图像确定唯一的同页图块，保持子图的绘制顺序。"""
    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    images_by_block = {block["id"]: [] for block in blocks}
    ambiguous = set()
    unmatched = []
    for item, box in page_images:
        candidates = [block["id"] for block in blocks if overlap_fraction(box, block["bbox"]) >= 0.5]
        if len(candidates) == 1:
            images_by_block[candidates[0]].append((item, box))
        elif not candidates:
            unmatched.append((item, box))
        else:
            ambiguous.update(candidates)

    # 截偏的图框可能只碰到坐标轴。仅用双方唯一的同栏紧邻关系补配。
    nearby = {
        block["id"]: [] for block in blocks
        if not images_by_block[block["id"]] and block["id"] not in ambiguous
    }
    shared = set()
    for index, (_, box) in enumerate(unmatched):
        candidates = [
            block["id"] for block in blocks
            if block["id"] in nearby and _near_figure_box(box, block["bbox"])
        ]
        for block_id in candidates:
            nearby[block_id].append(index)
        if len(candidates) > 1:
            shared.add(index)

    sources = {}
    for block in blocks:
        block_id = block["id"]
        if block_id in with_forms:
            continue
        images = images_by_block[block_id]
        neighbors = nearby.get(block_id, [])
        if not images and len(neighbors) == 1 and neighbors[0] not in shared:
            images = [unmatched[neighbors[0]]]
        if block_id in ambiguous or not images:
            continue
        bounds = _bounding_box([box for _, box in images])
        # 扫描页也可能拆成多张条带位图，单独判断每张图无法排除整页。
        if _page_background(bounds):
            continue
        if overlap_fraction(block["bbox"], bounds) < 0.5 and not _near_figure_box(bounds, block["bbox"]):
            continue
        sources[block_id] = bounds, images
    return sources


def _near_figure_box(image: list[float], figure: list[float]) -> bool:
    """允许上下偏移的图框匹配同栏紧邻的完整内嵌图像。"""
    width = min(image[2], figure[2]) - max(image[0], figure[0])
    if width < 0.65 * max(image[2] - image[0], figure[2] - figure[0]):
        return False
    gap = max(image[1] - figure[3], figure[1] - image[3], 0)
    return gap <= min(0.025, (image[3] - image[1]) * 0.25)


def _figure_png(images: list, bounds: list[float]) -> bytes:
    """读取内嵌对象的像素与透明度，并按原页位置合成多张子图。"""
    from contextlib import ExitStack

    from PIL import Image

    max_pixels = 40_000_000
    with ExitStack() as stack:
        parts = []
        total_pixels = 0
        for item, box in images:
            width, height = item.get_px_size()
            left, bottom, right, top = item.get_bounds()
            object_width, object_height = right - left, top - bottom
            if min(object_width, object_height) <= 0 or not math.isfinite(object_width * object_height):
                raise ValueError("内嵌插图的绘制范围无效")
            scale = max(width, height) / min(object_width, object_height)
            if not math.isfinite(scale):
                raise ValueError("内嵌插图的缩放范围无效")
            total_pixels += math.ceil(object_width * scale) * math.ceil(object_height * scale)
            if total_pixels > max_pixels:
                raise ValueError("内嵌插图像素数过大")
            # 只渲染图像对象本身，保留透明遮罩，避免把周围正文截入。
            bitmap = item.get_bitmap(render=True)
            stack.callback(bitmap.close)
            image = stack.enter_context(bitmap.to_pil())
            parts.append((image, box))
        if len(parts) == 1:
            data = _png_bytes(parts[0][0])
        else:
            x0, y0, x1, y1 = bounds
            dx = max(image.width / (box[2] - box[0]) for image, box in parts)
            dy = max(image.height / (box[3] - box[1]) for image, box in parts)
            size = (math.ceil((x1 - x0) * dx), math.ceil((y1 - y0) * dy))
            if size[0] * size[1] > max_pixels:
                raise ValueError("合成插图像素数过大")
            with Image.new("RGBA", size, "white") as canvas:
                for image, (left, top, right, bottom) in parts:
                    pos = (round((left - x0) * dx), round((top - y0) * dy))
                    end = (round((right - x0) * dx), round((bottom - y0) * dy))
                    panel_size = (max(1, end[0] - pos[0]), max(1, end[1] - pos[1]))
                    with image.convert("RGBA") as rgba, rgba.resize(panel_size, Image.Resampling.LANCZOS) as panel:
                        canvas.alpha_composite(panel, dest=pos)
                data = _png_bytes(canvas)
        if len(data) > 32 * 1024 * 1024:
            raise ValueError("内嵌插图编码后超过大小上限")
        return data


def review_crop_region(block: dict, targets: list[dict], native: list[dict], blocks: list[dict]) -> list[float]:
    """沿真实原生行补齐局部上下文，外扩边缘并在邻栏和图表边界止步。"""
    regions = [target["source_region"]["bbox"] for target in targets]
    box = [min(item[0] for item in regions), min(item[1] for item in regions),
           max(item[2] for item in regions), max(item[3] for item in regions)]
    lines = [line["bbox"] for line in native if line.get("page") == block["page"] and line.get("bbox")
             and line["bbox"][1] < box[3] and line["bbox"][3] > box[1]
             and line["bbox"][0] < box[2] and line["bbox"][2] > box[0]]
    if lines:
        lines = [line for line in lines if line[2] - line[0] <= (block["bbox"][2] - block["bbox"][0]) * 1.5 + .04]
    if lines:
        box = [min(box[0], min(line[0] for line in lines)), min(box[1], min(line[1] for line in lines)),
               max(box[2], max(line[2] for line in lines)), max(box[3], max(line[3] for line in lines))]
        height = median(line[3] - line[1] for line in lines)
    else:
        height = min(.025, max(.006, (box[3] - box[1]) / max(1, len(str(block.get("content", ""))) / 70)))
    return _crop_with_boundaries(box, block, blocks, height)


def wide_crop_region(block: dict, targets: list[dict], native: list[dict], blocks: list[dict],
                     *, extra_rows: int = 1) -> list[float]:
    """覆盖目标所在原生行并并入上下邻行，供裁图可读门槛的扩图重渲染。

    与 review_crop_region 的差异：不做跨栏宽度过滤，保证门槛场景一定能
    拿到含基线上下文的大图；原生行不可用时退化为保守放大。
    """
    regions = [target["source_region"]["bbox"] for target in targets]
    box = [min(item[0] for item in regions), min(item[1] for item in regions),
           max(item[2] for item in regions), max(item[3] for item in regions)]
    # 同页全部行参与排序；目标所在行靠相交精确判定，避免初筛提前排除邻行。
    lines = [line for line in native if line.get("page") == block["page"] and line.get("bbox")]
    if not lines:
        return _expand_box(review_crop_region(block, targets, native, blocks), 1.5, 2.0)
    lines.sort(key=lambda line: (line["bbox"][1] + line["bbox"][3]) / 2)
    covered = [index for index, line in enumerate(lines)
               if line["bbox"][1] < box[3] and line["bbox"][3] > box[1]
               and line["bbox"][0] < box[2] and line["bbox"][2] > box[0]]
    if not covered:
        return _expand_box(review_crop_region(block, targets, native, blocks), 1.5, 2.0)
    first = max(0, min(covered) - extra_rows)
    last = min(len(lines) - 1, max(covered) + extra_rows)
    window = [line["bbox"] for line in lines[first:last + 1]]
    box = [min(box[0], min(line[0] for line in window)), min(box[1], min(line[1] for line in window)),
           max(box[2], max(line[2] for line in window)), max(box[3], max(line[3] for line in window))]
    height = median(line["bbox"][3] - line["bbox"][1] for line in lines)
    return _crop_with_boundaries(box, block, blocks, height)


def _crop_with_boundaries(box: list[float], block: dict, blocks: list[dict], height: float) -> list[float]:
    """区域外扩半行距，并在同页邻栏与图表边界中点止步。"""
    crop = [max(0., box[0] - height * 1.5), max(0., box[1] - height * .6),
            min(1., box[2] + height * 1.5), min(1., box[3] + height * .6)]
    for other in blocks:
        boundary = other.get("bbox")
        if other["id"] == block["id"] or other["page"] != block["page"] or not boundary:
            continue
        if boundary[1] < box[3] and boundary[3] > box[1]:
            if boundary[2] <= box[0]:
                crop[0] = max(crop[0], (boundary[2] + box[0]) / 2)
            elif boundary[0] >= box[2]:
                crop[2] = min(crop[2], (box[2] + boundary[0]) / 2)
        if boundary[0] < box[2] and boundary[2] > box[0]:
            if boundary[3] <= box[1]:
                crop[1] = max(crop[1], (boundary[3] + box[1]) / 2)
            elif boundary[1] >= box[3]:
                crop[3] = min(crop[3], (box[3] + boundary[1]) / 2)
    return crop


def _expand_box(bbox: list[float], width_factor: float, height_factor: float) -> list[float]:
    """以区域中心按倍数放大并 clamp 到页面，用于无原生行时的保守扩图。"""
    center_x, center_y = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    half_w, half_h = (bbox[2] - bbox[0]) * width_factor / 2, (bbox[3] - bbox[1]) * height_factor / 2
    return [max(0., center_x - half_w), max(0., center_y - half_h),
            min(1., center_x + half_w), min(1., center_y + half_h)]


async def render_pdf_region_async(file_path: str, page: int, bbox: list, scale: float = 3) -> bytes:
    """取消时等待 PDFium 释放源文件，再交给调用方清理。"""
    return await _run_pdfium(render_pdf_region, file_path, page, bbox, scale)


async def _run_pdfium(operation, *args, **kwargs):
    """等待 PDFium 线程结束后再传播取消。"""
    rendering = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(rendering)
    except asyncio.CancelledError:
        await asyncio.gather(rendering, return_exceptions=True)
        raise


def render_pdf_region(file_path: str, page: int, bbox: list, scale: float = 3) -> bytes:
    """渲染归一可见页面区域为 PNG，支持 PDF 与 PNG/JPEG 原图。"""
    from PIL import Image, ImageOps

    x0, y0, x1, y1 = _validated_region(page, bbox, scale)
    path = Path(file_path)
    if path.suffix.lower() in {".png", ".jpg", ".jpeg"}:
        if page != 1:
            raise ValueError("图片仅有第 1 页")
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source)
            try:
                width, height = image.size
                crop = (math.floor(x0 * width), math.floor(y0 * height), math.ceil(x1 * width), math.ceil(y1 * height))
                with image.crop(crop) as region:
                    factor = _bounded_scale(region.width, region.height, scale)
                    size = (max(1, math.ceil(region.width * factor)), max(1, math.ceil(region.height * factor)))
                    with region.resize(size) as resized:
                        return _png_bytes(resized)
            finally:
                if image is not source:
                    image.close()
    if path.suffix.lower() != ".pdf":
        raise ValueError("区域渲染仅支持 PDF、PNG 和 JPEG")

    import pypdfium2 as pdfium

    from yuxi.knowledge.utils.pdf_utils import PDFIUM_LOCK

    with PDFIUM_LOCK:
        document = pdfium.PdfDocument(str(path))
        try:
            if page > len(document):
                raise ValueError("区域页码超出文档范围")
            pdf_page = document[page - 1]
            try:
                return _render_pdf_page_region(pdf_page, (x0, y0, x1, y1), scale)
            finally:
                pdf_page.close()
        finally:
            document.close()


def _render_pdf_page_region(page, bbox, scale: float, *, draw_annots: bool = True) -> bytes:
    """持有 PDFium 锁时渲染已打开页面的可见区域。"""
    x0, y0, x1, y1 = bbox
    width, height = page.get_size()
    factor = _bounded_scale((x1 - x0) * width, (y1 - y0) * height, scale)
    # PDFium 的 crop 位于旋转后的画布，外扩一像素避免取整切掉边缘。
    crop = tuple(
        max(0, value - 1 / factor)
        for value in (x0 * width, (1 - y1) * height, (1 - x1) * width, y0 * height)
    )
    bitmap = page.render(scale=factor, crop=crop, draw_annots=draw_annots)
    try:
        with bitmap.to_pil() as image:
            return _png_bytes(image)
    finally:
        bitmap.close()


def _page_position(pdfium, page):
    """用 PDFium 自身映射处理固有旋转和 CropBox，避免重复手算变换。"""
    width, height = page.get_size()
    if width <= 0 or height <= 0 or not math.isfinite(width * height):
        raise ValueError("PDF 页面尺寸无效")
    device_width, device_height = math.ceil(width * 100), math.ceil(height * 100)
    if max(device_width, device_height) > 2_000_000_000:
        raise ValueError("PDF 页面尺寸超过设备坐标上限")
    return pdfium.PdfPosConv(page, (0, 0, device_width, device_height, 0)), device_width, device_height


def _visible_bbox(position, width, height, corners) -> list[float]:
    """把原生坐标角点包围盒映射到可见页的左上归一坐标。"""
    mapped = [position.to_bitmap(x, y) for x, y in corners]
    xs, ys = [point[0] / width for point in mapped], [point[1] / height for point in mapped]
    return [max(0.0, min(1.0, value)) for value in (min(xs), min(ys), max(xs), max(ys))]


def _append_line(blocks: list[dict], characters: list[dict], page: int) -> None:
    """保存一行文本和原始字符定位信息，不尝试修复字体编码。"""
    content = "".join(item["text"] for item in characters).strip()
    visible = [item for item in characters if not item["text"].isspace()]
    if not content or not visible:
        return
    bbox = [
        min(item["bbox"][0] for item in visible),
        min(item["bbox"][1] for item in visible),
        max(item["bbox"][2] for item in visible),
        max(item["bbox"][3] for item in visible),
    ]
    blocks.append(
        {
            "id": f"native_p{page}_c{characters[0]['index']}",
            "page": page,
            "bbox": bbox,
            "content": content,
            "chars": list(characters),
        }
    )


def _validated_region(page, bbox, scale) -> tuple[float, float, float, float]:
    """验证调用边界上的页码、区域和缩放倍数。"""
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("page 必须为 1 基正整数")
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError("bbox 必须包含四个归一坐标")
    values = tuple(float(value) for value in bbox)
    if not all(math.isfinite(value) and 0 <= value <= 1 for value in values):
        raise ValueError("bbox 坐标必须在 0 到 1 之间")
    if values[2] <= values[0] or values[3] <= values[1]:
        raise ValueError("bbox 必须有正面积")
    if not math.isfinite(float(scale)) or not 0 < scale <= 10:
        raise ValueError("scale 必须在 0 到 10 之间")
    return values


def _bounded_scale(width: float, height: float, requested: float) -> float:
    """限制目标位图长边和面积，直接渲染区域以避免整页内存峰值。"""
    if width <= 0 or height <= 0 or not math.isfinite(width * height):
        raise ValueError("原区域尺寸无效")
    return min(float(requested), 4092 / width, 4092 / height, math.sqrt(11_950_000 / (width * height)))


def _png_bytes(image) -> bytes:
    """在原生缓冲区关闭前完成 PNG 编码。"""
    buffer = io.BytesIO()
    if image.mode not in {"RGB", "RGBA", "L", "LA", "P", "1"}:
        with image.convert("RGB") as converted:
            converted.save(buffer, format="PNG")
    else:
        image.save(buffer, format="PNG")
    return buffer.getvalue()
