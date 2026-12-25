"""组合论文块、原图、局部复核和独立插图解释。"""

from __future__ import annotations

import asyncio
import io
import math
import re
from collections import Counter
from html import escape
from urllib.parse import urljoin, urlsplit


async def build_native_document(file_path: str):
    """轻量模式按原生位置组合图文，保留不确定字符的独立诊断。"""
    from yuxi.knowledge.parser.pdf_native import read_native_blocks, read_native_image_regions
    from yuxi.knowledge.parser.pdf_structure import render_document
    from yuxi.knowledge.parser.result import ParsedDocument

    native = await asyncio.to_thread(read_native_blocks, file_path)
    diagnostics: list[dict] = []
    images = []
    for item in await asyncio.to_thread(read_native_image_regions, file_path):
        if _is_full_page_region(item):
            # 全页对象是扫描页或背景图，不作为插图分析，避免逐页整图送模型。
            diagnostics.append({"kind": "native_full_page_image_skipped", "page": item["page"]})
            continue
        images.append(item)
    blocks = []
    repeated = Counter(str(item.get("content", "")).strip() for item in native)
    for index, item in enumerate(native):
        box = item.get("bbox")
        content = str(item.get("content", "")).strip()
        if not content:
            continue
        if box and (box[3] < 0.08 or box[1] > 0.94) and repeated[content] >= 2:
            continue
        if box and box[2] < 0.04 and box[3] - box[1] > 0.3:
            continue
        kind = "caption" if re.match(r"^Figure\s*\d+\.", content) else "text"
        if len(content) < 160 and "\n" not in content and re.match(r"^\d+(?:\.\d+)*\.\s+[A-Z]", content):
            kind = "title"
        blocks.append({
            **item, "id": f"p{item['page']}_native{index}", "idx": index,
            "type": kind, "format": "text", "content": content,
        })
    for index, item in enumerate(images):
        blocks.append({
            **item, "id": f"p{item['page']}_image{index}", "idx": index,
            "type": "picture", "content": "", "format": "markdown",
        })
    result = ParsedDocument(
        blocks=_native_reading_order(blocks), diagnostics=diagnostics,
        metadata={"engine": "disable", "review_status": "not_requested"},
    )
    if any("\ufffd" in str(block.get("content", "")) for block in blocks):
        result.diagnostics.append({"kind": "native_text_damage", "reason": "原生文字包含未恢复字符，公式保真请使用带公式能力的解析方式"})
    result.markdown = render_document(result.blocks)
    return result


