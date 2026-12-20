"""模型用量的归一化、逐次记账与环节记录投影，以及图谱用量汇总、归档条目和向量状态判定；只依赖标准库、时间工具与日志。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime

from yuxi.utils import logger
from yuxi.utils.datetime_utils import utc_isoformat, utc_now

# 记录时间缺失或无法解析时的排序基准，保证取最值的比较总有定义。
_MIN_TIME = datetime.min.replace(tzinfo=UTC)

TOKEN_KEYS = ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens", "provider_cached_input_tokens")
COUNT_KEYS = (
    "calls",
    "responses",
    "failed_requests",
    "truncated_responses",
    "rejected_responses",
    "cache_hits",
    "unknown_usage_requests",
    "raw_usage_responses",
    "normalized_usage_responses",
    "total_mismatch_responses",
)
STAGE_STATUSES = frozenset(
    {
        "completed",
        "incomplete",
        "failed",
        "cancelled",
        "running",
        "pending",
        "not_requested",
        "not_applicable",
        # 只用于历史里的占位记录：处理于用量统计上线之前，没有任何用量记录。
        "not_recorded",
    }
)
# 这两类供应商的适配层不产出原始用量，只能读归一化值。
NORMALIZED_ONLY_PROVIDERS = frozenset({"anthropic", "gemini"})
_LIMIT_STOP_REASONS = frozenset(
    {"length", "max_tokens", "max_output_tokens", "max_completion_tokens", "token_limit", "model_length"}
)
_ITEMS_UNITS = ("页", "张图片", "块")
_MODEL_SPEC = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")
_TIME_KEYS = ("started_at", "finished_at", "recorded_at")
_ITEM_COUNT_KEYS = ("items_total", "items_done", "batch_size", "retried_items")
# 视觉链路三次校对的分组名与环节键。
REVIEW_GROUPS = (("page", "recognition_page_review"), ("seam", "recognition_seam"), ("final", "recognition_final"))


def is_count(value) -> bool:
    """非负整数才是合法计数，布尔值不算。"""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def response_truncated(response) -> bool:
    """根据供应商的停止原因识别达到输出上限的响应。"""
    return any(
        isinstance(value, str) and value.lower().rsplit(".", 1)[-1] in _LIMIT_STOP_REASONS
        for value in (getattr(response, "finish_reason", None), getattr(response, "stop_reason", None))
    )


def normalize_usage(response, *, provider_type: str | None = None) -> dict:
    """归一单次响应的用量：每类供应商只认自己的来源，缺失保持未知，零值按未知，合计由输入加输出推导。"""
    result = dict.fromkeys(TOKEN_KEYS)
    result.update(status="unknown", source="none", total_mismatch=False)
    standard = getattr(response, "usage_metadata", None)
    legacy = getattr(response, "token_usage", None)
    if provider_type in NORMALIZED_ONLY_PROVIDERS:
        # 这两类供应商的适配层不产出原始用量，只能读归一化值。
        source = standard if isinstance(standard, dict) and standard else None
        result["source"] = "usage_metadata"
        names = {"input_tokens": "input_tokens", "output_tokens": "output_tokens", "total_tokens": "total_tokens"}
        input_details, cached = "input_token_details", "cache_read"
        output_details, reasoning = "output_token_details", "reasoning"
    else:
        # OpenAI 兼容供应商只认回应里的原始 usage，不回退到适配层的归一化值：缺失字段被补成 0 后无法分辨。
        source = legacy if isinstance(legacy, dict) and legacy else None
        result["source"] = "provider_raw"
        names = {"input_tokens": "prompt_tokens", "output_tokens": "completion_tokens", "total_tokens": "total_tokens"}
        input_details, cached = "prompt_tokens_details", "cached_tokens"
        output_details, reasoning = "completion_tokens_details", "reasoning_tokens"
    if source is None:
        result["source"] = "none"
        return result
    values = {key: source.get(name) for key, name in names.items()}
    details = source.get(output_details)
    values["reasoning_tokens"] = details.get(reasoning) if isinstance(details, dict) else None
    details = source.get(input_details)
    values["provider_cached_input_tokens"] = details.get(cached) if isinstance(details, dict) else None
    if any(value is not None and not is_count(value) for value in values.values()):
        result.update(status="inconsistent", source="none")
        return result
    # 适配层会把缺失补成 0，输入或输出为 0 时无法区分，按未知处理。
    if values["input_tokens"] == 0:
        values["input_tokens"] = None
    if values["output_tokens"] == 0:
        values["output_tokens"] = None
    if provider_type == "gemini":
        values["provider_cached_input_tokens"] = None
    if values["input_tokens"] is not None and values["output_tokens"] is not None:
        total = values["input_tokens"] + values["output_tokens"]
        result["total_mismatch"] = values["total_tokens"] is not None and values["total_tokens"] != total
        values["total_tokens"] = total
    else:
        values["total_tokens"] = None
    if values["reasoning_tokens"] is not None and (
        values["output_tokens"] is None or values["reasoning_tokens"] > values["output_tokens"]
    ):
        values["reasoning_tokens"] = None
    if values["provider_cached_input_tokens"] is not None and (
        values["input_tokens"] is None or values["provider_cached_input_tokens"] > values["input_tokens"]
    ):
        values["provider_cached_input_tokens"] = None
    result.update(values)
    known = values["input_tokens"] is not None, values["output_tokens"] is not None
    result["status"] = "reported" if all(known) else "partial" if any(known) else "unknown"
    return result


class UsageAccount:
    """按请求累计用量与结局；某个 token 字段只要有一次响应给出数值，就返回已知部分之和，一次都没有才为空。"""

    def __init__(self, *, output_applicable: bool = True):
        self.output_applicable = output_applicable
        for key in COUNT_KEYS:
            setattr(self, key, 0)
        self.call_seconds = self.queue_seconds = 0.0
        self.started_at = None
        # 最近一次收到响应或确认失败的时刻；解析发布时据此写环节的真实结束时间，不再用发布时刻代替。
        self.last_activity_at = None
        # 最近一次响应是否被截断，供调用方决定协议失败是否还应计为未通过校验。
        self.last_response_truncated = False
        self._sums = dict.fromkeys(TOKEN_KEYS, 0)
        # 至少有一次响应给出数值的字段。未取得用量的请求只让合计成为下限，不抹掉已经知道的部分。
        self._known: set[str] = set()

    def _start(self) -> None:
        if self.started_at is None:
            self.started_at = utc_isoformat(utc_now())

    def record_call(self) -> None:
        """一次请求进入发送段时调用，同时记下环节的开始时间。"""
        self._start()
        self.calls += 1

    def record_response(self, usage, *, truncated: bool = False, queue_seconds: float = 0.0) -> None:
        """记录一次收到响应的请求；usage 是 normalize_usage 的结果，没有用量对象时传 None。"""
        self._start()
        self.last_activity_at = utc_isoformat(utc_now())
        self.responses += 1
        self.truncated_responses += int(bool(truncated))
        self.last_response_truncated = bool(truncated)
        self.queue_seconds += queue_seconds
        usage = usage if isinstance(usage, dict) else {}
        if usage.get("status") != "reported":
            self.unknown_usage_requests += 1
        if usage.get("source") == "provider_raw":
            self.raw_usage_responses += 1
        elif usage.get("source") == "usage_metadata":
            self.normalized_usage_responses += 1
        self.total_mismatch_responses += int(bool(usage.get("total_mismatch")))
        for key in TOKEN_KEYS:
            value = usage.get(key)
            if value is not None:
                self._known.add(key)
                self._sums[key] += value

    def record_failure(self, *, queue_seconds: float = 0.0) -> None:
        """记录一次没有取得可解析响应的请求，用量按未知计。"""
        self._start()
        self.last_activity_at = utc_isoformat(utc_now())
        self.failed_requests += 1
        self.unknown_usage_requests += 1
        self.queue_seconds += queue_seconds

    def record_rejection(self) -> None:
        """把一次已记录的响应改记为未通过调用方校验。"""
        self.rejected_responses += 1

    def record_cache_hit(self) -> None:
        """本地结果复用没有发出请求，只计缓存命中。"""
        self.cache_hits += 1

    def add_call_seconds(self, seconds: float) -> None:
        self.call_seconds += max(float(seconds), 0.0)

    def record_llm_response(self, response, *, provider_type: str | None, queue_seconds: float = 0.0) -> dict:
        """读取适配层响应的用量并记为一次响应，返回归一化结果；请求计数由调用方先行记录。"""
        usage = normalize_usage(response, provider_type=provider_type)
        self.record_response(usage, truncated=response_truncated(response), queue_seconds=queue_seconds)
        return usage

    def record_embedding_response(self, usage, *, queue_seconds: float = 0.0) -> None:
        """向量化响应只回报输入；没有用量对象或数值不合法时整次按未知。"""
        value = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        if value is None and isinstance(usage, dict):
            value = usage.get("input_tokens")
        known = is_count(value) and value > 0
        self.record_response(
            {
                "status": "reported" if known else "unknown",
                "source": "provider_raw" if isinstance(usage, dict) else "none",
                "input_tokens": value if known else None,
                "output_tokens": None,
                "total_tokens": value if known else None,
                "reasoning_tokens": None,
                "provider_cached_input_tokens": None,
            },
            queue_seconds=queue_seconds,
        )

    def tokens(self) -> dict:
        """已知部分之和；没有收到响应、或该字段在任何响应里都没有数值时为空。向量模型没有输出 token。"""
        if not self.responses:
            return dict.fromkeys(TOKEN_KEYS)
        return {
            key: None
            if key not in self._known or (key == "output_tokens" and not self.output_applicable)
            else self._sums[key]
            for key in TOKEN_KEYS
        }

    def snapshot(self) -> dict:
        """返回当前计数与逐字段 token，可直接投影为环节记录。"""
        return {key: getattr(self, key) for key in COUNT_KEYS} | {
            "call_seconds": self.call_seconds,
            "queue_seconds": self.queue_seconds,
            "started_at": self.started_at,
            "last_activity_at": self.last_activity_at,
            **self.tokens(),
        }

    @classmethod
    def restore(cls, record, *, output_applicable: bool = True) -> UsageAccount | None:
        """从库内环节记录恢复累计值，记录不合法时返回 None。"""
        valid = coerce_stage_record(record)
        if valid is None or valid["kind"] != "model":
            return None
        account = cls(output_applicable=valid["output_applicable"])
        for key in COUNT_KEYS:
            setattr(account, key, valid[key])
        account.call_seconds, account.queue_seconds, account.started_at = (
            valid["call_seconds"],
            valid["queue_seconds"],
            valid["started_at"],
        )
        restored_at = record.get("last_activity_at")
        account.last_activity_at = restored_at if isinstance(restored_at, str) and restored_at else None
        if valid["responses"]:
            for key, name in _TOKEN_FIELDS.items():
                value = valid[name]
                if value is not None:
                    account._known.add(key)
                    account._sums[key] = value
            if {"input_tokens", "output_tokens"} <= account._known:
                account._sums["total_tokens"] = account._sums["input_tokens"] + account._sums["output_tokens"]
        return account


def chunk_usage_record(account: UsageAccount, model=None) -> dict:
    """块级用量沿用环节记录的形状，读取与恢复累计值时走同一套校验；带上实际使用的模型标识。"""
    snapshot = account.snapshot()
    return stage_record(snapshot, snapshot, status="completed", output_applicable=account.output_applicable, model=model)


# 内部 token 键与环节记录里对外字段名的对应。
_TOKEN_FIELDS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "reasoning_tokens": "reasoning_tokens",
    "provider_cached_input_tokens": "cached_input_tokens",
}


def coerce_stage_record(value) -> dict | None:
    """校验库内环节记录并补上派生字段；形状或请求结局不变量不合法时返回 None。"""
    status = value.get("status") if isinstance(value, dict) else None
    # 状态不是字符串（例如数组或对象）时不能拿去做集合查找，直接按不合法处理。
    if not isinstance(status, str) or status not in STAGE_STATUSES:
        return None
    record = {"kind": value.get("kind"), "status": status}
    for key in _TIME_KEYS:
        record[key] = value.get(key) if isinstance(value.get(key), str) else None
    if value.get("kind") == "non_model":
        for key in ("elapsed_ms", "pages"):
            record[key] = value.get(key) if is_count(value.get(key)) else None
        # OCR 识别记录携带引擎标识与显示名；其他 non_model 记录没有这两个键，置空即可。
        for key in ("engine", "engine_name"):
            record[key] = _text(value.get(key))
        return record
    if value.get("kind") != "model":
        return None
    for key in COUNT_KEYS:
        if not is_count(value.get(key)):
            return None
        record[key] = value[key]
    if record["calls"] != record["responses"] + record["failed_requests"]:
        return None
    record["returned"] = record["responses"] - record["truncated_responses"] - record["rejected_responses"]
    if record["returned"] < 0:
        return None
    record["output_applicable"] = value.get("output_applicable") is not False
    for name in _TOKEN_FIELDS.values():
        item = value.get(name)
        record[name] = item if is_count(item) else None
    if not record["output_applicable"]:
        record["output_tokens"] = record["reasoning_tokens"] = None
    for key in ("call_seconds", "queue_seconds"):
        item = value.get(key)
        record[key] = (
            float(item) if isinstance(item, (int, float)) and not isinstance(item, bool) and item >= 0 else 0.0
        )
    for key in ("scope_id", "model", "items_unit"):
        record[key] = value.get(key) if isinstance(value.get(key), str) and value.get(key) else None
    for key in _ITEM_COUNT_KEYS:
        record[key] = value.get(key) if is_count(value.get(key)) else None
    # 上线前抽取、没有用量的分块数：只在按文件聚合的图谱抽取记录里出现，转入历史后仍要让合计保持下限。
    record["unrecorded_chunks"] = (
        value.get("unrecorded_chunks") if is_count(value.get("unrecorded_chunks")) else None
    )
    return record


def stage_record(
    counters,
    tokens,
    *,
    status,
    scope_id=None,
    model=None,
    output_applicable=True,
    started_at=None,
    finished_at=None,
    now=None,
    items_total=None,
    items_done=None,
    items_unit=None,
    batch_size=None,
    retried_items=None,
) -> dict:
    """把计数与 token 严格投影为模型环节记录；非法取值降为空，状态必须是已定义的取值。"""
    if status not in STAGE_STATUSES:
        raise ValueError(f"未定义的环节状态: {status}")
    now = now or utc_isoformat(utc_now())
    record = {"kind": "model", "status": status, "scope_id": _text(scope_id), "model": _model(model)}
    for key in COUNT_KEYS:
        record[key] = counters.get(key) if is_count(counters.get(key)) else 0
    tokens = tokens if isinstance(tokens, dict) else {}
    for key, name in _TOKEN_FIELDS.items():
        value = tokens.get(key)
        record[name] = value if is_count(value) else None
    record["output_applicable"] = bool(output_applicable)
    if not output_applicable:
        record["output_tokens"] = record["reasoning_tokens"] = None
    for key in ("call_seconds", "queue_seconds"):
        value = counters.get(key)
        record[key] = (
            round(float(value), 2)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
            else 0.0
        )
    record.update(
        started_at=_text(counters.get("started_at") or started_at),
        finished_at=_text(finished_at),
        recorded_at=now,
        items_total=items_total if is_count(items_total) else None,
        items_done=items_done if is_count(items_done) else None,
        items_unit=items_unit if items_unit in _ITEMS_UNITS else None,
        batch_size=batch_size if is_count(batch_size) else None,
        retried_items=retried_items if is_count(retried_items) else None,
    )
    return record


def account_record(account, **keyword) -> dict:
    """由记账对象得到环节记录；进行中的记录没有结束时间。"""
    snapshot = account.snapshot()
    return stage_record(snapshot, snapshot, output_applicable=account.output_applicable, **keyword)


def stats_record(stats, **keyword) -> dict:
    """由执行器的 stats() 得到环节记录。"""
    stats = stats if isinstance(stats, dict) else {}
    return stage_record(stats, stats.get("known_tokens"), **keyword)


def non_model_record(*, status, elapsed_ms=None, pages=None, started_at=None, finished_at=None, now=None) -> dict:
    """不调用大模型的环节只记录耗时与页数。"""
    if status not in STAGE_STATUSES:
        raise ValueError(f"未定义的环节状态: {status}")
    return {
        "kind": "non_model",
        "status": status,
        "elapsed_ms": elapsed_ms if is_count(elapsed_ms) else None,
        "pages": pages if is_count(pages) else None,
        "started_at": _text(started_at),
        "finished_at": _text(finished_at),
        "recorded_at": now or utc_isoformat(utc_now()),
    }


def recognition_record(stage, *, scope_id=None, now=None, finished_at=None) -> dict | None:
    """由识别阶段的逐次尝试记录汇总；记录畸形或缺少结局标记时返回 None，由调用方记为无法读取。"""
    if not isinstance(stage, dict):
        return None
    pages = stage.get("pages", [])
    if not isinstance(pages, list) or not all(isinstance(page, dict) for page in pages):
        return None
    attempts = []
    for page in pages:
        items = page.get("attempts", [])
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            return None
        attempts.extend(items)
    if any(
        not isinstance(item.get("response_received"), bool) or not isinstance(item.get("truncated"), bool)
        for item in attempts
    ):
        return None
    total_pages = stage.get("total_pages")
    account = UsageAccount()
    account.calls = len(attempts)
    account.cache_hits = sum((page.get("reused") is True) + (page.get("location_reused") is True) for page in pages)
    for item in attempts:
        usage = _recognition_usage(item.get("usage"))
        if not item["response_received"]:
            account.record_failure(queue_seconds=item.get("queue_seconds") or 0.0)
        else:
            account.rejected_responses += int(item.get("status") == "failed" and not item["truncated"])
            account.record_response(usage, truncated=item["truncated"], queue_seconds=item.get("queue_seconds") or 0.0)
        account.add_call_seconds(item.get("call_seconds") or 0.0)
    starts = [item["started_at"] for item in attempts if isinstance(item.get("started_at"), str)]
    account.started_at = min(starts) if starts else None
    # 结束时间取各次尝试真实收尾的最晚时刻；旧数据没有该值时退回调用方给定的时间。
    ends = [item["finished_at"] for item in attempts if isinstance(item.get("finished_at"), str)]
    snapshot = account.snapshot()
    return stage_record(
        snapshot,
        snapshot,
        status="completed",
        scope_id=scope_id,
        model=stage.get("model"),
        now=now,
        started_at=account.started_at,
        finished_at=latest_time(ends) or finished_at,
        items_total=total_pages,
        retried_items=sum(
            sum(item.get("purpose") != "figure_location" for item in page.get("attempts", [])) > 1
            for page in pages
        ),
    )


def _recognition_usage(usage) -> dict:
    """识别记录的用量键避开了凭据过滤关键字，这里换回归一化后的键名。"""
    usage = usage if isinstance(usage, dict) else {}
    known = [key for key in ("input", "output") if is_count(usage.get(key))]
    return {
        "status": "reported" if len(known) == 2 else "partial" if known else "unknown",
        "source": "none",
        "input_tokens": usage.get("input") if is_count(usage.get("input")) else None,
        "output_tokens": usage.get("output") if is_count(usage.get("output")) else None,
        "total_tokens": usage.get("total") if is_count(usage.get("total")) else None,
        "reasoning_tokens": usage.get("reasoning") if is_count(usage.get("reasoning")) else None,
        "provider_cached_input_tokens": usage.get("cached_input") if is_count(usage.get("cached_input")) else None,
    }


# 元数据畸形时写入的占位记录：读取方校验不通过，把该环节判为无法读取，而不是整份用量丢失。
INVALID_RECORD = {"kind": "model", "status": "invalid"}
INVALID_NON_MODEL_RECORD = {"kind": "non_model", "status": "invalid"}


def _isolated(build, fallback: dict, stage: str, attempt_id: str):
    """各环节的构造互不影响：解析产物里某一环节的数据畸形时，只有该环节记为无法读取。

    构造返回 None 表示该环节不适用（例如 OCR 链路没有视觉识别），不是失败。
    降级必须可观察：记下解析版本、环节名与异常类型，否则库里只留下一条占位记录，
    并发解析多份文档时查不到是哪一份的哪一步坏了。
    """
    try:
        return build()
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError) as exc:
        logger.warning(f"[model_usage] attempt_id={attempt_id} stage={stage} usage_record_invalid error={type(exc).__name__}")
        return fallback


def _ocr_engine_display_name(engine_id: str) -> str:
    """OCR 引擎的界面显示名；未知或历史标识缺失时回退到标识本身。"""
    if not engine_id:
        return ""
    try:
        from yuxi.knowledge.parser.capabilities import get_parser_capability

        return get_parser_capability(engine_id).display_name
    except ValueError:
        return engine_id


def build_parse_usage(metadata, snapshot, *, attempt_id) -> dict:
    """解析发布时由元数据与执行器快照得到用量信封。

    snapshot 是发布前文件行上的用量，只用来带出不该随版本消失的部分：未发布的解析尝试，
    以及旧版本的入库记录（随分块一起失效，转入历史）和图谱历史（删除分块时已经归档写入）。
    """
    now = utc_isoformat(utc_now())
    metadata = metadata if isinstance(metadata, dict) else {}
    snapshot = snapshot if isinstance(snapshot, dict) else {}

    def ocr_engine():
        # 各引擎解析统一写入 ocr_engine 块；旧 OXR 附属产物回退到上游 oxr 块。
        stats = metadata.get("ocr_engine")
        if isinstance(stats, dict):
            record = non_model_record(
                status="completed",
                elapsed_ms=stats.get("elapsed_ms"),
                pages=stats.get("pages"),
                started_at=stats.get("started_at"),
                finished_at=stats.get("finished_at"),
                now=now,
            )
            engine_id = str(stats.get("engine") or "")
        else:
            oxr = metadata.get("oxr")
            if not isinstance(oxr, dict):
                return None
            record = non_model_record(
                status="completed",
                elapsed_ms=oxr.get("processing_time_ms"),
                pages=oxr.get("page_num"),
                started_at=oxr.get("started_at"),
                finished_at=oxr.get("finished_at"),
                now=now,
            )
            engine_id = "oxr_ocr"
        record["engine"] = engine_id
        record["engine_name"] = _ocr_engine_display_name(engine_id)
        return record

    def ocr_review():
        repair = metadata.get("pdf_repair")
        execution = repair.get("execution") if isinstance(repair, dict) else None
        if not isinstance(execution, dict):
            return None
        review_model = str(metadata.get("review_model") or "")
        targets = repair.get("target_counts") if isinstance(repair.get("target_counts"), dict) else {}
        # 与校对服务判定“复核未完成”的口径一致：技术失败、待处理、进行中的条目都算。
        technical = sum(
            targets.get(key) if is_count(targets.get(key)) else 0 for key in ("technical_failed", "pending", "running")
        )
        calls = execution.get("calls") or 0
        status = (
            "not_requested"
            if not review_model
            else "failed"
            if technical and not calls
            else "incomplete"
            if technical
            else "completed"
        )
        return stats_record(
            execution, status=status, scope_id=attempt_id, model=review_model,
            finished_at=execution.get("last_activity_at") or now, now=now,
        )

    def model_recognition():
        recognition = metadata.get("model_recognition")
        if not isinstance(recognition, dict):
            return None
        return recognition_record(recognition, scope_id=attempt_id, now=now, finished_at=now) or INVALID_RECORD

    def review_stages():
        review = metadata.get("recognition_review")
        if not isinstance(review, dict):
            return {}
        execution = review.get("execution") if isinstance(review.get("execution"), dict) else {}
        raw_checks = review.get("failed_checks")
        checks = [item for item in raw_checks if isinstance(item, str)] if isinstance(raw_checks, list) else []
        model = str(review.get("model") or "")
        recognition = metadata.get("model_recognition")
        total_pages = recognition.get("total_pages") if isinstance(recognition, dict) else None
        groups = execution.get("groups") if isinstance(execution.get("groups"), dict) else {}
        records = {}
        for group, key in REVIEW_GROUPS:
            own = any(item.startswith(f"{group}-") for item in checks)
            stats = groups.get(group) if isinstance(groups.get(group), dict) else {}
            status = (
                "not_requested"
                if not model
                else "failed"
                if "setup" in checks
                else "incomplete"
                if own
                else "completed"
            )
            records[key] = stats_record(
                stats,
                status=status,
                scope_id=attempt_id,
                model=model,
                finished_at=None if status in {"pending", "not_requested", "not_applicable"} else (stats.get("last_activity_at") or now),
                now=now,
                items_total=(total_pages - 1 if is_count(total_pages) else None) if group == "seam" else total_pages,
            )
        return records

    def figure_analysis():
        figure = metadata.get("figure_analysis")
        figure = figure if isinstance(figure, dict) else {}
        execution = figure.get("execution") if isinstance(figure.get("execution"), dict) else {}
        stored = figure.get("status")
        status = {
            "pending": "pending",
            "not_requested": "not_requested",
            "completed": "completed",
            "incomplete": "incomplete",
            "failed": "failed",
            "cancelled": "cancelled",
        }.get(stored if isinstance(stored, str) else None, "not_applicable")
        total = figure.get("total") if is_count(figure.get("total")) else None
        return stats_record(
            execution,
            status=status,
            scope_id=attempt_id,
            model=str(figure.get("model") or ""),
            finished_at=None if status in {"pending", "not_requested", "not_applicable"} else (execution.get("last_activity_at") or now),
            now=now,
            items_total=total,
            items_done=figure.get("completed"),
            items_unit="张图片" if total is not None else None,
        )

    records = {
        "ocr_engine": _isolated(ocr_engine, INVALID_NON_MODEL_RECORD, "ocr_engine", attempt_id),
        "ocr_review": _isolated(ocr_review, INVALID_RECORD, "ocr_review", attempt_id),
        "model_recognition": _isolated(model_recognition, INVALID_RECORD, "model_recognition", attempt_id),
        "figure_analysis": _isolated(figure_analysis, INVALID_RECORD, "figure_analysis", attempt_id),
    }
    # 三个校对环节共用一份元数据：畸形时一起记为无法读取，日志里写明是校对元数据。
    reviews = _isolated(review_stages, None, "recognition_review", attempt_id)
    if reviews is None:
        records.update({key: INVALID_RECORD for key, _ in REVIEW_GROUPS})
    else:
        records.update({key: reviews[key] for _, key in REVIEW_GROUPS if key in reviews})
    usage = {"schema_version": 1, "parse_attempt_id": attempt_id}
    usage.update({key: record for key, record in records.items() if record is not None})
    if snapshot.get("parse_history"):
        usage["parse_history"] = snapshot["parse_history"]
    if snapshot.get("last_unpublished_parse"):
        usage["last_unpublished_parse"] = snapshot["last_unpublished_parse"]
    history = superseded_index_history(snapshot)
    if history:
        usage["index_history"] = history
    graph_history = snapshot.get("graph_history")
    if isinstance(graph_history, list) and graph_history:
        usage["graph_history"] = graph_history
    return usage


def superseded_parse_history(usage) -> list[dict]:
    """未发布的尝试被后一次失败替代时，保留真实发出过请求的环节。"""
    usage = usage if isinstance(usage, dict) else {}
    history = usage.get("parse_history") if isinstance(usage.get("parse_history"), list) else []
    previous = usage.get("last_unpublished_parse")
    stages = previous.get("stages") if isinstance(previous, dict) else None
    return [*history, stages] if isinstance(stages, dict) and stages else history


def unpublished_parse(snapshot, *, attempt_id, status, reason, started_at=None, ended_at=None) -> dict:
    """失败或取消的解析尝试：只列出真正发出过请求的环节，没有任何请求时环节列表为空。"""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    records = {}
    for key, item in snapshot.items():
        stats = item.get("stats") if isinstance(item, dict) else None
        calls = stats.get("calls") if isinstance(stats, dict) else None
        if is_count(calls) and calls:
            records[key] = stats_record(
                stats, status=status, scope_id=attempt_id, model=item.get("model"), finished_at=ended_at, now=ended_at
            )
    starts = [record["started_at"] for record in records.values() if record["started_at"]]
    # 失败原因来自异常文本，正常总是字符串；不是字符串时转成文本再截断。
    text = reason if isinstance(reason, str) else "" if reason is None else str(reason)
    return {
        "attempt_id": attempt_id,
        "status": status,
        "started_at": started_at or (min(starts) if starts else None),
        "ended_at": ended_at,
        "reason": text[:400] or None,
        "stages": records,
    }


def summarize_totals(stages: list[dict], *, extra: Sequence[dict] = ()) -> dict:
    """对可见环节求和并给出两个下限标记；未记录、中断或无法读取的环节使合计成为下限。

    extra 是当前版本之外有记录的尝试（历次入库、失败的结构化、未发布的解析）：参与求和与下限判定，
    按环节点名的说明列表仍只列当前版本，此前的尝试里中断或无法读取的条数单独给出。
    """
    visible = [item for item in [*stages, *extra] if item.get("status") != "not_applicable"]
    models = [item for item in visible if item.get("kind") == "model"]

    def total(key):
        values = [item[key] for item in models if item.get(key) is not None]
        return sum(values) if values else None

    unknown = sum(item.get("unknown_usage_requests") or 0 for item in models)
    unrecorded = sum(item.get("unrecorded_chunks") or 0 for item in visible)
    incomplete = any(item.get("status") in {"interrupted", "unreadable", "not_recorded"} for item in visible)
    call_seconds = total("call_seconds")
    return {
        "calls": total("calls"),
        # 没有任何环节记录过耗时时为空，不写成 0。
        "call_seconds": round(call_seconds, 2) if call_seconds is not None else None,
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "tokens_is_lower_bound": unknown > 0 or unrecorded > 0 or incomplete,
        "calls_is_lower_bound": unrecorded > 0 or incomplete,
        "unknown_requests": unknown,
        "unrecorded_chunks": unrecorded,
        "unknown_stages": [
            item["key"] for item in stages
            if item.get("kind") == "model" and item.get("unknown_usage_requests")
        ],
        "interrupted_stages": [item["key"] for item in stages if item.get("status") in {"interrupted", "unreadable"}],
        "not_recorded_stages": [item["key"] for item in stages if item.get("status") == "not_recorded"],
        "not_run_stages": [item["key"] for item in stages if item.get("status") == "not_run"],
        "previous_interrupted": sum(
            1 for item in extra if item.get("status") in {"interrupted", "unreadable"}
        ),
        "previous_unknown_requests": sum(
            item.get("unknown_usage_requests") or 0 for item in extra if item.get("kind") == "model"
        ),
    }


def record_time(value) -> datetime | None:
    """解析库内记录的 ISO 时间；列里的时间对象统一到 UTC，解析不了时为空。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _time_pairs(values) -> list[tuple[datetime, str]]:
    """记录里的时间与原字符串；带与不带微秒的字符串不能直接按字面比较。"""
    pairs = [(record_time(value), value) for value in values if isinstance(value, str)]
    return [item for item in pairs if item[0] is not None]


