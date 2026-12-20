"""文档模型请求的共享并发、PDF 成功缓存及真实用量。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime

from yuxi.services.model_usage import COUNT_KEYS, TOKEN_KEYS, UsageAccount, normalize_usage, response_truncated
from yuxi.services.pdf_model_capture import capture_pdf_model_exchange, pdf_model_capture_path
from yuxi.utils.logging_config import logger


class PdfModelUnavailable(Exception):
    """配置或共享准入不可用，调用方保留未完成状态。"""


class InvalidPdfModelResponse(ValueError):
    """供应商返回了不可作为文本读取的响应。"""


@dataclass(frozen=True)
class PdfModelResponse:
    """模型文本和服务报告用量，内容校验之前即可计量。"""

    text: str
    usage: dict
    request_id: str
    queue_seconds: float
    call_seconds: float
    finish_reason: str | None = None
    stop_reason: str | None = None

    @property
    def truncated(self) -> bool:
        """根据供应商的停止原因识别达到输出上限的回执。"""
        return response_truncated(self)


def content_digest(value) -> str:
    """以摘要限定输入、证据及配置，不将原文放入缓存键。"""
    data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    return hashlib.sha256(data).hexdigest()


def resume_model_digest(model_spec: str) -> str:
    """按实际部署、路由和生成配置绑定回执，允许同一服务更换鉴权密钥。"""
    from yuxi.models.providers.cache import model_cache

    info = model_cache.get_model_info(model_spec)
    if info is None or info.model_type != "chat" or not info.provider_id or not info.model_id:
        raise PdfModelUnavailable("原模型已不可用，请检查模型配置或重新执行")
    headers = {key: value for key, value in info.headers.items() if key.lower() not in {"authorization", "x-api-key"}}
    return content_digest([
        info.provider_id, info.provider_type, info.base_url, info.model_id, headers,
        info.extra, info.request_body_overrides, info.supports_image_input, info.include_user_uid,
    ])


def _account_stats(account: UsageAccount) -> dict:
    """记账对象的快照沿用执行器对外的键名，正常返回数由结局推导。"""
    data = account.snapshot()
    tokens = {key: data.pop(key) for key in TOKEN_KEYS}
    data["returned"] = data["responses"] - data["truncated_responses"] - data["rejected_responses"]
    data.update(
        call_seconds=round(data["call_seconds"], 2), queue_seconds=round(data["queue_seconds"], 2), known_tokens=tokens
    )
    return data


ACQUIRE = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2])/1000000
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
if redis.call('ZCARD',KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('ZADD',KEYS[1],now+60,ARGV[2])
redis.call('EXPIRE',KEYS[1],120)
return 1
"""
RENEW = """
if not redis.call('ZSCORE',KEYS[1],ARGV[1]) then return 0 end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2])/1000000
redis.call('ZADD',KEYS[1],now+60,ARGV[1])
redis.call('EXPIRE',KEYS[1],120)
return 1
"""