async def enrich_document(result, file_path: str, params: dict, control=None, *, native_figures: dict | None = None):
    """先确保原图自足，再分别运行可选局部校对和插图解释。"""
    from yuxi.knowledge.parser.pdf_native import render_pdf_region_async
    from yuxi.knowledge.parser.pdf_structure import render_document
    from yuxi.services.pdf_review_service import review_pdf_document

    is_model_mode = params.get("pdf_parse_mode", "ocr") == "model"
    native_figures = native_figures or {}
    by_figure = {figure["id"]: figure for figure in result.figures}
    base_url = (params.get("_ocr_processor_kwargs") or {}).get("server_url") or ""
    for block in result.blocks:
        if control:
            await control.check_cancelled()
        kind = block.get("type")
        refs = list(dict.fromkeys(block.get("source_urls") or []))
        for index, reference in enumerate(refs):
            asset_id = f"{block['id']}_remote{index}"
            try:
                data, mime = await _read_service_image(reference, base_url)
            except Exception:
                # 外链无法取得时，按原PDF保留完整区域，不向任意主机取资源。
                if not block.get("bbox"):
                    raise ValueError("原图资源不可用且缺少原文定位") from None
                data = await render_pdf_region_async(file_path, block["page"], block["bbox"])
                mime = "image/png"
                result.diagnostics.append({"kind": "source_crop", "block_id": block["id"], "reason": "远程图片未取得，保留原PDF完整区域"})
                if kind == "table":
                    block["content"] = f"![](asset://{asset_id})"
                    block["format"] = "markdown"
                    result.diagnostics.append({"kind": "table_raster_fallback", "block_id": block["id"], "reason": "表格以原图保留，表格文字不可全文检索"})
                    refs = []
            result.assets[asset_id] = {"data": data, "mime": mime, "page": block["page"], "bbox": block.get("bbox"), "role": kind}
            block.setdefault("asset_ids", []).append(asset_id)
            block.setdefault("asset_id", asset_id)
            block["content"] = str(block.get("content", "")).replace(reference, f"asset://{asset_id}").replace(escape(reference, quote=True), f"asset://{asset_id}")
            if not refs:
                break
        if kind == "unknown" and not block.get("bbox"):
            if not str(block.get("content") or "").strip():
                raise ValueError("未知内容既无可用文字也无法定位原文")
            result.diagnostics.append({"kind": "unknown_region_unlocated", "block_id": block["id"], "reason": "保留未知类型原文文字，缺少定位，未猜测原图"})
        # 官方会把部分已知类型块返回为空文字（如 reference、footnote）。这些类型没有走 unknown 保底，
        # 正文会静默丢内容，因此按原PDF区域留一份可读截图；region_backup 把它排除出插图分析。
        blank_backup = (
            not str(block.get("content") or "").strip()
            and bool(block.get("bbox"))
            and kind not in {"page_header", "page_footer", "picture", "chemical_structure"}
        )
        if (kind in {"picture", "chemical_structure"} or (kind == "unknown" and block.get("bbox")) or blank_backup) and not block.get("asset_id"):
            if not block.get("bbox"):
                raise ValueError("插图缺少原图或可定位区域")
            asset_id = f"{block['id']}_source"
            native = native_figures.get(block["id"], {})
            if native.get("grouped_into"):
                block["grouped_into"] = native["grouped_into"]
                continue
            data = native.get("data")
            if data:
                block["bbox"] = native["bbox"]
                block["image_source"] = native["image_source"]
                if caption := native.get("main_caption"):
                    by_figure[block["id"]].update(caption_block_id=caption["id"], caption=caption["content"])
            elif is_model_mode and kind in {"picture", "chemical_structure"}:
                reason = native.get("reason", "缺少可独立定位的内嵌图像或可靠的绘图范围")
                owner = native_figures.get(native["retry_with"], {}) if native.get("retry_with") else native
                if failure := owner.get("location_failure"):
                    reason += f"。二次定位未通过（{failure}）"
                caption_id = by_figure.get(block["id"], {}).get("caption_block_id")
                data, widened, fallback_note = await _render_declared_region(
                    file_path, block, result.blocks, native_figures, caption_id
                )
                reason += fallback_note
                if data is None:
                    block["content"] = f"【插图见原 PDF 第 {block['page']} 页】"
                    result.diagnostics.append({
                        "kind": "figure_source_unresolved",
                        "page": block["page"],
                        "block_id": block["id"],
                        "reason": reason,
                    })
                    continue
                block["bbox"] = widened
                block["image_source"] = "declared_region_fallback"
                result.diagnostics.append({
                    "kind": "figure_region_fallback",
                    "page": block["page"],
                    "block_id": block["id"],
                    "bbox": widened,
                    "reason": reason,
                })
            else:
                data = await render_pdf_region_async(file_path, block["page"], block["bbox"])
            result.assets[asset_id] = {"data": data, "mime": "image/png", "page": block["page"], "bbox": block["bbox"], "role": kind}
            original = str(block.get("content") or "").strip() if kind == "unknown" else ""
            block.update(asset_id=asset_id, asset_ids=[asset_id], content=(original + "\n\n" if original else "") + f"![](asset://{asset_id})", format="markdown")
            if blank_backup:
                block["region_backup"] = True
                result.diagnostics.append({"kind": "blank_region_backup", "block_id": block["id"], "reason": "服务未返回该块文字，按原PDF区域保留图像证据"})
        if not block.get("region_backup") and (kind in {"picture", "chemical_structure"} or block.get("asset_ids")):
            figure = by_figure.get(block["id"], {"id": block["id"]})
            figure.update({key: block.get(key) for key in ("page", "bbox", "asset_id", "asset_ids", "type")})
            figure["image_url"] = f"asset://{block['asset_id']}" if block.get("asset_id") else ""
            if block.get("image_source"):
                figure["image_source"] = block["image_source"]
            if is_model_mode:
                figure.setdefault("caption", "")
            else:
                figure.setdefault("caption", _nearby_caption(result.blocks, block))
                if not figure.get("caption"):
                    figure["caption"] = _nearby_caption(result.blocks, block)
            figure.setdefault("analysis", "")
            figure.setdefault("analysis_status", "not_requested")
            by_figure[block["id"]] = figure
    # 模型与下载都只使用已解码、受大小限制的图像。
    for asset in result.assets.values():
        asset["data"], asset["mime"] = await asyncio.to_thread(normalize_document_image, asset["data"])
    result.figures = [figure for figure in by_figure.values() if figure.get("asset_id")]
    if not is_model_mode and params.get("ocr_engine") == "oxr_ocr" and file_path.lower().endswith(".pdf"):
        await review_pdf_document(result, file_path, params, control)
    else:
        result.metadata.setdefault("review_status", "not_requested")
    await schedule_figure_analysis(result, params, control)
    result.markdown = render_document(result.blocks)
    return result