def earliest_time(values) -> str | None:
    """取最早的时间字符串。"""
    pairs = _time_pairs(values)
    return min(pairs, key=lambda item: item[0])[1] if pairs else None


def latest_time(values) -> str | None:
    """取最晚的时间字符串。"""
    pairs = _time_pairs(values)
    return max(pairs, key=lambda item: item[0])[1] if pairs else None


def sum_records(records: list[dict]) -> dict:
    """把若干已通过校验的模型记录相加：计数、耗时与进度相加，开始取最早、结束与最近写入取最晚；
    token 字段取各记录已知部分之和，没有任何记录知道该字段时为空。"""
    summary = {key: sum(item[key] for item in records) for key in (*COUNT_KEYS, "returned")}
    for key in ("call_seconds", "queue_seconds"):
        summary[key] = round(sum(item[key] for item in records), 2)
    for key in _ITEM_COUNT_KEYS:
        values = [item[key] for item in records if item[key] is not None]
        summary[key] = sum(values) if values else None
    summary["output_applicable"] = all(item["output_applicable"] for item in records)
    for name in _TOKEN_FIELDS.values():
        values = [item[name] for item in records if item[name] is not None]
        summary[name] = sum(values) if values else None
    latest = latest_time(item["recorded_at"] for item in records)
    summary.update(
        kind="model",
        status="completed",
        scope_id=None,
        model=None,
        started_at=earliest_time(item["started_at"] for item in records),
        finished_at=latest,
        recorded_at=latest,
    )
    return summary