class PdfModelExecutor:
    """同端点模型跨文件共享额度；请求持续期间续租，不设置请求时限。"""

    def __init__(self, model_spec, *, control=None, stage="review"):
        self.model_spec = model_spec
        self.control = control
        self.stage = stage
        self.model = None
        self.resume_digest = None
        self.concurrency = 2
        self.vision_calls = 0
        self.provider_type = None
        self.total = UsageAccount()
        self.routes: dict[str, UsageAccount] = {}
        self.groups: dict[str, UsageAccount] = {}
        # 请求成功返回后保留到调用方回报校验结果，供 reject 归到同一组计数。
        self._request_buckets: dict[str, list[UsageAccount]] = {}
        self._redis = None
        self._fingerprint = self._gate = None
        if control is not None and hasattr(control, "register_executor"):
            control.register_executor(self)

    @property
    def calls(self) -> int:
        return self.total.calls

    @property
    def responses(self) -> int:
        return self.total.responses

    @property
    def failed_requests(self) -> int:
        return self.total.failed_requests

    @property
    def cache_hits(self) -> int:
        return self.total.cache_hits

    @property
    def queue_seconds(self) -> float:
        return self.total.queue_seconds

    @property
    def call_seconds(self) -> float:
        return self.total.call_seconds

    @property
    def unknown_usage_requests(self) -> int:
        return self.total.unknown_usage_requests

    async def initialize(self, *, max_tokens=None):
        """读取有效并发配置，PDF请求显式关闭SDK固定超时与自动重试。"""
        from yuxi.config.options import document_model_concurrency_policy
        from yuxi.models.chat import select_model

        async with document_model_concurrency_policy() as limit:
            self.concurrency = limit
        if self.model is None:
            # 同步构造客户端前后比对配置，避免把变更后的端点与先前的回执绑定。
            digest = resume_model_digest(self.model_spec)
            options = {"max_tokens": max_tokens} if max_tokens is not None else {}
            model = select_model(self.model_spec, timeout=None, max_retries=0, safe_error_logging=True, **options)
            self._configuration()
            if digest != resume_model_digest(self.model_spec):
                raise PdfModelUnavailable("模型配置已变化，请重试")
            self.model = model
            self.resume_digest = digest
        return self

    async def request(
        self,
        prompt,
        images=(),
        *,
        mime="image/png",
        batch_id="-",
        attempt=1,
        system_prompt=None,
        request_id=None,
        group=None,
        request_account: UsageAccount | None = None,
    ):
        """默认日志只记安全规模和真实用量；请求结局互斥，取消时释放当前请求的共享槽。"""
        await self._check()
        client = await self._connection()
        self._configuration()
        token = uuid.uuid4().hex
        image_list = [images] if isinstance(images, bytes) else list(images)
        route = "figures" if self.stage == "figures" else "vision" if image_list else "text"
        buckets = [self.total, self.routes.setdefault(route, UsageAccount())]
        request_id = request_id or uuid.uuid4().hex
        capture = await pdf_model_capture_path(self.control, request_id)
        manifest = captured_result = None
        acquired = False
        queued = time.monotonic()
        queue_recorded = False
        operation = monitor = None
        prefix = f"[pdf_model] task_id={getattr(self.control, 'task_id', None) or '-'} file_id={getattr(self.control, 'file_id', None) or '-'} stage={self.stage} route={route} batch_id={batch_id} request_id={request_id} attempt={attempt}"
        try:
            while not acquired:
                await self._check()
                try:
                    from yuxi.config.options import document_model_concurrency_policy

                    async with document_model_concurrency_policy() as limit:
                        async with asyncio.timeout(3):
                            status = await client.eval(ACQUIRE, 1, self._gate, limit, token)
                            acquired = status == 1
                except Exception as exc:
                    raise PdfModelUnavailable("共享模型准入不可用") from exc
                if not acquired:
                    await asyncio.sleep(0.2)
            queue_s = time.monotonic() - queued
            await self._check()
            # 取消检查通过之后才计请求数，保证每次计数都以响应或失败收尾；分组也到这一刻才建立，
            # 否则排队时被取消的请求会留下一个没有任何请求的分组。
            if group:
                buckets.append(self.groups.setdefault(group, UsageAccount()))
            if request_account is not None:
                buckets.append(request_account)
            for bucket in buckets:
                bucket.queue_seconds += queue_s
                bucket.record_call()
            queue_recorded = True
            self._request_buckets[request_id] = buckets
            if image_list:
                self.vision_calls += 1
            logger.info(f"{prefix} request_start images={len(image_list)} input_chars={len(prompt) + len(system_prompt or '')} input_image_bytes={sum(len(data) for data in image_list)} queue_s={queue_s:.2f} model={json.dumps(self.model_spec)}")
            started = time.monotonic()
            received = False
            try:
                if capture is not None:
                    manifest = {
                        "request_id": request_id, "stage": self.stage, "route": route,
                        "batch_id": batch_id, "attempt": attempt, "model": self.model_spec,
                        "file_id": self.control.file_id, "parse_attempt_id": self.control.attempt_id,
                        "kb_id": getattr(self.control, "kb_id", None), "task_id": getattr(self.control, "task_id", None),
                        "system_prompt": system_prompt, "prompt": prompt,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                operation = asyncio.create_task(self._invoke(
                    prompt, image_list, mime, system_prompt, capture_visible_content=capture is not None,
                ))
                monitor = asyncio.create_task(self._renew(client, token))
                done, _ = await asyncio.wait({operation, monitor}, return_when=asyncio.FIRST_COMPLETED)
                if monitor in done:
                    await monitor
                    raise PdfModelUnavailable("共享模型准入已丢失")
                response = await operation
                received = True
                usage = normalize_usage(response, provider_type=self.provider_type)
                truncated = response_truncated(response)
                for bucket in buckets:
                    bucket.record_response(usage, truncated=truncated)
                content = _response_text(response)
                finish_reason = _stop_reason(getattr(response, "finish_reason", None))
                stop_reason = _stop_reason(getattr(response, "stop_reason", None))
                call_s = time.monotonic() - started
                logger.info(f"{prefix} response_received output_chars={len(content) if isinstance(content, str) else 0} usage={json.dumps(usage, sort_keys=True)} call_s={call_s:.2f}")
                if not isinstance(content, str):
                    # 收到了响应但无法作为文本读取：归入未通过校验，不重复计为失败；
                    # 被截断的响应已计入截断，三者互斥，不再同时计为未通过校验。
                    if not truncated:
                        for bucket in buckets:
                            bucket.record_rejection()
                    self._request_buckets.pop(request_id, None)
                    raise InvalidPdfModelResponse("invalid_response_content")
                return PdfModelResponse(
                    content,
                    usage,
                    request_id,
                    queue_s,
                    call_s,
                    finish_reason=finish_reason,
                    stop_reason=stop_reason,
                )
            except BaseException as exc:
                if manifest is not None and captured_result is None:
                    from yuxi.models.chat import ModelRequestError

                    captured_result = {
                        "status": "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                        "error_type": type(exc).__name__,
                    }
                    if isinstance(exc, ModelRequestError):
                        captured_result.update(error_type=exc.error_type, reason=exc.reason)
                if not received:
                    # 只有没取得响应的请求才算失败；响应被拒绝或截断已计入响应。
                    for bucket in buckets:
                        bucket.record_failure()
                    self._request_buckets.pop(request_id, None)
                logger.warning(f"{prefix} request_failed error={getattr(exc, 'error_type', type(exc).__name__)} usage_status={'recorded' if received else 'unknown'} call_s={time.monotonic() - started:.2f}")
                raise
            finally:
                call_s = time.monotonic() - started
                for bucket in buckets:
                    bucket.add_call_seconds(call_s)
                for task in (operation, monitor):
                    if task is not None and not task.done():
                        task.cancel()
                await asyncio.gather(*(task for task in (operation, monitor) if task is not None), return_exceptions=True)
        finally:
            if not queue_recorded:
                for bucket in buckets:
                    bucket.queue_seconds += time.monotonic() - queued
            if acquired:
                try:
                    async with asyncio.timeout(3):
                        await client.zrem(self._gate, token)
                except Exception:
                    # 不明远端/进程中断仍由带owner的租约收敛，不删除其他请求。
                    pass
            if capture is not None and manifest is not None and operation is not None:
                if operation.done() and not operation.cancelled() and operation.exception() is None:
                    capture_response = operation.result()
                    captured_result = {
                        "status": "received", "reply_text": _response_text(capture_response),
                        "visible_content": getattr(capture_response, "visible_content", None),
                        "finish_reason": _stop_reason(getattr(capture_response, "finish_reason", None)),
                        "stop_reason": _stop_reason(getattr(capture_response, "stop_reason", None)),
                        "execution_error": captured_result,
                    }
                if captured_result is not None:
                    wait_seconds = min(2.0, self.control.remaining_seconds() - 0.1)
                    if wait_seconds > 0:
                        await capture_pdf_model_exchange(capture, manifest, image_list, mime, captured_result, wait_seconds)
                    else:
                        logger.warning(
                            f"[pdf_model_capture] request_id={request_id} write_skipped reason=insufficient_task_time"
                        )

    def reject(self, response) -> None:
        """调用方在协议校验失败时回报，使这次响应计入未通过校验而不是正常返回。"""
        buckets = self._request_buckets.pop(getattr(response, "request_id", None), None)
        for bucket in buckets or ():
            bucket.record_rejection()

    async def wait_before_retry(self, batch_id: str, reason: str, delay: float) -> bool:
        """在共享槽外退避，等待期间检查任务归属和剩余时间。"""
        await self._check()
        prefix = (
            f"[pdf_model] task_id={getattr(self.control, 'task_id', None) or '-'}"
            f" file_id={getattr(self.control, 'file_id', None) or '-'} stage={self.stage} batch_id={batch_id}"
        )
        if self.control and self.control.remaining_seconds() <= delay:
            logger.warning(f"{prefix} retry_skipped reason={reason} detail=insufficient_task_time")
            return False
        logger.info(f"{prefix} retry_wait reason={reason} delay_s={delay:.2f} next_attempt=2")
        ready_at = time.monotonic() + delay
        while (remaining := ready_at - time.monotonic()) > 0:
            await asyncio.sleep(min(5, remaining))
            await self._check()
        return True

    def cache_key(self, scope, evidence):
        """成功缓存按问题/证据隔离，不受并发和批次编号改变影响。"""
        if not scope.get("kb_id") or not scope.get("file_id"):
            return None
        try:
            config = self._configuration()
        except Exception:
            return None
        return "pdf:validated:v2:" + content_digest({"scope": scope, "model_config": config, "evidence": evidence, "contract": 2})

    async def read_cache(self, key):
        """只读短期结果，复核调用方仍需验证目标和证据。"""
        if not key:
            return None
        try:
            client = await self._connection()
            async with asyncio.timeout(2):
                raw = await client.get(key)
            return json.loads(raw) if raw else None
        except Exception:
            return None

    async def store_validated(self, key, result):
        """只有调用方已验证的独立结果才能写入缓存。"""
        if not key:
            return
        try:
            client = await self._connection()
            async with asyncio.timeout(2):
                await client.set(key, json.dumps(result, ensure_ascii=False), ex=86400)
        except Exception:
            pass

    def stats(self):
        """已知token与未知请求分开；有分组时校验各组之和等于总计。"""
        groups = {name: _account_stats(account) for name, account in self.groups.items()}
        if groups:
            tokens = self.total.tokens()
            for key in COUNT_KEYS:
                if sum(group[key] for group in groups.values()) != getattr(self.total, key):
                    raise RuntimeError("用量分组之和与总计不一致")
            # 每个分组的记账对象同时也记在总计里：某字段只要有任何一个分组知道，总计就必须知道且等于各组已知部分之和；
            # 没有分组知道时总计为空。没有收到响应的分组各字段全为空，不需要单独排除。
            for key in TOKEN_KEYS:
                values = [group["known_tokens"][key] for group in groups.values()]
                known = [value for value in values if value is not None]
                if (tokens[key] is None) != (not known) or (known and sum(known) != tokens[key]):
                    raise RuntimeError("用量分组的 token 之和与总计不一致")
        return {
            "vision_calls": self.vision_calls,
            **_account_stats(self.total),
            "routes": {name: _account_stats(account) for name, account in self.routes.items()},
            "groups": groups,
        }

    def record_cache_hit(self, route, group=None):
        """本地结果复用没有新请求或新token，只计缓存命中。"""
        self.total.record_cache_hit()
        self.routes.setdefault(route, UsageAccount()).record_cache_hit()
        if group:
            self.groups.setdefault(group, UsageAccount()).record_cache_hit()

    async def _check(self):
        """服从原有任务取消和owner，不自行设置额外模型截止时间。"""
        if self.control:
            await self.control.check_cancelled()

    async def _invoke(self, prompt, images, mime, system_prompt, *, capture_visible_content=False):
        """经现有适配器发送文本与有序图像。"""
        from langchain_core.messages import HumanMessage, SystemMessage

        parts = [{"type": "text", "text": prompt}]
        parts.extend({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}} for data in images)
        user_message = HumanMessage(content=parts if images or system_prompt is None else prompt)
        messages = [SystemMessage(content=system_prompt), user_message] if system_prompt is not None else [user_message]
        if capture_visible_content:
            from yuxi.models.chat import LangChainChatAdapter

            if isinstance(self.model, LangChainChatAdapter):
                return await self.model.call(messages, stream=False, capture_visible_content=True)
        return await self.model.call(messages, stream=False)

    async def _connection(self):
        """共享准入不可用时拒绝新增请求，不退化为无约束并发。"""
        if self._redis is None:
            try:
                from yuxi.storage.redis import get_async_redis_client

                async with asyncio.timeout(3):
                    self._redis = await get_async_redis_client()
            except Exception as exc:
                raise PdfModelUnavailable("共享模型准入不可用") from exc
        return self._redis

    async def _renew(self, client, token):
        """等待中的请求定期续租，失权时取消本地调用并停止发布。"""
        while True:
            await asyncio.sleep(10)
            await self._check()
            try:
                async with asyncio.timeout(3):
                    live = await client.eval(RENEW, 1, self._gate, token)
            except Exception as exc:
                raise PdfModelUnavailable("共享模型租约续期失败") from exc
            if not live:
                raise PdfModelUnavailable("共享模型租约已丢失")

    def _configuration(self):
        """模型完整配置仅存摘要，端点模型共同限定并发键。"""
        if self._fingerprint is None:
            from yuxi.models.providers.cache import model_cache

            info = model_cache.get_model_info(self.model_spec)
            if info is None:
                raise PdfModelUnavailable("模型未配置")
            config = {name: getattr(info, name, None) for name in ("provider_id", "model_id", "base_url", "provider_type", "api_key", "headers", "extra", "request_body_overrides")}
            self._fingerprint = content_digest(config)
            self._gate = "pdf:model:slots:v2:" + content_digest([str(config["base_url"] or "").rstrip("/"), config["model_id"]])
            # 用量来源按供应商类型选择：原始字段优先，只有适配层归一化值的供应商例外。
            self.provider_type = config["provider_type"]
        return self._fingerprint


async def run_pdf_workers(items, operation, concurrency):
    """有界消费完整队列，取消或异常时等待所有已启动调用收敛。"""
    queue = deque(items)

    async def consume():
        """每项只取一次，不因批次数量或时长丢弃待办。"""
        while queue:
            await operation(queue.popleft())

    tasks = [asyncio.create_task(consume()) for _ in range(min(len(queue), concurrency))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _stop_reason(value) -> str | None:
    """仅保留实际停止原因，不推测缺失值或复制整份响应元数据。"""
    if isinstance(value, str):
        return value
    name = getattr(value, "name", None)
    return name if isinstance(name, str) else None


def _response_text(response) -> str | None:
    """与 PDF 业务校验共享同一回复文字，保留服务返回的空白和分段。"""
    content = getattr(response, "content", None)
    if isinstance(content, list):
        return "\n".join(
            item["text"] for item in content
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        )
    return content if isinstance(content, str) else None