def _is_full_page_region(item: dict) -> bool:
    """宽高均占页九成以上的绘制实例视为扫描页或背景图，不作为插图分析。"""
    box = item.get("bbox") or [0, 0, 0, 0]
    return box[2] - box[0] >= 0.9 and box[3] - box[1] >= 0.9


async def _render_declared_region(
    file_path: str, block: dict, result_blocks: list[dict], native_figures: dict, caption_id: str | None
) -> tuple[bytes | None, list[float] | None, str]:
    """原生提取失败时裁剪声明区域，范围不可靠或渲染失败时返回占位原因。"""
    from yuxi.knowledge.parser.pdf_native import render_pdf_region_async
    from yuxi.knowledge.parser.pdf_repair_rules import figure_regions_conflict

    bbox = block.get("bbox")
    if not _finite_area_bbox(bbox):
        return None, None, "。声明范围无效，未按声明区域兜底"
    same_page = [candidate for candidate in result_blocks if candidate.get("page") == block["page"]]
    widened = _widened_declared_region(bbox, same_page, caption_id)
    if _is_full_page_region({"bbox": widened}):
        return None, None, "。声明范围接近整页，混入正文风险高，未按声明区域兜底"

    # 原生图和二次定位图已在遍历前确定，后出现的成功图位也优先于当前兜底图。
    for other in same_page:
        if other is block or other.get("type") not in {"picture", "chemical_structure"}:
            continue
        native = native_figures.get(other["id"], {})
        if native.get("data"):
            occupied = native["bbox"]
        elif other.get("asset_id"):
            occupied = other["bbox"]
        else:
            continue
        if figure_regions_conflict(widened, occupied):
            return None, None, f"。裁剪范围与同页插图 {other['id']} 重叠，未重复出图"
    try:
        return await render_pdf_region_async(file_path, block["page"], widened), widened, ""
    except Exception as exc:  # noqa: BLE001
        return None, None, f"。按声明区域兜底裁剪失败（{type(exc).__name__}）"