def accumulate_record(stored, batch) -> dict:
    """把一批用量累加到已有的累计记录上；已有记录不合法时从这一批重新开始，并留下日志。

    模型取这一批的。状态按各批的结局定：全部成功为完成，全部失败为失败，其余为未完成。
    后来重试成功不会改写它，是否已经追平由读取方按向量记录的实况判断。
    """
    records = [item for item in (coerce_stage_record(stored), coerce_stage_record(batch)) if item is not None]
    if not records:
        raise ValueError("累计用量里没有合法的环节记录")
    if stored is not None and len(records) < 2:
        logger.warning("[model_usage] stage=graph_vector stored_record_invalid error=accumulated_usage_reset")
    summary = sum_records(records)
    summary["model"] = records[-1]["model"]
    # 已有的“未完成”里含有成功过的批次，不能再和失败的批次一起归为失败。
    outcomes = {item["status"] for item in records}
    summary["status"] = (
        "completed" if outcomes == {"completed"} else "failed" if outcomes == {"failed"} else "incomplete"
    )
    return summary


def graph_usage_summary(chunks: list[dict]) -> dict:
    """按文件聚合各块行的图谱抽取用量（纯计算，读取与归档共用）。

    任一块的用量不合法时整环节不可读取，不聚合、不跳过。返回环节状态、汇总记录（不可读取时为空）、
    各状态的分块数与最早的分块用量记录时间。
    """
    succeeded = failed = pending = unrecorded = invalid = 0
    has_usage = False
    usages = []
    for item in chunks:
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        state = details.get("status") or "pending"
        if state == "succeeded":
            succeeded += 1
        elif state == "failed":
            failed += 1
        else:
            pending += 1
        raw = details.get("usage")
        if raw is None:
            unrecorded += state == "succeeded"
            continue
        has_usage = True
        record = coerce_stage_record(raw)
        if record is None:
            invalid += 1
        else:
            usages.append(record)
    if not succeeded and not has_usage:
        status = "not_run"
    elif invalid:
        status = "unreadable"
    elif failed or pending or unrecorded:
        status = "incomplete"
    else:
        status = "completed"
    # 模型取各块用量里最近一次记录的模型标识：它反映实际抽取用的模型，不依赖知识库当前的配置。
    latest = max(
        (item for item in usages if item["model"]),
        key=lambda item: record_time(item["recorded_at"]) or _MIN_TIME,
        default=None,
    )
    record = None
    if usages and status != "unreadable":
        record = sum_records(usages)
        record.update(
            model=latest["model"] if latest else None,
            items_unit="块",
            # 还有分块没轮到时环节没有结束，不给结束时间。
            finished_at=None if pending else record["recorded_at"],
        )
    return {
        "status": status,
        "record": record,
        "items_total": len(chunks),
        "items_done": succeeded,
        "unrecorded_chunks": unrecorded,
        "failed_chunks": failed,
        "pending_chunks": pending,
        # 累计起点是第一块落库的时间，与最近写入时间不是同一个时刻。
        "since": earliest_time(item["recorded_at"] for item in usages) if record else None,
    }


