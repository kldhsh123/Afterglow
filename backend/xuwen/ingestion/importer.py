"""离线导入流水线编排：load → parse → clean → split → chunk → embed → upsert。

入口：`import_history(path, settings)`。
所有 IO 都通过依赖注入，方便 mock。

中断续跑保证：
- chunk_id 基于内容 hash 确定性生成，相同源文件得到相同 id；
- 三路 chunk（friend / window / response_pair）各自独立执行 "查库去重 →
  分批 embed → 立刻 upsert" 流程；
- 单个 embedding 请求重试耗尽只跳过该批 chunk 并继续，连续全部失败才终止
  （判定为系统性故障）；无论跳过还是终止，**已经 upsert 入库的 batch 不丢**，
  重跑会跳过这些已存在的 chunk_id，仅对剩余未入库的部分发 embedding 调用。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from xuwen.chat_api.llm_client import LLMClient
from xuwen.config import Settings
from xuwen.content_i18n import content_text
from xuwen.core.errors import IngestionError
from xuwen.core.models import (
    ChunkBundle,
    DialogueWindowChunk,
    FriendMessageChunk,
    ImportReport,
    MessageKind,
    ResponsePairChunk,
)
from xuwen.error_i18n import error_text
from xuwen.ingestion.adaptive_chunker import build_adaptive_windows
from xuwen.ingestion.chunk_cache import AdaptiveChunkCache
from xuwen.ingestion.chunker import (
    build_friend_chunks,
    build_response_pair_chunks,
    build_window_chunks,
)
from xuwen.ingestion.cleaner import Cleaner
from xuwen.ingestion.embedder import EmbeddingClient, TolerantEmbedResult
from xuwen.ingestion.parser import load_qq_json
from xuwen.ingestion.plugins import InspectableImportPlugin, select_plugin
from xuwen.ingestion.splitter import build_windows, split_sessions
from xuwen.memory.schema import (
    TABLE_DIALOGUE_WINDOWS,
    TABLE_FRIEND_MESSAGES,
    TABLE_RESPONSE_PAIRS,
)
from xuwen.memory.store import MemoryStore

# 单路 upsert 流水线深度：embed 一批后异步丢后台 upsert，最多积压这么多个未完成
# task。LanceDB 写锁让真正在执行的始终只有 1 个，剩下的排队，主要影响内存中暂存
# 的 embeddings 数量。4 × 100 条 × 4096 维 ≈ 6 MB / track，整体可控。
_UPSERT_INFLIGHT_LIMIT = 4


class _EmbeddingCircuitBreaker:
    """一次导入内由三路 embedding 流水线共享的连续失败计数。"""

    def __init__(self, max_consecutive_failures: int) -> None:
        self._failure_limit = max(1, max_consecutive_failures)
        self._consecutive_failed = 0

    def record(self, result: TolerantEmbedResult) -> None:
        if result.failed_batches < result.total_batches:
            # 任一路有成功请求都说明 API 仍可用，重置导入级连续失败计数。
            self._consecutive_failed = 0
            return

        self._consecutive_failed += result.failed_batches
        if self._consecutive_failed >= self._failure_limit:
            raise IngestionError(
                error_text(
                    "Embedding failed for {p0} consecutive requests. Import stopped due to a likely service failure. Previously stored records will be skipped on the next run. Last error: {p1}",
                    p0=self._consecutive_failed,
                    p1=result.last_error,
                )
            ) from result.last_error


async def import_history(
    json_path: str | Path,
    settings: Settings,
    *,
    store: MemoryStore | None = None,
    embedder: EmbeddingClient | None = None,
    plugin_name: str | None = None,
    json_emoji_mode: str = "raw",
    label_progress_cb: Callable[[int, int], None] | None = None,
    chunk_progress_cb: Callable[[int, int], None] | None = None,
    split_progress_cb: Callable[[int, int], None] | None = None,
    stage_cb: Callable[[str], None] | None = None,
    update_circadian: bool = True,
    update_proactive: bool = True,
) -> ImportReport:
    """从导出 JSON 文件导入到 LanceDB。

    plugin_name 强制使用某个 plugin；不传则按 plugin 注册顺序自动 match。
    json_emoji_mode=raw 时自动归一化短方括号表情；normalized 时认为用户已预处理，
    只识别统一标记 `[/表情]`。
    label_progress_cb 透传给打标阶段，用于 CLI 显示进度（done, total）。
    chunk_progress_cb(done, total)：三路 chunk 入库的合并进度。
        total = friend + window + response_pair 的总 chunk 数；
        done 单调递增（每路独立计数后汇总），用于 UI 显示文件内部细化进度。
    split_progress_cb(done, total)：adaptive 切分阶段每完成一个 session 回调一次，
        用于 UI 让进度数字在 split 阶段也动起来。
    stage_cb(stage_msg)：每个内部阶段（解析/清洗/切分/向量化等）切换时回调一次，
        UI 用于展示当前正在做的事，避免大库时长时间卡在某个百分比上没有具体文案。
    update_circadian=False 时跳过作息画像生成，留给多文件批量导入的调用方在最末一次或
    跑完所有文件后单独触发，避免中间文件覆盖最终画像。
    update_proactive=False 时跳过主动开聊画像生成；批量导入应在全部文件入库后
    从 dialogue_windows 统一重建，避免每个文件覆盖前一个文件的学习结果。
    """
    settings.require_identity()

    def _stage(msg: str) -> None:
        if stage_cb is not None:
            try:
                stage_cb(msg)
            except Exception:
                # stage 回调失败不能影响导入主链路
                pass

    start = time.perf_counter()
    _stage(content_text("Parsing messages"))
    payload = load_qq_json(json_path)

    # 1) parse（plugin 自动识别）
    plugin = select_plugin(payload, preferred=plugin_name)
    parsed = plugin.parse(payload, settings)
    raw_messages = payload.get("messages")
    raw_count = max(
        len(raw_messages) if isinstance(raw_messages, list) else 0,
        len(parsed),
    )
    if isinstance(plugin, InspectableImportPlugin):
        try:
            raw_count = max(plugin.inspect(payload).total_messages, len(parsed))
        except Exception:
            # 身份嗅探/计数是可选能力，失败不能让已经成功的 parse 回退为导入失败。
            pass

    # 2）清洗
    _stage(content_text("Cleaning and deduplicating {p0} messages", p0=len(parsed)))
    cleaner = Cleaner(settings, json_emoji_mode=json_emoji_mode)
    cleaned = cleaner.clean_many(parsed)

    # 3）切分
    _stage(content_text("Splitting sessions"))
    sessions = split_sessions(cleaned, settings)
    has_processable_sessions = any(
        any(message.kind != MessageKind.SYSTEM for message in session.messages)
        for session in sessions
    )
    # adaptive 小模型切分也可能产生 API 费用。若向量表维度已经不匹配，
    # 在调用切分模型前失败；没有可处理消息或未配置模型时保留原有早退路径。
    if (
        settings.chunking_strategy == "adaptive"
        and settings.adaptive_chunk_model_enabled
        and settings.resolved_adaptive_chunk_model
        and has_processable_sessions
    ):
        if store is None:
            store = MemoryStore(settings)
            await store.connect()
            store.ensure_tables()
        store.check_vector_dims(
            (TABLE_FRIEND_MESSAGES, TABLE_DIALOGUE_WINDOWS, TABLE_RESPONSE_PAIRS)
        )
    adaptive_llm: LLMClient | None = None
    try:
        if settings.chunking_strategy == "adaptive":
            chunk_cache: AdaptiveChunkCache | None = None
            if settings.adaptive_chunk_model_enabled:
                _stage(
                    content_text(
                        "Using the small model to split topics ({p0} sessions)", p0=len(sessions)
                    )
                )
                adaptive_llm = LLMClient(
                    settings,
                    api_url=settings.resolved_adaptive_chunk_api_url,
                    api_key=settings.resolved_adaptive_chunk_api_key.get_secret_value(),
                    timeout_seconds=settings.adaptive_chunk_timeout_seconds,
                    include_reasoning_effort=True,
                    prefer_non_reasoning=True,
                )
                # 模型切分结果缓存：中断重跑 / 重复导入时命中即免调模型
                chunk_cache = AdaptiveChunkCache(settings.adaptive_chunk_cache_path)
            else:
                _stage(
                    content_text(
                        "Using adaptive heuristics to split windows ({p0} sessions)",
                        p0=len(sessions),
                    )
                )

            def _on_split_progress(done: int, total: int) -> None:
                # 模型切分时一个会话内部可能有多次小模型调用，串行执行；
                # 每完成一个会话才回调一次，及时把进度推给前端
                if settings.adaptive_chunk_model_enabled:
                    _stage(
                        content_text(
                            "Using the small model to split topics: {p0}/{p1} sessions",
                            p0=done,
                            p1=total,
                        )
                    )
                else:
                    _stage(
                        content_text(
                            "Adaptive heuristic splitting: {p0}/{p1} sessions", p0=done, p1=total
                        )
                    )
                # 同时通过 split_progress_cb 让 UI 进度数字也动起来
                if split_progress_cb is not None:
                    try:
                        split_progress_cb(done, total)
                    except Exception:
                        pass

            windows = await build_adaptive_windows(
                sessions,
                settings,
                llm=adaptive_llm,
                model=settings.resolved_adaptive_chunk_model,
                progress_cb=_on_split_progress,
                max_concurrency=settings.resolved_adaptive_chunk_max_concurrency,
                cache=chunk_cache,
            )
            if chunk_cache is not None and (chunk_cache.hits or chunk_cache.misses):
                _stage(
                    content_text(
                        "Topic splitting complete (cache hits: {p0}/{p1} batches)",
                        p0=chunk_cache.hits,
                        p1=chunk_cache.hits + chunk_cache.misses,
                    )
                )
        else:
            _stage(content_text("Splitting windows ({p0} sessions)", p0=len(sessions)))
            windows = build_windows(sessions, settings)
    finally:
        if adaptive_llm is not None:
            await adaptive_llm.aclose()

    # 4) chunk —— 直接基于 sessions，确保 friend chunk 的上下文不跨 session
    _stage(content_text("Building chunks"))
    friend_chunks = build_friend_chunks(sessions, settings)
    window_chunks = build_window_chunks(windows, settings)
    response_pair_chunks = build_response_pair_chunks(sessions, settings)

    bundle = ChunkBundle(
        friend_chunks=friend_chunks,
        window_chunks=window_chunks,
        response_pair_chunks=response_pair_chunks,
    )

    notes: list[str] = []
    if not bundle.friend_chunks:
        notes.append(
            content_text(
                "No friend-message chunks were produced. Check FRIEND_UID and ensure SELF_UID/FRIEND_UID in .env match chatInfo.selfUid in the exported JSON."
            )
        )

    if not bundle.friend_chunks and not bundle.window_chunks:
        return ImportReport(
            total_raw_messages=raw_count,
            parsed_messages=len(parsed),
            skipped_messages=raw_count - len(parsed),
            sessions=len(sessions),
            friend_chunks=0,
            window_chunks=0,
            response_pairs=0,
            embedded_friend=0,
            embedded_window=0,
            embedded_response_pairs=0,
            upserted_friend=0,
            upserted_window=0,
            upserted_response_pairs=0,
            duration_seconds=round(time.perf_counter() - start, 3),
            notes=notes or [content_text("No chunks were produced. Check the imported data")],
        )

    # 5) embed + upsert（每批边 embed 边写库，支持中断续跑）
    owns_embedder = embedder is None
    if embedder is None:
        embedder = EmbeddingClient(settings)
    if store is None:
        store = MemoryStore(settings)
        await store.connect()
        store.ensure_tables()
    try:
        # 维度与已有表不一致时，在发出任何 embedding 请求之前失败。
        store.check_vector_dims(
            (TABLE_FRIEND_MESSAGES, TABLE_DIALOGUE_WINDOWS, TABLE_RESPONSE_PAIRS)
        )
        # 三路独立处理：每路先查库去重，再分批 embed + 立刻 upsert。
        # 三路之间并行；同一路内的 batch 之间是串行的，确保 upsert 顺序与 embed 完成顺序一致。
        # 外层 batch_size = embedding_batch_size * embedding_max_concurrency，
        # 让 embedder.embed_texts() 内部仍能切成多个 HTTP 批次跑满并发，
        # 同时控制每次 upsert 的颗粒度（防止上千条一次性进内存）。
        upsert_batch = max(
            settings.embedding_batch_size,
            settings.embedding_batch_size * max(1, settings.embedding_max_concurrency),
        )
        # 三路独立累加各自 done，汇总后通过 chunk_progress_cb 报告整体进度。
        # total 是三路 chunk 总数（去重前），_embed_and_upsert_track 内部
        # 用的是 chunks_by_id 去重后的数；微小偏差可以接受。
        done_per_track = [0, 0, 0]
        total_all = (
            len(bundle.friend_chunks) + len(bundle.window_chunks) + len(bundle.response_pair_chunks)
        )
        _stage(
            content_text(
                "Starting embedding ({p0} chunks; the first batch may take longer)", p0=total_all
            )
        )

        def _make_track_cb(track_idx: int) -> Callable[[int, int], None] | None:
            if chunk_progress_cb is None:
                return None

            def _cb(done: int, _total: int) -> None:
                done_per_track[track_idx] = done
                chunk_progress_cb(sum(done_per_track), total_all)

            return _cb

        circuit_breaker = _EmbeddingCircuitBreaker(settings.embedding_max_consecutive_failures)
        track_tasks = [
            asyncio.create_task(
                _embed_and_upsert_track(
                    embedder=embedder,
                    store=store,
                    chunks=bundle.friend_chunks,
                    text_of=lambda c: c.dialogue_snippet or c.text,
                    table=TABLE_FRIEND_MESSAGES,
                    upsert_fn=store.upsert_friend_chunks,
                    batch_size=upsert_batch,
                    max_consecutive_failures=settings.embedding_max_consecutive_failures,
                    circuit_breaker=circuit_breaker,
                    progress_cb=_make_track_cb(0),
                )
            ),
            asyncio.create_task(
                _embed_and_upsert_track(
                    embedder=embedder,
                    store=store,
                    chunks=bundle.window_chunks,
                    text_of=lambda c: c.text,
                    table=TABLE_DIALOGUE_WINDOWS,
                    upsert_fn=store.upsert_window_chunks,
                    batch_size=upsert_batch,
                    max_consecutive_failures=settings.embedding_max_consecutive_failures,
                    circuit_breaker=circuit_breaker,
                    progress_cb=_make_track_cb(1),
                )
            ),
            asyncio.create_task(
                _embed_and_upsert_track(
                    embedder=embedder,
                    store=store,
                    chunks=bundle.response_pair_chunks,
                    text_of=lambda c: c.user_text,
                    table=TABLE_RESPONSE_PAIRS,
                    upsert_fn=store.upsert_response_pair_chunks,
                    batch_size=upsert_batch,
                    max_consecutive_failures=settings.embedding_max_consecutive_failures,
                    circuit_breaker=circuit_breaker,
                    progress_cb=_make_track_cb(2),
                )
            ),
        ]
        try:
            friend_stats, window_stats, pair_stats = await asyncio.gather(*track_tasks)
        except BaseException:
            for task in track_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*track_tasks, return_exceptions=True)
            raise
    finally:
        if owns_embedder:
            await embedder.aclose()
        # store 不主动关：LanceDB 连接复用更稳

    n_friend = friend_stats["upserted"]
    n_window = window_stats["upserted"]
    n_pair = pair_stats["upserted"]
    skipped_friend = friend_stats["skipped"]
    skipped_window = window_stats["skipped"]
    skipped_pair = pair_stats["skipped"]
    embedded_friend = friend_stats["embedded"]
    embedded_window = window_stats["embedded"]
    embedded_pair = pair_stats["embedded"]
    if skipped_friend or skipped_window or skipped_pair:
        notes.append(
            content_text(
                "Resume skipped stored chunks: friend {p0} / window {p1} / pair {p2}",
                p0=skipped_friend,
                p1=skipped_window,
                p2=skipped_pair,
            )
        )
    failed_friend = friend_stats["failed"]
    failed_window = window_stats["failed"]
    failed_pair = pair_stats["failed"]
    if failed_friend or failed_window or failed_pair:
        notes.append(
            content_text(
                "Skipped {p0} chunks after embedding failures (friend {p1} / window {p2} / pair {p3}). Importing the same file again will retry only these missing entries.",
                p0=failed_friend + failed_window + failed_pair,
                p1=failed_friend,
                p2=failed_window,
                p3=failed_pair,
            )
        )

    # 生成 / 更新作息画像 circadian_profile.json
    # 多文件批量导入场景下 CLI 会传 update_circadian=False 跳过本步，
    # 由 CLI 在循环结束后统一处理，避免每个中间文件都重算一次画像。
    if update_circadian:
        try:
            from xuwen.persona.circadian import (
                CIRCADIAN_PROFILE_FILENAME,
                compute_circadian_profile,
                save_circadian_profile,
            )

            profile = compute_circadian_profile(cleaned)
            save_circadian_profile(
                profile,
                settings.persona_data_dir / CIRCADIAN_PROFILE_FILENAME,
            )
        except Exception:
            # 画像生成失败不影响导入主链路
            import logging

            logging.getLogger(__name__).warning(
                content_text("Daily rhythm profile generation failed; skipped"), exc_info=True
            )

    if update_proactive:
        # 生成 / 更新主动开聊画像 proactive_profile.json。失败不影响主导入。
        try:
            from xuwen.persona.proactive_profile import (
                PROACTIVE_PROFILE_FILENAME,
                compute_proactive_profile,
                save_proactive_profile,
            )

            proactive_profile = compute_proactive_profile(
                sessions,
                min_gap_minutes=settings.proactive_learning_min_gap_minutes,
                timezone=settings.app_timezone,
            )
            save_proactive_profile(
                proactive_profile,
                settings.persona_data_dir / PROACTIVE_PROFILE_FILENAME,
            )
        except Exception:
            import logging

            logging.getLogger(__name__).warning(
                content_text("Proactive profile generation failed; skipped"), exc_info=True
            )

    duration = round(time.perf_counter() - start, 3)
    report = ImportReport(
        total_raw_messages=raw_count,
        parsed_messages=len(parsed),
        skipped_messages=raw_count - len(parsed),
        sessions=len(sessions),
        friend_chunks=len(bundle.friend_chunks),
        window_chunks=len(bundle.window_chunks),
        response_pairs=len(bundle.response_pair_chunks),
        embedded_friend=embedded_friend,
        embedded_window=embedded_window,
        embedded_response_pairs=embedded_pair,
        upserted_friend=n_friend,
        upserted_window=n_window,
        upserted_response_pairs=n_pair,
        duration_seconds=duration,
        notes=notes,
        failed_friend=failed_friend,
        failed_window=failed_window,
        failed_response_pairs=failed_pair,
    )

    # 如果启用了打标，导入完成后顺手跑一遍（仅对未打标 chunk 操作）。
    # 续跑场景下 n_friend 可能为 0（全部已存在），但库里仍可能有未打标的 chunk，
    # 所以触发条件含 skipped_friend；labeling 本身是增量的，重复调用无害。
    if settings.labeling_enabled and (n_friend > 0 or skipped_friend > 0):
        from xuwen.persona.labeling import label_all_unlabeled

        try:
            label_report = await label_all_unlabeled(
                settings,
                store=store,
                progress_cb=label_progress_cb,
            )
            report.notes.append(
                content_text(
                    "Labeling: {p0}/{p1} labeled in {p2}s",
                    p0=label_report.labeled,
                    p1=label_report.total_unlabeled,
                    p2=label_report.duration_seconds,
                )
            )
        except Exception as e:  # 打标失败不影响导入
            report.notes.append(
                content_text(
                    "Labeling failed: {p0}. Retry later with cli label", p0=type(e).__name__
                )
            )

    return report


# ---------------------------------------------------------------------------
# 内部
# ---------------------------------------------------------------------------


async def _embed_and_upsert_track(
    *,
    embedder: EmbeddingClient,
    store: MemoryStore,
    chunks: list[FriendMessageChunk] | list[DialogueWindowChunk] | list[ResponsePairChunk],
    text_of: Callable[[Any], str],
    table: str,
    upsert_fn: Callable[[list[Any], dict[str, list[float]]], Awaitable[int]],
    batch_size: int,
    max_consecutive_failures: int,
    circuit_breaker: _EmbeddingCircuitBreaker | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """一路 chunk 的"查库去重 → 分批 embed → 异步 upsert"流程。

    流水线策略：embed 一批后**不等 upsert 完成**就开始 embed 下一批，
    upsert 在后台 task 中跑。Semaphore 限制 in-flight upsert 数量，
    避免高数据量场景下 task 堆积爆内存。LanceDB store 内部有 _write_lock，
    所有后台 upsert 仍会串行执行写入。

    progress_cb(done, total)：每批 embed 完成后回调一次，让上层显示细化进度。
    done = 跳过（已存）+ 已 embed 的数量；total = chunks 总数。

    返回 {total, skipped, embedded, upserted, failed}：
    - total：本次 chunker 产出的 chunk 总数
    - skipped：因 chunk_id 已存在库中而被跳过的（续跑场景）
    - embedded：实际拿到向量的 chunk 数
    - upserted：成功写入 LanceDB 的 chunk 数（理论上 == embedded）
    - failed：embedding 重试耗尽后被跳过的 chunk 数（重跑同一文件可补齐）

    容错策略：单个 HTTP 批次重试耗尽只跳过该批的 chunk，导入继续；
    一个外层批次的请求全部失败时累计连续失败数。import_history 会为三路传入
    同一个 circuit_breaker，让阈值在本次导入内共享；直接调用本函数时则创建
    单路状态。达到 max_consecutive_failures（最小按 1 处理）后抛
    `IngestionError` 终止（先等已 spawn 的 upsert 落库）。任何成功请求都会
    清零连续计数。
    """
    stats = {"total": len(chunks), "skipped": 0, "embedded": 0, "upserted": 0, "failed": 0}
    if not chunks:
        if progress_cb is not None:
            progress_cb(0, 0)
        return stats

    # 1) 库去重：跳过 chunk_id 已存在的（续跑场景下避免重复 embed）
    chunks_by_id: dict[str, Any] = {c.chunk_id: c for c in chunks if c.chunk_id}
    existing = await store.existing_ids(table, list(chunks_by_id.keys()))
    pending = [c for cid, c in chunks_by_id.items() if cid not in existing]
    stats["skipped"] = len(existing)
    total_unique = len(chunks_by_id)
    if progress_cb is not None:
        # 已 skip 的算已完成
        progress_cb(stats["skipped"], total_unique)

    # 2) 分批 embed + 异步 upsert（流水线化）
    bs = max(1, batch_size)
    sem = asyncio.Semaphore(_UPSERT_INFLIGHT_LIMIT)
    upsert_tasks: list[asyncio.Task[int]] = []
    breaker = circuit_breaker or _EmbeddingCircuitBreaker(max_consecutive_failures)

    async def _upsert_one(batch_: list[Any], embeddings_: dict[str, list[float]]) -> int:
        try:
            return await upsert_fn(batch_, embeddings_)
        finally:
            sem.release()

    try:
        for offset in range(0, len(pending), bs):
            batch = pending[offset : offset + bs]
            if not batch:
                continue
            texts = [text_of(c) for c in batch]
            result = await embedder.embed_texts_tolerant(texts)
            breaker.record(result)
            ok_pairs = [
                (c, vec) for c, vec in zip(batch, result.vectors, strict=True) if vec is not None
            ]
            stats["failed"] += len(batch) - len(ok_pairs)
            stats["embedded"] += len(ok_pairs)
            if progress_cb is not None:
                progress_cb(
                    stats["skipped"] + stats["embedded"] + stats["failed"],
                    total_unique,
                )
            if not ok_pairs:
                continue
            embeddings = {c.chunk_id: vec for c, vec in ok_pairs}
            # 拿一个 slot；slot 满时阻塞 embed loop，防止 task 堆积爆内存
            await sem.acquire()
            upsert_tasks.append(
                asyncio.create_task(_upsert_one([c for c, _ in ok_pairs], embeddings))
            )
    except BaseException:
        # embed 阶段抛错：等所有已 spawn 的 upsert 完成（给已 embed 的批落库机会），
        # 然后向上抛 embed 错误；upsert 自身错误这里吞掉，不覆盖主因。
        if upsert_tasks:
            results = await asyncio.gather(*upsert_tasks, return_exceptions=True)
            for r in results:
                if not isinstance(r, BaseException):
                    stats["upserted"] += int(r)
        raise

    # embed 全部成功：等所有后台 upsert 落库
    results = await asyncio.gather(*upsert_tasks, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            raise r
        stats["upserted"] += int(r)
    return stats


def run_import_sync(json_path: str | Path, settings: Settings) -> ImportReport:
    """同步入口，方便 CLI 调用。"""
    return asyncio.run(import_history(json_path, settings))
