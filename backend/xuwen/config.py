"""xuwen 的配置入口。

使用 pydantic-settings 从 `.env` 与环境变量加载所有可配置项。
所有跨模块的常量都应该走 Settings，不允许在业务代码里硬编码。
"""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from xuwen.content_i18n import content_text
from xuwen.core.errors import ConfigError
from xuwen.error_i18n import error_text
from xuwen.prompt_language import language_scope

RelationshipType = Literal["friend", "lover", "family", "colleague", "custom"]
WebSearchProvider = Literal["tavily", "searxng"]
RerankMode = Literal["auto", "always", "never"]
CrossRerankProtocol = Literal["jina", "dashscope"]
ChunkingStrategy = Literal["fixed", "adaptive"]
ChatApiProtocol = Literal["chat_completions", "responses"]
ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "null"]

# 关系类型到自然语言描述的默认映射（仅在用户未自定义 RELATIONSHIP_DESCRIPTION 时使用）
_RELATIONSHIP_DEFAULTS: dict[RelationshipType, str] = {
    "friend": "Friend",
    "lover": "Romantic partner",
    "family": "Family member",
    "colleague": "Colleague",
    "custom": "",  # custom 必须由用户填写 RELATIONSHIP_DESCRIPTION
}


class LanguageSettings(BaseSettings):
    """Language defaults can be loaded before CLI help without validating API settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    xuwen_language: Literal["en", "zh-CN"] = Field(
        default="en",
        description="后端默认语言及主动消息语言：en 或 zh-CN；CLI --language 优先",
    )


class Settings(LanguageSettings):
    """xuwen 运行时配置。"""

    # ----- 应用元数据 -----
    app_name: str = Field(default="Afterglow", description="前端与 API 元数据中展示的应用名")
    app_slogan: str = Field(
        default="把曾经对你好的话，续成往后的陪伴",
        description="副标题文案",
    )
    app_timezone: str = Field(
        default="Asia/Shanghai",
        description="传给模型的真实当前时区，使用 IANA 名称，例如 Asia/Shanghai",
    )

    # ----- 身份 -----
    self_name: str = Field(default="", description="你（用户）的名字")
    self_uid: str = Field(
        default="",
        description=(
            "你的主 UID（QQ 为 u_xxx，微信为 wxid_xxx）；"
            "也支持逗号分隔多个 UID（跨平台 / 跨账号场景），等价于 SELF_UIDS。"
        ),
    )
    friend_name: str = Field(default="", description="对方（需要模仿的人）的名字")
    friend_uid: str = Field(
        default="",
        description=(
            "对方的主 UID（QQ 为 u_xxx，微信为 wxid_xxx）；"
            "也支持逗号分隔多个 UID（跨平台 / 跨账号场景），等价于 FRIEND_UIDS。"
        ),
    )
    # 同一个人可能在多个平台 / 多个账号上聊天（QQ uid + 微信 wxid + 小号等），
    # 把所有 UID 都列进来，import 时会被视为同一个人。
    # 推荐直接在 SELF_UID 里用逗号分隔多个 UID；本字段是历史兼容字段，效果等同。
    # 注：NoDecode 让 pydantic-settings 跳过对 .env 字符串值的 JSON 预解码，
    # 把原始字符串直接交给下方 _split_aliases validator 处理；
    # 否则 list[str] 字段从 .env 加载时会先 json.loads(value) → 普通逗号串报错。
    self_uids: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="兼容字段：你（用户）的全部 UID 列表，推荐直接在 SELF_UID 里逗号分隔。",
    )
    friend_uids: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="兼容字段：对方的全部 UID 列表，推荐直接在 FRIEND_UID 里逗号分隔。",
    )
    # 别名：朋友间互相称呼时经常会用真名/网名/昵称/外号；都列在这里，
    # cleaner / retriever / prompt 都会识别这些是同一个人。
    # .env 里用逗号分隔：SELF_ALIASES=小明,Mike,明哥
    self_aliases: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="你（用户）的别名列表，用于 cleaner/retriever 识别同一个人。",
    )
    friend_aliases: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="对方的别名列表，包括真名/网名/昵称/外号。",
    )

    # ----- 关系与模板 -----
    relationship_type: RelationshipType = "friend"
    relationship_description: str = Field(
        default="", description="自定义关系描述，仅 custom 时必填"
    )
    persona_template: str = Field(
        default="xuwen",
        description="内置模板名（xuwen/friend/lover/family/colleague），或 .md.j2 文件绝对路径",
    )
    prompt_template_dir: Path | None = Field(
        default=None,
        description="可选：完全覆盖内置模板目录",
    )

    # ----- LLM（OpenAI 兼容）-----
    openai_api_key: SecretStr = Field(default=SecretStr(""))
    openai_base_url: str = "https://api.openai.com/v1"
    chat_model: str = "gpt-4o-mini"
    chat_api_protocol: ChatApiProtocol = "chat_completions"
    chat_timeout_seconds: float = 60.0
    llm_reasoning_effort: ReasoningEffort = "null"

    # ----- 联网检索（默认关闭）-----
    # 后端在调用主模型前可选查询 Tavily / SearXNG，并把摘要注入 prompt。
    # 这会把本轮查询文本发给你配置的搜索服务；不开启时完全不联网。
    web_access_enabled: bool = False
    web_search_provider: WebSearchProvider = "tavily"
    web_search_base_url: str = "https://api.tavily.com"
    web_search_api_key: SecretStr = Field(default=SecretStr(""))
    web_search_max_results: int = 5
    web_search_timeout_seconds: float = 8.0
    web_search_language: str = "zh-CN"
    # 用户消息里包含 URL 时，是否由后端读取网页正文并注入 prompt。
    # 仍受 WEB_ACCESS_ENABLED 总开关控制；默认开启是为了让“看看这个链接”可用。
    web_fetch_enabled: bool = True
    web_fetch_timeout_seconds: float = 8.0
    web_fetch_max_urls: int = 2
    web_fetch_max_redirects: int = 3
    web_fetch_max_bytes: int = 512 * 1024
    web_fetch_max_chars: int = 6000

    # ----- 生活时间线小模型（OpenAI 兼容，可留空复用主 LLM）-----
    life_api_url: str = ""
    life_api_key: SecretStr = Field(default=SecretStr(""))
    life_model: str = ""
    life_temperature: float = 0.35
    life_max_tokens: int = 1500
    life_timeout_seconds: float = 30.0
    # 最长多久让 life 模型重新判断一次当前状态。0 = 只按 next_update_at / 用户打断触发。
    life_update_interval_minutes: int = 60
    # 生活状态可建议延迟回复；这里限制实际 sleep 上限，避免请求被模型拖太久。
    life_max_reply_delay_seconds: int = 45
    # availability=sleeping 时的最小回复延迟兜底。
    # 即使模型忘记给延迟，sleeping 也至少这个秒数（更像被叫醒迷糊回的节奏）。
    # 设为 0 关闭兜底。
    life_sleeping_min_reply_delay_seconds: int = 8
    # 主模型在回复中输出 <life-event>自然语言事件</life-event> 时，
    # 后端异步交给 Life 模型归一化并写入状态，再从对外回复中剥离标记。
    # 旧 <life-update> 仍会被识别，但同样经过 Life 模型，不再直接 patch。
    # 关闭时仍兜底过滤标记块，避免前端看到。
    life_marker_update_enabled: bool = True

    # 模型有时会输出库里没有的 sticker 名字。默认开启重试：检测到所有 sticker
    # 都不存在时，追加一条 system 提示让主模型重新生成一次回复。
    # 仅非流式生效（流式已发出的 chunk 没法回收）；失败 1 次后回退到短句兜底。
    sticker_reject_retry: bool = True

    # ----- 流式输出策略 -----
    # 默认关闭真流式：Afterglow 模拟"真人朋友在 IM 里发消息"，真人不会逐字蹦出，
    # 应该一次性出现完整一条。stream=true 请求仍按 OpenAI SSE 协议返回，但内部
    # 一次性生成完整文本，然后包装成单个 content chunk 发出（即"假流式"）。
    # 想恢复真流式（调试 / 测试）可设为 true。
    response_streaming_enabled: bool = False

    # 长会话压缩只影响模型上下文；原始聊天和长期关系记忆仍由各自系统保存。
    conversation_summary_enabled: bool = True
    conversation_summary_trigger_chars: int = Field(default=16_000, ge=1)
    conversation_summary_trigger_messages: int = Field(default=40, ge=2)
    conversation_summary_keep_messages: int = Field(default=16, ge=1)
    conversation_summary_recent_chars: int = Field(default=8_000, ge=1)
    conversation_summary_max_chars: int = Field(default=3_000, ge=1)
    conversation_summary_batch_chars: int = Field(default=12_000, ge=256)
    conversation_summary_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)

    # ----- 版本更新检查 -----
    # 默认开启：后端启动时一次性调用 update_check_url 查询最新发布版本。
    # 结果通过 /info 接口的 update 字段对外暴露，前端可据此显示升级提示。
    # 设为 false 即完全静默（CI / 离线场景）。
    # 后续要重新检查由前端"立即检查"按钮（POST /info/check-update）触发；
    # 请求只会 GET 一个公开 URL，不传任何身份 / 配置 / API key。
    update_check_enabled: bool = True
    update_check_url: str = "https://api.github.com/repos/kldhsh123/Afterglow/releases/latest"
    update_check_timeout_seconds: float = 8.0

    # ----- 视觉理解（vision / VLM）-----
    # 总开关。默认关闭，避免新用户配置出错。
    vision_enabled: bool = False
    # 主对话模型是否原生支持视觉（OpenAI multimodal 格式）。
    # - true：图片直接转发到主 LLM（要求主模型是 GPT-4o / Qwen-VL / Gemini 等 VLM）
    # - false：先调下面的 VISION_MODEL 把图片转成文字描述，再以纯文本发给主模型
    chat_model_supports_vision: bool = False
    # 当主模型不支持视觉时使用的 VLM（OpenAI 兼容）
    vision_api_url: str = ""
    vision_api_key: SecretStr = Field(default=SecretStr(""))
    vision_model: str = "qwen-vl-plus"
    vision_describe_prompt: str = (
        "Describe the image objectively in one or two sentences. Do not invent details."
    )
    vision_timeout_seconds: float = 15.0
    # 单张图片最大字节（base64 解码后）；超过会被拒绝
    vision_max_image_bytes: int = 8 * 1024 * 1024  # 8MB
    # 图片文件持久化目录（base64 原图按 sha256 文件名存盘）
    image_data_dir: Path = Path(".data/images")

    # ----- Embedding -----
    embedding_api_url: str = "https://maas-api.cn-huabei-1.xf-yun.com/v2"
    embedding_api_key: SecretStr = Field(default=SecretStr(""))
    embedding_model: str = "xop3qwen8bembedding"
    embedding_dim: int = 4096
    embedding_timeout_seconds: float = 60.0
    # 请求格式：array = OpenAI 标准（input 是 string[]，一次多条）
    #         single = 单条模式（input 是 string，一次只能一条），兼容 Gitee AI 等
    embedding_input_mode: Literal["array", "single"] = "array"
    # 单次请求最多包含的文本数；single 模式下强制为 1
    embedding_batch_size: int = 25
    # Embedding API 最大并发请求数。只限制同时在飞的 HTTP 请求，不等价于每分钟限速。
    embedding_max_concurrency: int = 20
    # Embedding API 每分钟最多发起多少个 HTTP 请求。0 = 不主动限速。
    embedding_max_requests_per_minute: int = 0
    # 是否在请求体中带 encoding_format="float"，OpenAI 原生支持但部分网关会拒绝
    embedding_include_encoding_format: bool = True
    # 是否在请求体中带 dimensions=EMBEDDING_DIM，告诉上游显式输出指定维度。
    # 支持 MRL 的服务（OpenAI text-embedding-3 / DashScope text-embedding-v4 /
    # Qwen3-Embedding 兼容网关等）必须发这个字段，否则会用上游默认（常被降到 1024）。
    # 极少数老网关不识别该字段会 400；遇到这种情况关掉本开关并把 EMBEDDING_DIM
    # 设成上游默认值即可。
    embedding_send_dimensions: bool = True
    # 429 / 5xx / 网络错误的重试次数（含首次）。默认 8 = 首次 + 7 次重试
    embedding_retry_attempts: int = 8
    # 重试单次等待上限（秒）。指数退避从 1s 起步，翻倍但不超过此值
    embedding_retry_max_wait_seconds: float = 10.0
    # 导入时 embedding 请求连续失败多少次判定为系统性故障并终止（最小按 1 处理）。
    # 偶发失败（内容审查/超长输入/单批异常）只跳过该批继续，任何成功请求都清零计数。
    embedding_max_consecutive_failures: int = 3

    # ----- 存储路径 -----
    lance_db_path: Path = Path(".data/lancedb")
    # LanceDB merge_insert 单批写入行数。值越小单批占用内存越少，但写库更慢。
    # "Spill has sent an error" 一般是表维度与 EMBEDDING_DIM 不一致，调小本项无效。
    lance_upsert_batch_size: int = 128
    # 表行数低于此值时不建向量索引（暴力扫描更快）；导入完成后会调 ensure_vector_indices
    # 检测每张表是否过了阈值。0 = 永远不自动建索引（只能手动 cli index 触发）。
    # 实测 3072/4096 维 embedding 全表扫描的盈亏平衡点：~1000 行（暴力扫描 ~150ms，
    # IVF_FLAT 索引 ~30ms）。把阈值压到 1000 让 dialogue_windows/response_pairs 这类
    # 中小表也能走索引；更小的表（如 live_messages ~几十行）继续暴力扫描。
    lance_index_min_rows: int = 1000
    persona_data_dir: Path = Path(".data/persona")
    mcqq_memory_import_enabled: bool = False
    analysis_data_dir: Path = Path(".data/analysis")

    # ----- 本地 API 守卫 -----
    # 默认强制后端 API 鉴权。只有 /healthz 保持公开，方便容器/反代做存活检查。
    api_auth_required: bool = True
    xuwen_api_key: SecretStr | None = None

    # ----- 配置 WebUI（小白向导）-----
    # 默认关闭。开启后会在主进程下挂载 /config 子应用，提供小白向导式配置 UI：
    # 读写 .env、连通性测试、上传聊天记录并触发导入、查看导入进度等。
    # 配置 UI 自带一个 setup token（首次启动时未配置 XUWEN_API_KEY 也能用），
    # 该 token 仅用于鉴权配置 UI 的请求，不能访问 /v1 / /memory 等业务路由。
    config_ui_enabled: bool = False
    config_ui_path_prefix: str = "/config"
    # 仅允许来自本机的请求访问配置 UI（基于 request.client.host 判断）。
    # 默认 true：避免把配置面板暴露到公网；要远程访问请走 SSH 隧道或反代加 IP 白名单。
    config_ui_localhost_only: bool = True
    # 配置 UI 的临时访问 token。留空时进程启动会生成一次性随机 token 打到 stdout。
    # 通过 .env 显式配置后会优先使用该值，重启不变。
    config_ui_setup_token: SecretStr | None = None
    # 上传聊天记录的暂存目录
    config_ui_uploads_dir: Path = Path(".data/uploads")

    # ----- PII 脱敏 -----
    enable_pii_redaction: bool = True
    pii_rules_path: Path | None = None

    # ----- 切分参数 -----
    chunking_strategy: ChunkingStrategy = "fixed"
    session_gap_minutes: int = 30
    window_size: int = 12
    window_overlap: int = 3
    single_context_before: int = 6
    single_context_after: int = 2
    single_context_max_chars: int = 600
    adaptive_chunk_model_enabled: bool = False
    adaptive_chunk_api_url: str = ""
    adaptive_chunk_api_key: SecretStr = Field(default=SecretStr(""))
    adaptive_chunk_model: str = ""
    adaptive_chunk_temperature: float = 0.0
    adaptive_chunk_max_tokens: int = 900
    adaptive_chunk_timeout_seconds: float = 60.0
    adaptive_chunk_max_messages_per_call: int = 80
    adaptive_chunk_target_chars: int = 700
    adaptive_chunk_max_chars: int = 1400
    adaptive_chunk_min_turns: int = 3
    adaptive_chunk_overlap_turns: int = 2
    adaptive_chunk_soft_gap_minutes: int = 8
    # 模型 adaptive 切分时的会话并发数。0 = 按 fallback 链推断：
    #   - 复用打标模型（未配 ADAPTIVE_CHUNK_API_URL + 配了 LABEL_API_KEY）→ 取 LABEL_MAX_CONCURRENCY
    #   - 否则用默认 4
    # >0 时强制使用该值，覆盖 fallback。
    adaptive_chunk_max_concurrency: int = 0
    # 模型切分结果缓存（JSONL）。中断重跑 / 重复导入时命中即跳过小模型调用；
    # key 含模型名与切分参数，换配置自然失效。删除该文件即重置缓存。
    adaptive_chunk_cache_path: Path = Path(".data/ingestion/adaptive_chunk_cache.jsonl")

    # ----- 关系分析（显式离线任务；留空复用主聊天模型）-----
    analysis_api_url: str = ""
    analysis_api_key: SecretStr = Field(default=SecretStr(""))
    analysis_model: str = ""
    # 块级提取可用轻量模型；最终关系阶段、人格报告、生活画像和实验画像由该模型归并。
    analysis_final_api_url: str = ""
    analysis_final_api_key: SecretStr = Field(default=SecretStr(""))
    analysis_final_model: str = ""
    analysis_temperature: float = 0.3
    analysis_max_tokens: int = 6000
    analysis_final_max_tokens: int = 6000
    analysis_timeout_seconds: float = 120.0
    analysis_block_char_budget: int = 10_000
    analysis_max_concurrency: int = 3
    analysis_request_interval_seconds: float = 0.0
    # 是否让分析模型解释双方每次重新开聊的动机和时间原因。
    analysis_proactive_enabled: bool = True
    # 单批交给最终分析模型的开聊记录数；较小可降低 JSON 截断概率。
    analysis_proactive_batch_size: int = Field(default=4, ge=1, le=12)
    # 主动开聊原因分析的批次并发数；每批最多包含 12 次开聊。
    analysis_proactive_max_concurrency: int = Field(default=4, ge=1)
    # 是否把关系分析中的作息、饮食、活动和忙闲习惯提供给生活时间线模型。
    analysis_life_context_enabled: bool = False
    # 是否把去证据的普通人格画像提供给主聊天模型；默认关闭。
    analysis_personality_prompt_enabled: bool = False
    # 生成侧总开关。关闭时 prompt 不含实验指令，且不创建 experimental 目录。
    analysis_experimental_enabled: bool = False
    # 是否把经过压缩和去证据处理的实验性结论提供给主聊天模型；默认关闭。
    analysis_experimental_prompt_enabled: bool = False

    # ----- 检索参数 -----
    response_pair_top_k: int = 24
    friend_top_k: int = 32
    window_top_k: int = 16
    history_image_top_k: int = 8
    live_top_k: int = 12
    final_context_k: int = 12
    rrf_k: int = 60
    # 单轮完整记忆检索（改写、向量化、召回和重排）的总时间预算。
    retrieval_timeout_seconds: float = 15.0
    # 每路向量召回的 overfetch 倍数：实际 limit = top_k × retrieval_overfetch。
    # 下游 _filter_xxx_rows 会丢弃 low_signal / echo / 无 friend 信号窗口（~20-40%），
    # 跨 query rewrite variant 还要去重，retrieval_overfetch 是给这些损耗的余量。
    # 默认 3 按"中库 + 可能开 query rewrite"留安全余量；按规模调：
    # - 小库（< 10k 行，不开 query rewrite）：可降到 2，单次 vector_search 砍 30%
    # - 中库（10k-100k）：保持 3
    # - 大库（100k+ IVF_HNSW_SQ）：4-6，limit 大让 HNSW ef_search 更深，召回率提升 5-15%
    retrieval_overfetch: int = 3
    recency_half_life_days: float = 30.0
    recency_max_boost: float = 0.15
    warmth_boost: float = 0.12
    live_source_weight: float = 1.08
    history_source_weight: float = 1.0
    history_image_source_weight: float = 0.75
    ai_generated_source_weight: float = 0.25
    # false：ai_generated 只在同一 conversation_id 内参与语义检索；
    # true：允许 AI 生成回复跨会话长期累积并参与 live 语义检索。
    ai_generated_long_term_enabled: bool = False
    # 可选：检索前用小模型把短句/口语 query 改写成更适合召回的多个查询。
    query_rewrite_enabled: bool = False
    query_rewrite_api_url: str = ""
    query_rewrite_api_key: SecretStr = Field(default=SecretStr(""))
    query_rewrite_model: str = ""
    query_rewrite_temperature: float = 0.0
    query_rewrite_max_tokens: int = 240
    query_rewrite_max_variants: int = 3
    query_rewrite_timeout_seconds: float = 30.0
    # 可选：RRF 召回后调用小模型对候选记忆语义重排。
    rerank_enabled: bool = False
    rerank_mode: RerankMode = "auto"
    rerank_api_url: str = ""
    rerank_api_key: SecretStr = Field(default=SecretStr(""))
    rerank_model: str = ""
    rerank_temperature: float = 0.0
    rerank_max_tokens: int = 1200
    rerank_top_k: int = 28
    rerank_min_candidates: int = 16
    rerank_timeout_seconds: float = 30.0
    rerank_weight: float = 0.55
    rerank_max_same_session: int = 3

    # ----- Cross-encoder reranker（可选，专用粗排模型）-----
    # 设计：RRF 召回 → cross-encoder 粗排（28 砍到 16）→ LLM 精排（rerank）→ 注入 prompt。
    # 与上面的 RERANK_*（LLM as-reranker）互补，不是替换关系：
    #   - cross-encoder 擅长"语义相关性"，几十 ms 内对 50 个候选打分
    #   - LLM 精排擅长"风格 / 证据 / response_pair 优先级"语义判断
    # 二者都可独立开关：全关 = 纯 RRF；只开 cross = 纯检索精度；
    # 只开 LLM = 现状；两个都开 = 两阶段，质量上限最高。
    cross_rerank_enabled: bool = False
    # jina：Jina / 讯飞 / Cohere v2 / 自建 bge-reranker 服务都用这种
    # dashscope：阿里 DashScope text-rerank 原生 API（不是 OpenAI 兼容端点）
    cross_rerank_protocol: CrossRerankProtocol = "jina"
    cross_rerank_api_url: str = ""
    cross_rerank_api_key: SecretStr = Field(default=SecretStr(""))
    cross_rerank_model: str = ""
    # 从 RRF 池里拿多少候选给 cross-encoder 粗排（一般 32-64）
    cross_rerank_input_k: int = 48
    # 粗排后保留多少给 LLM 精排（应 >= FINAL_CONTEXT_K，否则精排没意义）
    cross_rerank_top_n: int = 16
    cross_rerank_timeout_seconds: float = 5.0

    # ----- 本轮互动决策小模型（默认关闭；留空复用 LIFE_* 配置）-----
    # 规则层会先给出稳定保守的判断；开启后，小模型只负责补充意图、语气和检索重点。
    # 安全/沉默/要图/表情等硬规则不会被小模型降级覆盖。
    response_policy_model_enabled: bool = False
    response_policy_api_url: str = ""
    response_policy_api_key: SecretStr = Field(default=SecretStr(""))
    response_policy_model: str = ""
    response_policy_temperature: float = 0.2
    response_policy_max_tokens: int = 260
    response_policy_timeout_seconds: float = 8.0

    # ----- 定时任务提取小模型（默认关闭）-----
    # 主聊天模型仅需在回复里输出 <schedule-hint>明天早上7点叫我起床</schedule-hint>，
    # 流结束后这个小模型负责把自然语言时间→结构化 ScheduleTask（ISO 8601 + RRULE）。
    # 留空时复用 LABEL_*，再回退到 RESPONSE_POLICY_*/LIFE_*/主 LLM。
    # 失败/超时/解析错误时不附 schedule_tasks 字段，不影响主回复。
    schedule_extract_enabled: bool = False
    schedule_api_url: str = ""
    schedule_api_key: SecretStr = Field(default=SecretStr(""))
    schedule_model: str = ""
    schedule_temperature: float = 0.1
    schedule_max_tokens: int = 400
    schedule_timeout_seconds: float = 60.0
    # 单轮最多解析的 hint 数量，防止主模型刷屏导致小模型成本失控
    schedule_max_hints_per_turn: int = 5
    # 整批解析的总超时（秒），到点未完成则 fail-open 返回空列表。
    # 避免小模型 endpoint 慢/不通时阻塞主回复（Finding 6）。
    schedule_extract_timeout_seconds: float = 10.0

    # ----- 沉默响应（决策层判断本轮不应回复时返回的内容）-----
    # content 字段放一个明确的 sentinel，让标准 OpenAI 客户端也能区分
    # "AI 主动选择不说话" 和 "网络异常 / 空回复"；Afterglow 客户端仍可读 policy.should_reply。
    silence_response_sentinel: str = "[silent]"
    # finish_reason 默认仍用扩展值 "silenced"；严格 enum 校验的 OpenAI SDK 可改为 "stop"。
    silence_finish_reason: Literal["silenced", "stop"] = "silenced"
    # AI 自主沉默：是否允许主模型在低风险场景输出 sentinel 主动"不回"。
    # 关闭后 prompt 不再注入沉默出口、即使模型违规输出 sentinel 也按普通文本处理；
    # unsafe / 规则层 silence 等硬边界与本开关无关，始终由规则层独立控制。
    ai_silence_enabled: bool = True

    # ----- 主动聊天（默认关闭）-----
    # 学习历史中 TA 主动开聊的时间、间隔、上下文和开场类型；运行时只做
    # 可解释打分与防打扰门控，真正内容仍复用 /v1/companion/proactive。
    proactive_enabled: bool = False
    # 识别“主动开启一轮聊天”时，相邻 session 至少需要沉默多久。
    proactive_learning_min_gap_minutes: int = 120
    # 运行时分数阈值。分数低于阈值时不触发主动消息。
    proactive_score_threshold: float = 0.55
    # 外部调度器/前端轮询建议间隔。当前后端不强制自动投递。
    proactive_check_interval_seconds: int = 900
    # 最近会话未空闲到这个时长时，不主动发起。
    proactive_min_idle_minutes: int = 180
    # 每个 conversation_id 每日最多主动发起次数。
    proactive_max_per_day: int = 1
    # 安静时段，支持跨午夜，例如 23:30-08:30；留空关闭。
    proactive_quiet_hours: str = "00:00-08:30"
    # life 判断正在忙/睡/离开时跳过主动发起。
    proactive_skip_when_life_busy: bool = True
    # 老数据缺少 proactive_profile.json 时，从最近多少个 dialogue_windows 兜底重建。
    proactive_profile_window_limit: int = 10_000
    # 保存在 .data/persona/proactive_audit.jsonl 的最近审计记录内存窗口。
    proactive_audit_max_records: int = 200
    # 主动开场最近上下文文件缓存。它不是长期记忆，只保存每个 caller/conversation
    # 最近少量消息，方便主动开场找一个具体但不泄露风格的可聊话题钩子。
    proactive_context_cache_enabled: bool = True
    proactive_context_cache_max_items: int = 40
    proactive_context_cache_prompt_items: int = 12
    proactive_context_cache_max_text_chars: int = 240

    # ----- /v1/responses 服务端缓存 -----
    # OpenAI Responses API 通过 previous_response_id 找回上一轮上下文；
    # Afterglow 用进程内 LRU 缓存 response_id → conversation_id 的映射。
    responses_store_capacity: int = 512

    # ----- 回写 -----
    writeback_enabled: bool = True
    writeback_queue_size: int = 1000
    # 每个会话累积多少轮才批量向量化 + 入库。默认 8 轮（= 16 条消息），
    # 在此之前的轮次只在内存里；服务重启或调用 stop(drain=True) 时强制 flush。
    writeback_batch_turns: int = 8
    # 兜底定时器：若某个会话超过这个秒数没新消息且 pending 非空，则强制 flush
    writeback_flush_interval_seconds: int = 300
    # 是否对回写文本做向量化。
    # - true：批量入库时调 embedding API（每 batch_turns 一次请求）
    # - false：所有 live_messages 用零向量入库（最省 API，但 live 不参与向量召回）
    writeback_vectorize: bool = True

    # ----- 调试端点 -----
    # /debug/* 是否开放（暴露 LanceDB 统计、调用延迟分布、配置快照）。
    # 默认关闭；需要诊断时显式开启，避免默认暴露运行时统计和模型链路信息。
    debug_endpoints_enabled: bool = False
    # 是否在模型请求链路调试记录里保存完整 prompt/response 文本。
    # 默认关闭：只保存 chars/preview，避免内存占用和聊天原文暴露。
    debug_model_full_payloads_enabled: bool = False
    # 每类调用的环形缓冲容量
    metrics_capacity: int = 100

    # ----- 表情包 -----
    sticker_data_dir: Path = Path(".data/stickers")
    # AI 能选用的最大表情包数（避免 prompt 太长）
    sticker_max_for_ai: int = 30
    # 单张表情包的最大字节
    sticker_max_image_bytes: int = 2 * 1024 * 1024  # 2MB

    # ----- 语义标签（小模型打 mood / topic / importance）-----
    # 默认关闭，要主动开。开启后所有 chunk 都会被小模型过一遍打标。
    # 标签只作为软信号（命中加权 + 主动筛选），未命中不影响向量召回。
    labeling_enabled: bool = False
    # 默认指向智谱 GLM-4-Flash（免费）；也可改任意 OpenAI 兼容 endpoint
    label_api_url: str = "https://open.bigmodel.cn/api/paas/v4"
    label_api_key: SecretStr = Field(default=SecretStr(""))
    label_model: str = "glm-4-flash"
    label_timeout_seconds: float = 30.0
    # 单次 LLM 调用最多塞几条消息（受小模型上下文窗口与可靠性影响）
    label_batch_size: int = 8
    # 打标 API 最大并发批次数。1 = 上一批处理完再下一批；GLM-4-Flash 并发 20 可设 15。
    label_max_concurrency: int = 1
    # 打标 API 请求发起间隔（秒）。>0 时即使并发较高，也会错开发起时间以降低 429 风险。
    label_request_interval_seconds: float = 0.0
    # 累积多少条 chunk 触发一次打标周期
    label_flush_after_n: int = 20
    # 兜底定时器：超过 N 秒未活动则强制 flush
    label_flush_interval_seconds: int = 300
    # 离线增量：true 时永远只标"还没标过的"chunk
    label_incremental: bool = True
    # 单条 chunk 在 prompt 里展示的最大字符数（防止单条爆 token）
    label_max_chars_per_message: int = 200
    # mood 枚举词表（逗号分隔）。留空使用内置 8 个；用户可自由扩展
    label_mood_vocab: str = ""

    # ===== 校验 =====

    @field_validator("config_ui_path_prefix")
    @classmethod
    def _check_config_ui_prefix(cls, v: str) -> str:
        """禁止根 / 空前缀，并禁止跟主 API 业务路由前缀冲突。

        若允许 `/` 或 ``，主鉴权中间件里 `path.startswith(prefix + "/")` 会对
        所有路径成立，整个 /v1 / /memory 等业务路由都会被当作配置 UI 放行，
        相当于关闭主鉴权。

        若允许 `/v1` 等业务前缀，主鉴权同样会放行 `/v1/chat/completions`
        这些注册更早的业务路由，请求最终命中业务 endpoint 时已经跳过了
        XUWEN_API_KEY 校验。
        """
        # 主 API 已经注册的路由前缀；CONFIG_UI 不能跟它们撞
        reserved = {
            "/v1",
            "/memory",
            "/healthz",
            "/readyz",
            "/info",
            "/debug",
            "/images",
            "/setup",
            "/documents",
            "/stickers",
            "/companion",
        }
        if not v or not isinstance(v, str):
            raise ValueError(error_text("CONFIG_UI_PATH_PREFIX must not be empty"))
        stripped = v.strip()
        if stripped in ("", "/"):
            raise ValueError(
                error_text(
                    "CONFIG_UI_PATH_PREFIX must not be / or empty, as this would bypass main API authentication"
                )
            )
        if not stripped.startswith("/"):
            raise ValueError(
                error_text("CONFIG_UI_PATH_PREFIX must start with /, for example /config")
            )
        normalized = stripped.rstrip("/") or stripped
        # 不仅拒绝精确匹配，还要拒绝 reserved 的子路径：
        # 如 /v1/chat 仍会让 path.startswith("/v1/chat/") 放行 /v1/chat/completions
        # 这一类已注册的业务路由，依旧能绕过 XUWEN_API_KEY 校验
        for r in reserved:
            if normalized == r or normalized.startswith(r + "/"):
                raise ValueError(
                    error_text(
                        "CONFIG_UI_PATH_PREFIX must not be under the main API prefix {p0}: {p1} would bypass XUWEN_API_KEY for those routes. Use /config or a separate path such as /admin or /setup-ui.",
                        p0=r,
                        p1=normalized,
                    )
                )
        return normalized

    @field_validator("window_overlap")
    @classmethod
    def _check_overlap(cls, v: int, info: object) -> int:
        # window_overlap 不能 >= window_size，否则窗口无法前进
        if v < 0:
            raise ValueError(error_text("window_overlap must be >= 0"))
        return v

    @field_validator("embedding_dim")
    @classmethod
    def _check_dim(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(error_text("embedding_dim must be a positive integer"))
        return v

    @field_validator("embedding_max_concurrency")
    @classmethod
    def _check_embedding_concurrency(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(error_text("embedding_max_concurrency must be a positive integer"))
        return v

    @field_validator("embedding_max_requests_per_minute")
    @classmethod
    def _check_embedding_rate_limit(cls, v: int) -> int:
        if v < 0:
            raise ValueError(error_text("embedding_max_requests_per_minute must be >= 0"))
        return v

    @field_validator("label_max_concurrency")
    @classmethod
    def _check_label_concurrency(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(error_text("label_max_concurrency must be a positive integer"))
        return v

    @field_validator("label_request_interval_seconds")
    @classmethod
    def _check_label_interval(cls, v: float) -> float:
        if v < 0:
            raise ValueError(error_text("label_request_interval_seconds must be >= 0"))
        return v

    @field_validator(
        "query_rewrite_temperature",
        "rerank_temperature",
        "adaptive_chunk_temperature",
        "analysis_temperature",
    )
    @classmethod
    def _check_small_model_temperature(cls, v: float) -> float:
        if not 0 <= v <= 2:
            raise ValueError(error_text("Small-model temperature must be between 0 and 2"))
        return v

    @field_validator("rerank_weight")
    @classmethod
    def _check_rerank_weight(cls, v: float) -> float:
        if not 0 <= v <= 1:
            raise ValueError(error_text("rerank_weight must be between 0 and 1"))
        return v

    @field_validator(
        "single_context_max_chars",
        "adaptive_chunk_max_tokens",
        "adaptive_chunk_max_messages_per_call",
        "adaptive_chunk_target_chars",
        "adaptive_chunk_max_chars",
        "adaptive_chunk_min_turns",
        "adaptive_chunk_overlap_turns",
        "adaptive_chunk_soft_gap_minutes",
        "adaptive_chunk_max_concurrency",
        "analysis_max_tokens",
        "analysis_final_max_tokens",
        "analysis_block_char_budget",
        "analysis_max_concurrency",
        "query_rewrite_max_tokens",
        "query_rewrite_max_variants",
        "rerank_max_tokens",
        "rerank_top_k",
        "rerank_min_candidates",
        "rerank_max_same_session",
        "cross_rerank_input_k",
        "cross_rerank_top_n",
    )
    @classmethod
    def _check_positive_tuning_ints(cls, v: int) -> int:
        if v < 0:
            raise ValueError(error_text("Integer tuning parameters must be >= 0"))
        return v

    @field_validator(
        "chat_timeout_seconds",
        "life_timeout_seconds",
        "vision_timeout_seconds",
        "embedding_timeout_seconds",
        "adaptive_chunk_timeout_seconds",
        "retrieval_timeout_seconds",
        "query_rewrite_timeout_seconds",
        "rerank_timeout_seconds",
        "cross_rerank_timeout_seconds",
        "response_policy_timeout_seconds",
        "schedule_timeout_seconds",
        "label_timeout_seconds",
        "analysis_timeout_seconds",
    )
    @classmethod
    def _check_model_timeout(cls, v: float) -> float:
        if not math.isfinite(v) or v <= 0:
            raise ValueError(error_text("Model timeout must be a finite positive number"))
        return v

    @field_validator("analysis_request_interval_seconds")
    @classmethod
    def _check_analysis_interval(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError(
                error_text("analysis_request_interval_seconds must be a finite nonnegative number")
            )
        return v

    @field_validator(
        "analysis_max_tokens",
        "analysis_final_max_tokens",
        "analysis_block_char_budget",
        "analysis_max_concurrency",
    )
    @classmethod
    def _check_analysis_positive_ints(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(
                error_text(
                    "Relationship analysis token budgets, character budgets and concurrency must be positive integers"
                )
            )
        return v

    @field_validator("web_search_max_results")
    @classmethod
    def _check_web_search_max_results(cls, v: int) -> int:
        if v < 0:
            raise ValueError(error_text("web_search_max_results must be >= 0"))
        return min(v, 10)

    @field_validator("web_search_timeout_seconds")
    @classmethod
    def _check_web_search_timeout(cls, v: float) -> float:
        if v < 0:
            raise ValueError(error_text("web_search_timeout_seconds must be >= 0"))
        return v

    @field_validator("web_fetch_timeout_seconds")
    @classmethod
    def _check_web_fetch_timeout(cls, v: float) -> float:
        if v < 0:
            raise ValueError(error_text("web_fetch_timeout_seconds must be >= 0"))
        return v

    @field_validator("web_fetch_max_urls")
    @classmethod
    def _check_web_fetch_max_urls(cls, v: int) -> int:
        if v < 0:
            raise ValueError(error_text("web_fetch_max_urls must be >= 0"))
        return min(v, 5)

    @field_validator("web_fetch_max_redirects")
    @classmethod
    def _check_web_fetch_max_redirects(cls, v: int) -> int:
        if v < 0:
            raise ValueError(error_text("web_fetch_max_redirects must be >= 0"))
        return min(v, 10)

    @field_validator("web_fetch_max_bytes")
    @classmethod
    def _check_web_fetch_max_bytes(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(error_text("web_fetch_max_bytes must be a positive integer"))
        return min(v, 2 * 1024 * 1024)

    @field_validator("web_fetch_max_chars")
    @classmethod
    def _check_web_fetch_max_chars(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(error_text("web_fetch_max_chars must be a positive integer"))
        return min(v, 20000)

    @field_validator("life_temperature")
    @classmethod
    def _check_life_temperature(cls, v: float) -> float:
        if not 0 <= v <= 2:
            raise ValueError(error_text("life_temperature must be between 0 and 2"))
        return v

    @field_validator(
        "life_max_tokens",
        "life_max_reply_delay_seconds",
        "life_update_interval_minutes",
    )
    @classmethod
    def _check_life_positive_int(cls, v: int) -> int:
        if v < 0:
            raise ValueError(
                error_text(
                    "life_max_tokens / life_max_reply_delay_seconds / life_update_interval_minutes must be >= 0"
                )
            )
        return v

    @field_validator("pii_rules_path", "prompt_template_dir", mode="before")
    @classmethod
    def _empty_path_to_none(cls, v: object) -> object:
        """把 .env 中留空的可选路径转为 None。

        否则 pydantic 会把空字符串解析为 Path("")（即当前目录），
        下游 `path.exists()` 会返回 True，造成误判。
        """
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("xuwen_api_key", "config_ui_setup_token", mode="before")
    @classmethod
    def _empty_secret_to_none(cls, v: object) -> object:
        """同样处理 SecretStr | None 的空字符串。"""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("self_aliases", "friend_aliases", "self_uids", "friend_uids", mode="before")
    @classmethod
    def _split_aliases(cls, v: object) -> object:
        """支持 .env 里用逗号分隔传入字符串列表。

        例如 SELF_ALIASES=小明,Mike,明哥 → ["小明", "Mike", "明哥"]。
        同样适用于 SELF_UIDS=u_abc,wxid_xyz,u_old。留空 / None 视为空列表。
        """
        if v is None:
            return []
        if isinstance(v, str):
            text = v.strip()
            if not text:
                return []
            # 已经是 JSON 数组字符串就让 pydantic 自己解析
            if text.startswith("["):
                return v
            return [s.strip() for s in text.split(",") if s.strip()]
        return v

    @model_validator(mode="after")
    def _check_window(self) -> Settings:
        if self.window_overlap >= self.window_size:
            raise ValueError(error_text("window_overlap must be strictly less than window_size"))
        if self.adaptive_chunk_max_chars < self.adaptive_chunk_target_chars:
            raise ValueError(
                error_text("adaptive_chunk_max_chars must be >= adaptive_chunk_target_chars")
            )
        if self.analysis_experimental_prompt_enabled and not self.analysis_experimental_enabled:
            raise ValueError(
                error_text(
                    "ANALYSIS_EXPERIMENTAL_PROMPT_ENABLED=true also requires ANALYSIS_EXPERIMENTAL_ENABLED"
                )
            )
        return self

    @model_validator(mode="after")
    def _check_custom_relationship(self) -> Settings:
        """RELATIONSHIP_TYPE=custom 时启动期就校验 RELATIONSHIP_DESCRIPTION 是否填写。

        否则错误会在生成 prompt 时才爆出，体验更差。
        """
        if self.relationship_type == "custom" and not self.relationship_description:
            raise ValueError(
                error_text(
                    "RELATIONSHIP_TYPE=custom requires RELATIONSHIP_DESCRIPTION. Alternatively, use friend / lover / family / colleague"
                )
            )
        return self

    # ===== 派生属性 =====

    @property
    def resolved_relationship_description(self) -> str:
        """返回最终用于 prompt 的关系描述。

        - custom：强制使用 RELATIONSHIP_DESCRIPTION，未填则报错。
        - 其他：用户填写优先，否则取默认映射。
        """
        if self.relationship_description:
            return self.relationship_description
        if self.relationship_type == "custom":
            raise ConfigError(
                error_text("RELATIONSHIP_TYPE=custom requires RELATIONSHIP_DESCRIPTION"),
            )
        return content_text(_RELATIONSHIP_DEFAULTS[self.relationship_type])

    @property
    def resolved_life_api_url(self) -> str:
        """生活时间线模型 endpoint；留空则复用主 LLM endpoint。"""
        return self.life_api_url or self.openai_base_url

    @property
    def resolved_life_api_key(self) -> SecretStr:
        """生活时间线模型 key；留空则复用主 LLM key。"""
        if self.life_api_key.get_secret_value():
            return self.life_api_key
        return self.openai_api_key

    @property
    def resolved_life_model(self) -> str:
        """生活时间线模型名；留空则复用主聊天模型。"""
        return self.life_model or self.chat_model

    @property
    def resolved_response_policy_api_url(self) -> str:
        """互动决策小模型 endpoint；留空则复用 LIFE_*，LIFE_* 也空再复用主 LLM。"""
        return self.response_policy_api_url or self.resolved_life_api_url

    @property
    def resolved_response_policy_api_key(self) -> SecretStr:
        """互动决策小模型 key；留空则复用 LIFE_*，LIFE_* 也空再复用主 LLM。"""
        if self.response_policy_api_key.get_secret_value():
            return self.response_policy_api_key
        return self.resolved_life_api_key

    @property
    def resolved_response_policy_model(self) -> str:
        """互动决策小模型名；留空则复用 LIFE_MODEL，LIFE_MODEL 也空再复用 CHAT_MODEL。"""
        return self.response_policy_model or self.resolved_life_model

    @property
    def resolved_schedule_api_url(self) -> str:
        """定时任务提取小模型 endpoint；留空依次复用 LABEL_*/RESPONSE_POLICY_*/LIFE_*/主 LLM。"""
        if self.schedule_api_url:
            return self.schedule_api_url
        if self.label_api_key.get_secret_value():
            return self.label_api_url
        return self.resolved_response_policy_api_url

    @property
    def resolved_schedule_api_key(self) -> SecretStr:
        """定时任务提取小模型 key；空时复用 LABEL_*，再回退 RESPONSE_POLICY 链。"""
        if self.schedule_api_key.get_secret_value():
            return self.schedule_api_key
        if self.label_api_key.get_secret_value():
            return self.label_api_key
        return self.resolved_response_policy_api_key

    @property
    def resolved_schedule_model(self) -> str:
        """定时任务提取小模型名；空时复用 LABEL_MODEL，再回退 RESPONSE_POLICY 链。"""
        if self.schedule_model:
            return self.schedule_model
        if self.label_api_key.get_secret_value():
            return self.label_model
        return self.resolved_response_policy_model

    @property
    def resolved_query_rewrite_api_url(self) -> str:
        """query 改写模型 endpoint；留空则优先复用打标模型。"""
        if self.query_rewrite_api_url:
            return self.query_rewrite_api_url
        if self.label_api_key.get_secret_value():
            return self.label_api_url
        return self.resolved_response_policy_api_url

    @property
    def resolved_query_rewrite_api_key(self) -> SecretStr:
        """query 改写模型 key；留空则优先复用打标模型。"""
        if self.query_rewrite_api_key.get_secret_value():
            return self.query_rewrite_api_key
        if self.label_api_key.get_secret_value():
            return self.label_api_key
        return self.resolved_response_policy_api_key

    @property
    def resolved_query_rewrite_model(self) -> str:
        """query 改写模型名；留空则优先复用打标模型。"""
        if self.query_rewrite_model:
            return self.query_rewrite_model
        if self.label_api_key.get_secret_value():
            return self.label_model
        return self.resolved_response_policy_model

    @property
    def resolved_rerank_api_url(self) -> str:
        """rerank 模型 endpoint；留空则复用互动决策/生活/主模型链路。"""
        return self.rerank_api_url or self.resolved_response_policy_api_url

    @property
    def resolved_rerank_api_key(self) -> SecretStr:
        """rerank 模型 key；留空则复用互动决策/生活/主模型链路。"""
        if self.rerank_api_key.get_secret_value():
            return self.rerank_api_key
        return self.resolved_response_policy_api_key

    @property
    def resolved_rerank_model(self) -> str:
        """rerank 模型名；留空则复用互动决策/生活/主模型链路。"""
        return self.rerank_model or self.resolved_response_policy_model

    @property
    def resolved_adaptive_chunk_api_url(self) -> str:
        """自适应切分模型 endpoint；优先复用打标模型，再回退到生活/主模型。"""
        if self.adaptive_chunk_api_url:
            return self.adaptive_chunk_api_url
        if self.label_api_key.get_secret_value():
            return self.label_api_url
        return self.resolved_life_api_url

    @property
    def resolved_adaptive_chunk_api_key(self) -> SecretStr:
        """自适应切分模型 key；优先复用打标模型，再回退到生活/主模型。"""
        if self.adaptive_chunk_api_key.get_secret_value():
            return self.adaptive_chunk_api_key
        if self.label_api_key.get_secret_value():
            return self.label_api_key
        return self.resolved_life_api_key

    @property
    def resolved_adaptive_chunk_model(self) -> str:
        """自适应切分模型名；优先复用打标模型，再回退到生活/主模型。"""
        if self.adaptive_chunk_model:
            return self.adaptive_chunk_model
        if self.label_api_key.get_secret_value():
            return self.label_model
        return self.resolved_life_model

    @property
    def resolved_adaptive_chunk_max_concurrency(self) -> int:
        """自适应切分会话并发上限。

        - 显式配置 > 0：直接使用
        - 否则若复用打标模型（未配 ADAPTIVE_CHUNK_API_URL + 配了 LABEL_API_KEY）→ 跟 LABEL_MAX_CONCURRENCY 走
        - 否则取默认 4（适配大多数 OpenAI 兼容服务）
        """
        if self.adaptive_chunk_max_concurrency > 0:
            return self.adaptive_chunk_max_concurrency
        if not self.adaptive_chunk_api_url and self.label_api_key.get_secret_value():
            return self.label_max_concurrency
        return 4

    @property
    def resolved_analysis_api_url(self) -> str:
        """关系分析模型 endpoint；留空则复用主 LLM。"""
        return self.analysis_api_url or self.openai_base_url

    @property
    def resolved_analysis_api_key(self) -> SecretStr:
        """关系分析模型 key；留空则复用主 LLM key。"""
        if self.analysis_api_key.get_secret_value():
            return self.analysis_api_key
        return self.openai_api_key

    @property
    def resolved_analysis_model(self) -> str:
        """关系分析模型名；留空则复用主聊天模型。"""
        return self.analysis_model or self.chat_model

    @property
    def resolved_analysis_final_model(self) -> str:
        """最终归并模型；留空时复用主聊天模型。"""
        return self.analysis_final_model or self.chat_model

    @property
    def resolved_analysis_final_api_url(self) -> str:
        """最终归并 endpoint；留空时复用主聊天 endpoint。"""
        return self.analysis_final_api_url or self.openai_base_url

    @property
    def resolved_analysis_final_api_key(self) -> SecretStr:
        """最终归并 key；留空时复用主聊天 key。"""
        if self.analysis_final_api_key.get_secret_value():
            return self.analysis_final_api_key
        return self.openai_api_key

    @property
    def all_self_names(self) -> list[str]:
        """`self_name` + `self_aliases` 去重后的完整列表（保留顺序）。"""
        return _dedupe_names([self.self_name, *self.self_aliases])

    @property
    def all_self_uids(self) -> list[str]:
        """`self_uid`（按逗号切分）+ `self_uids` 去重后的完整 UID 列表。

        用于跨平台 / 跨账号导入时把同一个人的多个 UID 视为同一身份。
        例：QQ 主号 + QQ 小号 + 微信 wxid → 都标为 self。

        支持两种填法（等价）：
        - `SELF_UID=u_qq,wxid_me`（推荐，省一个字段）
        - `SELF_UID=u_qq` + `SELF_UIDS=wxid_me`（历史兼容）
        """
        return _dedupe_names([*_split_csv(self.self_uid), *self.self_uids])

    @property
    def all_friend_names(self) -> list[str]:
        """`friend_name` + `friend_aliases` 去重后的完整列表（保留顺序）。"""
        return _dedupe_names([self.friend_name, *self.friend_aliases])

    @property
    def all_friend_uids(self) -> list[str]:
        """`friend_uid`（按逗号切分）+ `friend_uids` 去重后的完整 UID 列表。"""
        return _dedupe_names([*_split_csv(self.friend_uid), *self.friend_uids])

    def require_identity(self) -> None:
        """在导入 / 启动 API 等场景必须有完整身份信息。

        错误信息会引导用户去 .env 哪一行填什么，而不是只说"缺失"。
        允许使用 SELF_UID（单值）或 SELF_UIDS（复数列表）任意一种来提供 UID，
        FRIEND_UID / FRIEND_UIDS 同理。
        """
        missing: list[str] = []
        if not self.self_name:
            missing.append("SELF_NAME")
        if not self.all_self_uids:
            missing.append(content_text("SELF_UID or SELF_UIDS"))
        if not self.friend_name:
            missing.append("FRIEND_NAME")
        if not self.all_friend_uids:
            missing.append(content_text("FRIEND_UID or FRIEND_UIDS"))
        if missing:
            raise ConfigError(
                error_text(
                    "Missing required settings: {p0}.\nOpen backend/.env and fill in the identity settings using .env.example.\nSee backend/README.md for how to find SELF_UID / FRIEND_UID.",
                    p0=", ".join(missing),
                ),
                detail={"missing": missing},
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """单例配置入口。

    LRU 缓存确保整个进程只加载一次 .env。
    需要重新加载时调用 `get_settings.cache_clear()`。
    """
    with language_scope(LanguageSettings().xuwen_language):
        return Settings()


def _dedupe_names(names: list[str]) -> list[str]:
    """保留顺序去重 + 去空 + 去前后空格。"""
    seen: set[str] = set()
    out: list[str] = []
    for raw in names:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def _split_csv(value: str) -> list[str]:
    """把单值 UID 字段里的逗号分隔形式切成 list；不含逗号则原样返回单元素。

    例：`"u_abc,wxid_xyz"` → `["u_abc", "wxid_xyz"]`；
        `"u_abc"` → `["u_abc"]`；`""` → `[]`。
    """
    if not value:
        return []
    return [s.strip() for s in value.split(",") if s.strip()]