def vector_stage_status(counts: dict, stored_status, *, graph_active: bool) -> tuple[str, list[tuple[int, str]]]:
    """图谱向量化的状态取自实体与三元组的实况；一条向量记录都没有时才退回累计记录里的状态。

    返回状态与 (数量, 原因) 列表，原因只有“向量化失败”和“待向量化”两种，界面文案由读取方拼。
    """
    failed = int(counts.get("failed") or 0)
    waiting = int(counts.get("pending") or 0) + int(counts.get("processing") or 0)
    if failed:
        return "incomplete", [(failed, "向量化失败")]
    # 构建仍在进行时这些记录还在排队；构建已经结束还留着的就是没做成。
    if waiting:
        return ("running" if graph_active else "incomplete"), [(waiting, "待向量化")]
    if int(counts.get("indexed") or 0):
        return "completed", []
    # 记录里的失败同样是一次已经发生、没有做成的向量化，不能因为记录已清空就说成尚未执行。
    return (stored_status if stored_status in {"completed", "incomplete", "failed"} else "not_run"), []


def unrecorded_record(count: int, *, output_applicable: bool, items_unit: str | None = None, at=None) -> dict:
    """处理于用量统计上线之前、没有任何记录的图谱抽取或向量化在历史里的占位：只记数量，调用与 token 全部未知。"""
    return account_record(
        UsageAccount(output_applicable=output_applicable),
        status="not_recorded",
        items_total=count,
        items_unit=items_unit,
        started_at=at,
        finished_at=at,
    )


