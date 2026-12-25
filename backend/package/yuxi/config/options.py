"""通用配置项定义、持久化、校验和运行时解析。

系统代码维护 `params`，管理员只修改 `value`。本模块只支持受控的基础字段，
不提供任意动态组件或可执行协议；OCR 只是第一批消费者。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from contextlib import asynccontextmanager
from typing import Any

from pydantic import HttpUrl, TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.storage.postgres.models_business import ConfigOption
from yuxi.storage.redis import get_async_redis_client
from yuxi.utils.logging_config import logger

OPTION_CACHE_PREFIX = "yuxi:config_option:"
OPTION_CACHE_VERSION_PREFIX = "yuxi:config_option_version:"
OPTION_CACHE_TTL_SECONDS = 300
SYSTEM_OPTIONS_MIGRATION_VERSION_PARAM = "migration_version"


@dataclass(frozen=True, slots=True)
class Option:
    """由代码定义并持久化到 PostgreSQL 的管理员配置项。"""

    key: str
    name: str
    description: str
    params: dict[str, Any]

    async def get(self, db: AsyncSession | None = None) -> dict[str, Any]:
        if db is not None:
            return self.resolve(await self._load_stored_value(db))

        cache_version = None
        if self.cacheable:
            cached = await _load_cached_value(self.key)
            if cached is not None:
                return self.resolve(cached)
            cache_version = await _load_cache_version(self.key)

        from yuxi.storage.postgres.manager import pg_manager

        async with pg_manager.get_async_session_context() as session:
            stored = await self._load_stored_value(session)

        if self.cacheable:
            await _save_cached_value(self.key, stored, cache_version)
        return self.resolve(stored)

    async def _load_stored_value(self, db: AsyncSession) -> dict[str, Any]:
        """从指定事务读取原始配置值。"""
        record = await get_option(db, self.key)
        if record is None:
            raise ValueError(f"配置项不存在: {self.key}")
        return dict(record.value or {})

    def resolve(self, stored: dict[str, Any]) -> dict[str, Any]:
        """按数据库、环境变量、默认值顺序解析有效配置。"""
        resolved = {}
        for field in self.fields:
            field_key = field["key"]
            if field_key in stored and field.get("type") == "list[str]":
                resolved[field_key] = stored[field_key]
                continue

            stored_value = stored.get(field_key)
            environment_value = os.getenv(field.get("environment", ""))
            effective = stored_value if stored_value is not None and stored_value != "" else environment_value or field.get("default")
            resolved[field_key] = normalize_option_value(field, effective) if field.get("type") == "positive_int" else stored_value or environment_value or field.get("default")
        return resolved

    @property
    def fields(self) -> list[dict[str, Any]]:
        return list(self.params.get("fields") or [])

    @property
    def cacheable(self) -> bool:
        return not any(field.get("sensitive") for field in self.fields)


system_options = Option(
    key="system_options",
    name="系统配置",
    description="API 与 worker 共用的管理员配置。",
    params={
        "internal": True,
        "fields": [
            {
                "key": "default_model",
                "label": "默认对话模型",
                "type": "model",
                "default": "siliconflow-cn:deepseek-ai/DeepSeek-V4-Flash",
            },
            {
                "key": "fast_model",
                "label": "快速响应模型",
                "type": "model",
                "default": "siliconflow-cn:deepseek-ai/DeepSeek-V4-Flash",
            },
            {
                "key": "embed_model",
                "label": "默认 Embedding 模型",
                "type": "model",
                "default": "siliconflow-cn:Pro/BAAI/bge-m3",
            },
            {
                "key": "reranker",
                "label": "默认 Re-Ranker 模型",
                "type": "model",
                "default": "siliconflow-cn:Pro/BAAI/bge-reranker-v2-m3",
            },
            {
                "key": "default_ingestion_model",
                "label": "默认结构化模型",
                "type": "model",
                "default": "",
            },
            {
                "key": "default_graph_extraction_model",
                "label": "默认图谱抽取模型",
                "type": "model",
                "default": "",
            },
            {
                "key": "default_ocr_engine",
                "label": "默认 OCR 解析引擎",
                "type": "ocr_engine",
                "default": "disable",
            },
            {
                "key": "default_document_review_model",
                "label": "默认正文校对模型",
                "type": "model",
                "default": "",
            },
            {
                "key": "default_document_review_vision_final_authority",
                "label": "正文校对视觉终裁与自动处置",
                "type": "boolean",
                "default": True,
            },
            {
                "key": "document_model_concurrency",
                "label": "文档模型请求并发数（每端点与模型共享）",
                "type": "positive_int",
                "default": 2,
            },
            {
                "key": "default_image_analysis_model",
                "label": "默认插图解析模型",
                "type": "model",
                "default": "",
            },
            {
                "key": "default_document_recognition_model",
                "label": "默认文档识别模型",
                "type": "model",
                "default": "",
            },
            {
                "key": "default_pdf_parse_mode",
                "label": "默认 PDF 识别方式",
                "type": "pdf_parse_mode",
                "default": "model",
            },
        ],
    },
)


mineru_ocr_host_opts = Option(
    key="mineru_ocr_host_opts",
    name="MinerU 服务",
    description="配置自托管 MinerU 服务地址。",
    params={
        "fields": [
            {
                "key": "server_url",
                "label": "服务地址",
                "type": "url",
                "environment": "MINERU_API_URI",
                "placeholder": "http://mineru-api:30001",
                "help": "留空时读取 MINERU_API_URI。",
            }
        ]
    },
)

mineru_official_api_opts = Option(
    key="mineru_official_api_opts",
    name="MinerU Official",
    description="配置 MinerU 官方云服务凭证。",
    params={
        "fields": [
            {
                "key": "api_key",
                "label": "API Key",
                "type": "password",
                "environment": "MINERU_API_KEY",
                "sensitive": True,
                "help": "留空时读取 MINERU_API_KEY，建议优先使用环境变量。",
            }
        ]
    },
)

pp_structure_v3_ocr_host_opts = Option(
    key="pp_structure_v3_ocr_host_opts",
    name="PP-Structure-V3 服务",
    description="配置自托管 PaddleX 服务地址。",
    params={
        "fields": [
            {
                "key": "server_url",
                "label": "服务地址",
                "type": "url",
                "environment": "PADDLEX_URI",
                "placeholder": "http://paddlex:8080",
                "help": "留空时读取 PADDLEX_URI。",
            }
        ]
    },
)

paddleocr_api_opts = Option(
    key="paddleocr_api_opts",
    name="PaddleOCR API",
    description="PaddleOCR-VL 和 PP-OCRv6 共用此配置。",
    params={
        "fields": [
            {
                "key": "api_url",
                "label": "API 地址",
                "type": "url",
                "environment": "PADDLEOCR_API_URL",
                "placeholder": "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs",
                "help": "留空时读取 PADDLEOCR_API_URL。",
            },
            {
                "key": "api_token",
                "label": "Access Token",
                "type": "password",
                "environment": "PADDLEOCR_API_TOKEN",
                "sensitive": True,
                "help": "留空时读取 PADDLEOCR_API_TOKEN，建议优先使用环境变量。",
            },
        ]
    },
)

oxr_api_opts = Option(
    key="oxr_api_opts",
    name="OXR 服务",
    description="配置 OXR 免费试用或自部署 API；远程服务会接收上传的文件。免费接口不保证稳定。",
    params={
        "fields": [
            {
                "key": "server_url",
                "label": "API Base URL",
                "type": "url",
                "environment": "OXR_API_URI",
                "default": "",
                "placeholder": "https://free-oxr.somark.cn/api/v1",
                "help": "填写并保存服务基地址后启用；免费接口示例 https://free-oxr.somark.cn/api/v1，自部署示例 http://oxr:8000/v1。",
            },
            {
                "key": "api_key",
                "label": "API Key（可选）",
                "type": "password",
                "environment": "OXR_API_KEY",
                "sensitive": True,
                "help": "免费接口无需密钥；自部署有鉴权时填写。",
            },
        ]
    },
)


remote_skill_source_policy = Option(
    key="remote_skill_source_policy",
    name="远程 Skill 来源",
    description="配置允许远程安装 Skill 的来源域名。",
    params={
        "fields": [
            {
                "key": "allowed_hosts",
                "label": "允许的来源域名",
                "type": "list[str]",
                "default": ["github.com", "modelscope.cn"],
                "help": "仅精确匹配域名；保存空列表会关闭远程安装。",
            }
        ]
    },
)

OPTION_DEFINITIONS = {
    option.key: option
    for option in (
        mineru_ocr_host_opts,
        mineru_official_api_opts,
        pp_structure_v3_ocr_host_opts,
        paddleocr_api_opts,
        oxr_api_opts,
        remote_skill_source_policy,
        system_options,
    )
}

_URL_ADAPTER = TypeAdapter(HttpUrl)

# model 类型配置字段的预期模型类型；页面展示标签取自 system_options.fields。
_MODEL_FIELD_EXPECTED_TYPES = {
    "default_model": "chat",
    "fast_model": "chat",
    "embed_model": "embedding",
    "reranker": "rerank",
    "default_ingestion_model": "chat",
    "default_graph_extraction_model": "chat",
    "default_image_analysis_model": "chat",
    "default_document_review_model": "chat",
    "default_document_recognition_model": "chat",
}
# 允许留空的 model 字段（清空=不启用/不启用回落）；其余 model 字段必须选择。
_MODEL_OPTIONAL_FIELDS = {
    "default_ingestion_model",
    "default_graph_extraction_model",
    "default_image_analysis_model",
    "default_document_review_model",
    "default_document_recognition_model",
}


def _system_option_label(key: str) -> str:
    """读取 model 字段展示标签；映射与 fields 失同步时兜底为键名。"""
    for field in system_options.fields:
        if field.get("key") == key:
            return field.get("label") or key
    return key


def _validate_system_model_fields(submitted: dict[str, Any]) -> None:
    """校验本次提交的 model 字段：必选字段拒绝空值，非空值须为已启用的同类型模型。

    spec 按第一个冒号拆分（provider_id 不含冒号、model_id 允许含冒号，运行时以完整 spec 为缓存键）；
    存在性与类型判定与运行时同源（model_cache.get_model_info），缓存不可用时 fail-closed 拒绝保存。
    """
    from yuxi.models.providers.cache import model_cache

    for key, spec in submitted.items():
        if key not in _MODEL_FIELD_EXPECTED_TYPES or not isinstance(spec, str):
            continue
        label = _system_option_label(key)
        value = spec.strip()
        if not value:
            if key not in _MODEL_OPTIONAL_FIELDS:
                raise ValueError(f"{label}必须选择")
            continue
        provider_id, sep, model_id = value.partition(":")
        if not (sep and provider_id and model_id):
            raise ValueError(f"{label}格式错误，应为「供应商:模型名」：{value}")
        info = model_cache.get_model_info(value)
        if info is None:
            raise ValueError(f"{label}「{value}」未启用或不存在；若确认已启用，请到「模型配置」刷新模型缓存后重试")
        expected = _MODEL_FIELD_EXPECTED_TYPES[key]
        if info.model_type != expected:
            raise ValueError(f"{label}「{value}」类型不符，需要 {expected} 类型模型")


async def ensure_options_in_db(db: AsyncSession) -> list[ConfigOption]:
    """幂等同步系统定义，保留管理员已经保存的值。"""

    if db.bind and db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(94721801)"))

    result = await db.execute(select(ConfigOption).where(ConfigOption.key.in_(OPTION_DEFINITIONS)))
    existing = {record.key: record for record in result.scalars().all()}
    synced = []
    for key, definition in OPTION_DEFINITIONS.items():
        record = existing.get(key)
        if record is None:
            record = ConfigOption(
                key=key,
                name=definition.name,
                description=definition.description,
                params=definition.params,
                value={},
                created_by="system",
                updated_by="system",
            )
            db.add(record)
        else:
            record.name = definition.name
            record.description = definition.description
            params = dict(definition.params)
            if definition.key == system_options.key:
                params[SYSTEM_OPTIONS_MIGRATION_VERSION_PARAM] = int(
                    (record.params or {}).get(SYSTEM_OPTIONS_MIGRATION_VERSION_PARAM) or 0
                )
            record.params = params
        synced.append(record)
    await db.flush()
    return synced


async def list_options(db: AsyncSession) -> list[ConfigOption]:
    result = await db.execute(
        select(ConfigOption).where(ConfigOption.key != system_options.key).order_by(ConfigOption.id)
    )
    return list(result.scalars().all())


async def get_option(db: AsyncSession, key: str) -> ConfigOption | None:
    statement = select(ConfigOption).where(ConfigOption.key == key).execution_options(populate_existing=True)
    result = await db.execute(statement)
    return result.scalar_one_or_none()


def serialize_option(record: ConfigOption) -> dict[str, Any]:
    """返回表单定义和值；密钥只返回来源和脱敏预览。"""

    value = dict(record.value or {})
    sensitive_configured = {}
    sensitive_state = {}
    for field in _fields(record):
        if not field.get("sensitive"):
            continue
        field_key = field["key"]
        stored_value = str(value.get(field_key) or "")
        environment_value = os.getenv(field.get("environment", ""))
        if stored_value:
            state = {
                "source": "database",
                "configured": True,
                "preview": _mask_sensitive_value(stored_value),
            }
        elif environment_value:
            state = {"source": "environment", "configured": True, "preview": None}
        else:
            state = {"source": "none", "configured": False, "preview": None}
        sensitive_state[field_key] = state
        sensitive_configured[field_key] = state["configured"]
        value[field_key] = ""
    return {
        "key": record.key,
        "name": record.name,
        "description": record.description,
        "params": record.params or {},
        "value": value,
        "sensitive_configured": sensitive_configured,
        "sensitive_state": sensitive_state,
    }


async def update_option_value(
    db: AsyncSession,
    key: str,
    value: dict[str, Any],
    updated_by: str,
) -> ConfigOption | None:
    record = await db.scalar(select(ConfigOption).where(ConfigOption.key == key).with_for_update())
    if record is None:
        return None

    fields = {field["key"]: field for field in _fields(record)}
    unknown = set(value) - set(fields)
    if unknown:
        raise ValueError(f"未知配置字段: {', '.join(sorted(unknown))}")

    updated = dict(record.value or {})
    for field_key, raw_value in value.items():
        field = fields[field_key]
        updated[field_key] = normalize_option_value(field, raw_value)
    if record.key == system_options.key:
        _validate_system_model_fields({field_key: updated[field_key] for field_key in value})
    record.value = updated
    record.updated_by = updated_by
    await db.flush()
    return record


async def invalidate_option_cache(key: str) -> None:
    """数据库提交后删除 Option 缓存。"""
    try:
        redis = await get_async_redis_client()
        await redis.eval(
            """
            redis.call('INCR', KEYS[1])
            return redis.call('DEL', KEYS[2])
            """,
            2,
            f"{OPTION_CACHE_VERSION_PREFIX}{key}",
            f"{OPTION_CACHE_PREFIX}{key}",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to invalidate option cache {key}: {exc}")


@asynccontextmanager
async def document_model_concurrency_policy():
    """持配置共享行锁到准入结束，降额提交后不使用失效缓存旧值。"""
    from yuxi.storage.postgres.manager import pg_manager

    async with pg_manager.get_async_session_context() as session:
        record = await session.scalar(select(ConfigOption).where(
            ConfigOption.key == system_options.key,
        ).with_for_update(read=True))
        if record is None:
            raise ValueError("系统配置尚未初始化")
        yield system_options.resolve(dict(record.value or {}))["document_model_concurrency"]


def _fields(record: ConfigOption) -> list[dict[str, Any]]:
    return list((record.params or {}).get("fields") or [])


def normalize_option_value(field: dict[str, Any], value: Any) -> Any:
    if field.get("type") == "positive_int":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError("并发数必须是正整数")
        text_value = str(value).strip()
        if not text_value.isascii() or not text_value.isdecimal() or int(text_value) <= 0:
            raise ValueError("并发数必须是正整数")
        return int(text_value)
    if field.get("type") == "list[str]":
        if not isinstance(value, list):
            raise ValueError("配置值必须是列表")
        if not all(isinstance(item, str) for item in value):
            raise ValueError("配置值必须是字符串列表")
        return value
    if field.get("type") == "boolean":
        if isinstance(value, bool):
            return value
        text_value = str(value or "").strip().lower()
        if text_value in {"true", "1", "yes", "on"}:
            return True
        if text_value in {"false", "0", "no", "off", ""}:
            return False
        raise ValueError("配置值必须是布尔值")

    normalized = str(value or "").strip()
    if field.get("type") == "url" and normalized:
        return str(_URL_ADAPTER.validate_python(normalized))
    if field.get("type") == "ocr_engine" and normalized:
        from yuxi.knowledge.parser.capabilities import get_ocr_engine_ids

        if normalized not in {"disable", *get_ocr_engine_ids()}:
            raise ValueError(f"不支持的默认 OCR 引擎: {normalized}")
    if field.get("type") == "pdf_parse_mode" and normalized:
        if normalized not in {"ocr", "model"}:
            raise ValueError(f"不支持的默认识别方式: {normalized}")
    return normalized


async def _load_cached_value(key: str) -> dict[str, Any] | None:
    try:
        redis = await get_async_redis_client()
        raw = await redis.get(f"{OPTION_CACHE_PREFIX}{key}")
        value = json.loads(raw) if raw else None
        return value if isinstance(value, dict) else None
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to load option cache {key}: {exc}")
        return None


async def _load_cache_version(key: str) -> str | None:
    try:
        redis = await get_async_redis_client()
        await redis.set(f"{OPTION_CACHE_VERSION_PREFIX}{key}", "0", nx=True)
        return str(await redis.get(f"{OPTION_CACHE_VERSION_PREFIX}{key}") or "0")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to load option cache version {key}: {exc}")
        return None


async def _save_cached_value(key: str, value: dict[str, Any], expected_version: str | None) -> None:
    if expected_version is None:
        return
    try:
        redis = await get_async_redis_client()
        version_key = f"{OPTION_CACHE_VERSION_PREFIX}{key}"
        await redis.eval(
            """
            if redis.call('GET', KEYS[1]) == ARGV[1] then
                return redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
            end
            return nil
            """,
            2,
            version_key,
            f"{OPTION_CACHE_PREFIX}{key}",
            expected_version,
            json.dumps(value, ensure_ascii=False),
            OPTION_CACHE_TTL_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to save option cache {key}: {exc}")


def _mask_sensitive_value(value: str) -> str:
    if len(value) == 1:
        return "*******"
    if len(value) <= 4:
        return f"{value[0]}*******{value[-1]}"
    return f"{value[:2]}*******{value[-2:]}"