def _widened_declared_region(seed: list[float], page_blocks: list[dict], caption_id: str | None) -> list[float]:
    """按图注补全图例和轴标签，正文与图注只限制外扩，不裁掉原声明框。"""
    x0, y0, x1, y1 = seed
    obstacle_types = {"text", "title", "table", "formula", "page_header", "page_footer", "caption"}
    obstacles = []
    caption = None
    nearest_gap = 0.12
    for candidate in page_blocks:
        kind, box = candidate.get("type"), candidate.get("bbox")
        if kind not in obstacle_types or not _finite_area_bbox(box):
            continue
        obstacles.append((box, 0.002 if kind == "caption" else 0.005))
        if kind != "caption" or (caption_id and candidate.get("id") != caption_id):
            continue
        overlap = min(x1, box[2]) - max(x0, box[0])
        gap = max(box[1] - y1, y0 - box[3])
        if overlap >= 0.3 * (x1 - x0) and 0 <= gap <= nearest_gap:
            caption, nearest_gap = box, gap

    # 障碍相对原图定位，避免跨栏图注把正文包进目标框。已贴住或压住原框的边不再外扩。
    left, right = x0, x1
    if caption:
        left, right = min(left, caption[0]), max(right, caption[2])
    left, right = max(0.0, left - 0.03), min(1.0, right + 0.03)
    for (bx0, by0, bx1, by1), margin in obstacles:
        if by1 <= y0 or by0 >= y1:
            continue
        if bx0 < x0:
            left = max(left, bx1 + margin)
        if bx1 > x1:
            right = min(right, bx0 - margin)
    left, right = min(x0, left), max(x1, right)

    # 上下障碍只需与最终横向范围相交，紧贴的图注也能截停默认外扩。
    top = max(0.0, y0 - 0.005)
    bottom = min(1.0, y1 + (0.015 if caption and caption[1] >= y1 else 0.005))
    for (bx0, by0, bx1, by1), margin in obstacles:
        if bx1 <= left or bx0 >= right:
            continue
        if by0 < y0:
            top = max(top, by1 + margin)
        if by1 > y1:
            bottom = min(bottom, by0 - margin)
    return [round(value, 6) for value in (left, min(y0, top), right, max(y1, bottom))]


def _finite_area_bbox(bbox) -> bool:
    """声明框必须为四个有限数值且具正面积，才允许据此兜底裁剪。"""
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return False
    if not all(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        for value in bbox
    ):
        return False
    return bbox[2] > bbox[0] and bbox[3] > bbox[1]


async def schedule_figure_analysis(result, params: dict, control=None) -> None:
    """enrich 与原生补充共用的插图分析入口：延迟任务标记 pending，否则立即执行。"""
    from yuxi.services.pdf_figure_analysis_service import analyze_document_figures

    model_spec = str(params.get("image_analysis_model") or "").strip()
    if params.get("_defer_figure_analysis") and model_spec and result.figures:
        for figure in result.figures:
            figure.update(analysis_status="pending", analysis="", model=model_spec)
        # 图片数随阶段落盘：等待开始和进行中时用量视图据此显示“N 张图片未完成”。
        result.metadata["figure_analysis"] = {
            "status": "pending", "model": model_spec, "total": len(result.figures), "completed": 0,
        }
        return
    await analyze_document_figures(result, params, control)


async def supplement_native_figures(result, file_path: str, params: dict, control=None) -> None:
    """为无版面结构的普通 OCR 引擎按原生区域补充插图；失败降级不吞正文。

    渲染、图注与 defer 语义与禁用OCR 一致；提取异常显式写 failed 并回滚
    半成品，不伪装成 not_requested，也不让已就绪的正文解析回归失败。
    """
    from yuxi.knowledge.parser.pdf_native import read_native_blocks, read_native_image_regions, render_pdf_region_async
    from yuxi.utils.logging_config import logger

    stage = result.metadata.setdefault("figure_analysis", {})
    try:
        regions = await asyncio.to_thread(read_native_image_regions, file_path, diagnostics=result.diagnostics)
        native = await asyncio.to_thread(read_native_blocks, file_path)
        captions = [
            {"page": item["page"], "bbox": item["bbox"], "content": item["content"], "type": "caption"}
            for item in native
            if re.match(r"^Figure\s*\d+\.", str(item.get("content", "")).strip())
        ]
        for item in regions:
            if control:
                await control.check_cancelled()
            if _is_full_page_region(item):
                result.diagnostics.append({"kind": "native_full_page_image_skipped", "page": item["page"]})
                continue
            bbox = item["bbox"]
            data = await render_pdf_region_async(file_path, item["page"], bbox)
            data, mime = await asyncio.to_thread(normalize_document_image, data)
            figure_id = str(item["id"])
            asset_id = f"{figure_id}_source"
            result.assets[asset_id] = {
                "data": data, "mime": mime, "page": item["page"], "bbox": bbox, "role": "picture",
            }
            result.figures.append({
                "id": figure_id, "page": item["page"], "bbox": bbox, "type": "picture",
                "asset_id": asset_id, "asset_ids": [asset_id], "image_url": f"asset://{asset_id}",
                "caption": _nearby_caption(captions, {"page": item["page"], "bbox": bbox}),
                "analysis": "", "analysis_status": "not_requested",
            })
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        result.figures = []
        result.assets = {}
        stage.update(
            status="failed",
            model=str(params.get("image_analysis_model") or "").strip(),
            reason=f"native_figure_extract_failed:{type(exc).__name__}",
            total=0,
            completed=0,
        )
        result.diagnostics.append({"kind": "native_figure_extract_failed", "reason": type(exc).__name__})
        logger.warning(f"[pdf_figures] native supplement degraded file={file_path} error={type(exc).__name__}")
        return
    await schedule_figure_analysis(result, params, control)