def graph_history_entry(summary: dict, counts: dict, stored_vector, *, archive_extraction: bool) -> dict | None:
    """归档条目：即将被删除或重置的图谱抽取与向量化。

    发出过请求的记录原样转入。处理于用量统计上线之前、没有任何记录的抽取与向量化留下“未记录”占位：
    合计算作下限的事实不能因为换了存放位置而消失。没有可归档的内容时返回 None。
    """
    entry = {}
    if archive_extraction:
        record = summary["record"]
        if summary["status"] == "unreadable":
            entry["graph_extraction"] = dict(INVALID_RECORD)
        elif record is not None and record["calls"]:
            # 未记录的分块数随条目保留：历史进入合计后，下限标记不能因为换了存放位置而消失。
            entry["graph_extraction"] = {
                **record,
                "status": summary["status"],
                "unrecorded_chunks": summary["unrecorded_chunks"],
            }
        elif summary["unrecorded_chunks"]:
            entry["graph_extraction"] = {
                **unrecorded_record(
                    summary["unrecorded_chunks"], output_applicable=True, items_unit="块", at=summary["since"]
                ),
                "unrecorded_chunks": summary["unrecorded_chunks"],
            }
    vector = None if stored_vector is None else coerce_stage_record(stored_vector)
    if vector is not None and vector["calls"]:
        # 归档后向量记录不复存在，状态在这里按实况定稿。
        status, _ = vector_stage_status(counts, vector["status"], graph_active=False)
        entry["graph_vector"] = {**vector, "status": status}
    elif stored_vector is not None and vector is None:
        entry["graph_vector"] = dict(INVALID_RECORD)
    else:
        # 待处理的记录还没有向量化过；已索引与失败的记录是做过的，文件行上没有记录说明做于用量统计上线之前。
        # 合法的零调用记录与抽取分支同样对待：算有记录，不产生占位。
        attempted = int(counts.get("indexed") or 0) + int(counts.get("failed") or 0)
        if stored_vector is None and attempted:
            entry["graph_vector"] = unrecorded_record(attempted, output_applicable=False)
    return entry or None


def superseded_index_history(usage) -> list[dict]:
    """上一次入库留下的记录追加到历史末尾；没有发出过请求的记录不入历史。"""
    usage = usage if isinstance(usage, dict) else {}
    superseded = {
        key: usage[key]
        for key in ("embedding", "chunking_embedding")
        if isinstance(usage.get(key), dict) and usage[key].get("calls")
    }
    history = usage.get("index_history") if isinstance(usage.get("index_history"), list) else []
    return [*history, superseded] if superseded else list(history)


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _model(value) -> str | None:
    return value if isinstance(value, str) and _MODEL_SPEC.fullmatch(value) else None