def _native_reading_order(blocks: list[dict]) -> list[dict]:
    """用跨栏块分隔页面，再在每个区域先左栏后右栏。"""
    ordered = []
    for page in sorted({block["page"] for block in blocks}):
        current = [block for block in blocks if block["page"] == page]
        valid = [block for block in current if block.get("bbox")]
        anchors = sorted([block for block in valid if block["bbox"][2] - block["bbox"][0] >= 0.62], key=lambda block: block["bbox"][1])
        remaining = [block for block in current if block not in anchors]
        for anchor in anchors:
            before = [block for block in remaining if block.get("bbox") and block["bbox"][3] <= anchor["bbox"][1] + 0.003]
            ordered.extend(_columns(before))
            remaining = [block for block in remaining if block not in before]
            ordered.append(anchor)
        ordered.extend(_columns(remaining))
    for index, block in enumerate(ordered):
        block["order"] = index
    return ordered


def _columns(blocks: list[dict]) -> list[dict]:
    """只在线性页区域内应用两栏次序。"""
    return sorted(blocks, key=lambda block: (
        0 if not block.get("bbox") or (block["bbox"][0] + block["bbox"][2]) / 2 < 0.5 else 1,
        (block.get("bbox") or [0, 0])[1], (block.get("bbox") or [0])[0],
    ))


def _nearby_caption(blocks: list[dict], image: dict) -> str:
    """图注仅作附属上下文，正文仍由自己的块渲染一次。

    题注既可能在目标下方，也可能紧贴上方（表格题注常在表格之上），
    两条几何带都匹配，取距离最近的一条。
    """
    box = image.get("bbox")
    if not box:
        return ""
    candidates = []
    for item in blocks:
        if item.get("type") != "caption" or item["page"] != image["page"] or not item.get("bbox"):
            continue
        for gap in (item["bbox"][1] - box[3], box[1] - item["bbox"][3]):
            if -0.015 <= gap <= 0.12:
                candidates.append((abs(gap), item))
                break
    if not candidates:
        return ""
    return min(candidates, key=lambda pair: pair[0])[1]["content"]


async def _read_service_image(reference: str, base_url: str) -> tuple[bytes, str]:
    """仅下载管理员配置服务同源的图片，不跟随跳转或转发密钥。"""
    import httpx

    target = urljoin(base_url.rstrip("/") + "/", reference)
    origin, parsed = urlsplit(base_url), urlsplit(target)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or (parsed.scheme, parsed.hostname, parsed.port) != (origin.scheme, origin.hostname, origin.port):
        raise ValueError("图片不属于已配置解析服务")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        async with client.stream("GET", target) as response:
            response.raise_for_status()
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > 24 * 1024 * 1024:
                    raise ValueError("原图资源超过大小上限")
                chunks.append(chunk)
    return normalize_document_image(b"".join(chunks))


def normalize_document_image(data: bytes) -> tuple[bytes, str]:
    """验证尺寸并无损保存解码像素，统一成可携带PNG。"""
    from PIL import Image

    if not data or len(data) > 32 * 1024 * 1024:
        raise ValueError("解析图片为空或过大")
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 40_000_000:
            raise ValueError("解析图片像素数过大")
        image.load()
        with image.convert("RGBA" if "A" in image.getbands() else "RGB") as decoded:
            output = io.BytesIO()
            decoded.save(output, format="PNG")
            return output.getvalue(), "image/png"
