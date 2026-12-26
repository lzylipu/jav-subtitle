"""Stage-separated pipeline: scrape -> extract -> asr -> translate.

每个阶段有自己的待办队列和独立的 worker 池，所以一条片子转写时可以同时有
其它片子在做翻译。单条片子内部仍是顺序执行，避免半截字幕。
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import asr, scraping, subtitles
from .config import AUDIO_DIR, DATA_DIR, Settings
from .db import (
    BEIJING, StaleJobLease, add_event, advance, claim, connect, counter_add, counter_get, counter_reserve,
    fail, finish, load_settings, media_cache_matches, media_get, media_set, now, source_fingerprint,
    stage_label, today, tm_lookup,
    tm_store, update_job,
)
from .ratelimit import limiter
from .subtitles import Cue, atomic_write, find_local_subtitle, format_cues, parse_srt, render_srt, target_paths
from .translation import (FatalTranslationError, MissingConfigError, build_translator,
                          cache_namespace, normalize_provider, parse_fallback,
                          translator_cache_key)

log = logging.getLogger(__name__)

WORK_DIR = DATA_DIR / "work"
MAX_POOL = 16                      # 每阶段固定起这么多线程，实际并发由配置决定
POOL_STAGES = ("scrape", "extract", "asr", "translate")

stop_event = threading.Event()
pause_event = threading.Event()
pause_info: dict[str, str] = {"reason": ""}
budget_block_until: dict[str, float] = {"ts": 0.0}
config_wait_until: dict[str, float] = {"ts": 0.0}
config_wait_reason: dict[str, str] = {"text": ""}
# 最近一次翻译阶段的错误。翻译引擎内部要重试几分钟才冒泡，
# 这段时间任务表只显示进度不动，用户会以为「卡住了」——把它暴露到 /api/stats，
# 前端直接显示「翻译接口最近一次报错：401 ...」
last_translate_error = {"text": "", "ts": 0.0}   # type: dict
_threads: list[threading.Thread] = []
_local = threading.local()
_settings_cache: dict[str, object] = {"ts": 0.0, "value": None}


def current_settings() -> Settings:
    """48 个空闲线程每秒都读配置会把 SQLite 打满，这里缓存 2 秒。"""
    stamp = time.time()
    if _settings_cache["value"] is None or stamp - float(_settings_cache["ts"] or 0) > 2.0:
        _settings_cache["value"] = load_settings()
        _settings_cache["ts"] = stamp
    return _settings_cache["value"]  # type: ignore[return-value]


def invalidate_settings_cache() -> None:
    _settings_cache["value"] = None
    _settings_cache["ts"] = 0.0


class BudgetExceeded(RuntimeError):
    pass


# ------------------------------------------------------------------- artifacts
#
# 产物按「视频路径的哈希」命名，不再按任务 id。
# 这样删任务、重建索引、隔天再加回队列时，抽好的音频和转好的日文字幕还在，
# 直接从下一阶段接着跑，不用再花几个小时重算。老任务按 id 命名的文件仍然认。


def artifact_key(video: Path) -> str:
    return hashlib.sha1(str(video).encode("utf-8")).hexdigest()[:16]


def audio_path_for(video: Path) -> Path:
    return AUDIO_DIR / f"{artifact_key(video)}.wav"


def ja_work_path_for(video: Path) -> Path:
    return WORK_DIR / f"{artifact_key(video)}.ja.srt"


def _usable(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _inside(video: Path, root: Path) -> bool:
    """视频必须真的存在、不是软链、且在当前媒体根目录内。"""
    try:
        if video.is_symlink() or not video.is_file():
            return False
        return video.resolve().is_relative_to(root)
    except OSError:
        return False


def existing_audio(job: dict, video: Path) -> Path:
    """任务里记的 → 老的 job id 命名 → 按路径哈希。谁在就用谁。"""
    for candidate in (Path(job.get("audio_path") or ""), AUDIO_DIR / f"{job['id']}.wav"):
        if candidate and str(candidate) not in (".", "") and _usable(candidate):
            return candidate
    return audio_path_for(video)


def existing_ja_work(job: dict, video: Path) -> Path:
    for candidate in (Path(job.get("ja_srt") or ""), ja_work_path_for(video),
                      WORK_DIR / f"{job['id']}.ja.srt"):
        if candidate and str(candidate) not in (".", "") and _usable(candidate):
            return candidate
    return ja_work_path_for(video)


def resume_stage(video: Path, settings: Settings, media: dict | None = None,
                 directory_names: list[str] | None = None) -> tuple[str, dict]:
    """看硬盘和索引清单，决定这部片该从哪一阶段开始。

    返回值给入队用：stage 是起点，extra 是要顺手写进 job 的路径。
    判断只看「文件真的在不在」，索引里记了但盘上没有的一律当没做过。
    ``media`` / ``directory_names`` 允许批量入队时复用查询结果，避免 2000 部片
    每条都重新连库、重复 scandir 同一个目录。
    """
    target, sidecar_ja = target_paths(video, settings.target_language)
    if media is None:
        media = media_get(str(video)) or {}
    if not settings.overwrite_existing:
        if _usable(target):
            return "done", {"zh_srt": str(target)}
        if find_local_subtitle(video, directory_names) is not None:
            return "done", {}
    if not media_cache_matches(media, video):
        # 同路径换片后，路径哈希不变的旧音频/日文字幕一律不得续用。
        return "scrape", {}
    if _usable(sidecar_ja):
        return "translate", {"ja_srt": str(sidecar_ja)}
    recorded_ja = Path(media.get("ja_srt") or "")
    if _usable(recorded_ja):
        return "translate", {"ja_srt": str(recorded_ja)}
    if _usable(ja_work_path_for(video)):
        return "translate", {"ja_srt": str(ja_work_path_for(video))}
    recorded_audio = Path(media.get("audio") or "")
    if _usable(recorded_audio):
        return "asr", {"audio_path": str(recorded_audio)}
    if _usable(audio_path_for(video)):
        return "asr", {"audio_path": str(audio_path_for(video))}
    return "scrape", {}


# --------------------------------------------------------------------- helpers


def translator(settings: Settings):
    """按当前渠道造引擎。渠道或任何相关参数变了就重建，否则复用连接。"""
    provider = normalize_provider(settings.translate_provider)
    key = translator_cache_key(provider, settings)
    if getattr(_local, "key", None) != key:
        old = getattr(_local, "tr", None)
        if old is not None:
            old.close()
        _local.key = key
        _local.tr = build_translator(provider, settings, stop_event=stop_event)
    return _local.tr


def _next_midnight() -> float:
    """北京时间次日零点。日期按北京时间算，解封时间也必须按北京时间。"""
    tomorrow = (datetime.now(BEIJING) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


def ensure_budget(need: int, settings: Settings) -> None:
    """检查并预扣预算。检查和扣减是同一个事务，多 worker 也不会一起超支。

    budget=0 时不做限制，但仍然记账（chars_today 要给界面看）。
    """
    budget = settings.daily_char_budget
    ok, used = counter_reserve(f"chars:{today()}", need, budget)
    if not ok:
        budget_block_until["ts"] = _next_midnight()
        raise BudgetExceeded(
            f"今日翻译预算已用完（{int(used)}/{budget} 字），明天北京时间 00:00 后继续")


def pause(reason: str = "手动暂停") -> None:
    pause_info["reason"] = reason
    pause_event.set()


def resume() -> None:
    pause_info["reason"] = ""
    pause_event.clear()
    _abort_event.clear()


class JobCancelled(Exception):
    """用户点了「终止」——不是故障，不消耗重试次数。"""


_abort_event = threading.Event()


def terminate() -> None:
    """停止领取新任务，同时让正在跑的 handler 在下一个检查点退出。"""
    pause("用户终止")
    _abort_event.set()


def aborting() -> bool:
    return _abort_event.is_set()


def check_abort() -> None:
    if _abort_event.is_set():
        raise JobCancelled("用户终止")


def audio_backlog() -> int:
    """转写阶段已经抽好音频、等着转写（排队 + 正在跑）的任务数。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE stage='asr' AND status IN ('pending','running')"
        ).fetchone()
    return int(row["c"] if row else 0)


def extract_audio_buffer(settings: Settings) -> int:
    """允许排队等着转写的音频上限：正在转的 asr_workers 个 + 1 个备用。

    以前抽音频阶段不看转写队列：刮削没刮到的片子全都会先抽好 wav 排队，
    一台机器 40 条 wav 就压了 12GB（单条 300MB）。现在转写队列堆满就暂停抽，
    等转写把前面消化掉再抽下一部，盘上同时只有 1~2 个音频。
    """
    return max(1, int(settings.asr_workers)) + 1


def blocked(stage: str | None = None) -> str:
    """哪一阶段被挡住。stage=None 表示「问有没有任何阻塞」。

    以前翻译预算或密钥没配会把四个阶段一起按住，刮削和转写明明能跑也得停。
    现在只有 translate 会因为这些原因停下，其它阶段照常领任务。
    """
    if pause_event.is_set():
        return pause_info["reason"] or "已暂停"
    if stage in (None, "translate"):
        if time.time() < budget_block_until["ts"]:
            return "翻译预算暂停中，等待跨日"
        if time.time() < config_wait_until["ts"]:
            return config_wait_reason["text"] or "翻译接口未配置，等待设置"
    if stage == "extract":
        # 抽音频不抢跑：转写队列里音频已经堆满就先别抽，等转写消化掉再抽下一部
        settings = current_settings()
        try:
            backlog = audio_backlog()
        except Exception:                          # noqa: BLE001 - 查询失败别把阶段卡死
            backlog = 0
        if backlog >= extract_audio_buffer(settings):
            return f"转写队列已堆了 {backlog} 个音频，先不抽新音频"
    return ""


# --------------------------------------------------------------------- stages


def handle_scrape(job: dict, settings: Settings) -> None:
    """第一道阶段：只去字幕站找现成字幕，绝不碰音频。

    一轮刮完的三种下场：
    - 命中中文：写成 .zh-CN.srt，任务直接完事；
    - 命中日文：写成 .ja.srt，推进到翻译（省掉最贵的转写）；
    - 空手而归：没刮到就排到下一轮（scrape_round + 1），轮数用完才放进抽音频队列。
      被限流 / 网络失败（result.blocking）的一律不算「站上没有」，留给下一轮。
    """
    video = Path(job["video_path"])
    root = Path(settings.media_root).expanduser().resolve()
    check_abort()
    if video.is_symlink() or not video.is_file():
        finish(job["id"], "scrape", "skipped", "视频已不存在")
        return
    try:
        if not video.resolve().is_relative_to(root):
            finish(job["id"], "scrape", "skipped", "视频不在配置的媒体目录内")
            return
    except OSError:
        finish(job["id"], "scrape", "skipped", "无法解析视频路径")
        return

    target, japanese = target_paths(video, settings.target_language)
    if target.exists() and not settings.overwrite_existing:
        finish(job["id"], "done", "skipped", "已存在中文字幕", zh_srt=str(target))
        return
    if not settings.overwrite_existing:
        local_subtitle = find_local_subtitle(video)
        if local_subtitle is not None:
            finish(job["id"], "done", "skipped", f"已存在本地字幕：{local_subtitle.name}")
            media_set(str(video), translate_done=1)
            add_event(job["id"], f"同目录已有字幕 {local_subtitle.name}，跳过刮削和转写", "info")
            return

    duration = float(job.get("duration") or 0.0) or asr.probe_duration(video)
    if duration:
        update_job(job["id"], duration=duration)
    round_no = int(job.get("scrape_round") or 0)
    update_job(job["id"], progress=5, scrape_blocked=0,
               message=f"第 {round_no + 1} 轮刮削：正在字幕站查找现成字幕")

    try:
        result = scraping.scrape(video.name, settings, duration)
    except Exception as exc:                      # noqa: BLE001 - 刮削坏了不能拖垮整条流水线
        add_event(job["id"], f"刮削出错，留到下一轮：{type(exc).__name__}: {exc}", "warn")
        rounds = max(1, int(getattr(settings, "scrape_rounds", 2) or 1))
        if round_no + 1 < rounds:
            _defer_scrape(job, settings, round_no, f"刮削出错：{type(exc).__name__}",
                          consume_round=True)
            return
        add_event(job["id"], f"刮削连续出错 {rounds} 轮，转去抽音频转写", "info")
        advance(job["id"], "extract", 10, "字幕站刮削出错，开始抽音频")
        return

    for line in result.tried:
        add_event(job["id"], f"刮削 {line}", "info" if result.ok else "warn")

    if result.ok and result.cues:
        if _write_scraped(job, settings, video, target, japanese, result):
            return

    # 没刮到：先分清「站上没有」「临时故障」以及「这一趟是否真的请求过站点」。
    rounds = max(1, int(getattr(settings, "scrape_rounds", 2) or 1))
    if result.blocking:
        # 每小时闸门挡住时没有发请求，不能消耗一次刮削机会，只是延后再取。
        if not result.attempted:
            add_event(job["id"], f"本轮刮削被挡（{result.blocking}），稍后再取", "warn")
            _defer_scrape(job, settings, round_no, result.blocking, consume_round=False)
            return
        # 网络故障等临时问题也不能无限循环：它同样消耗本视频的刮削机会。
        # 达到配置次数后直接转 ASR，保证任务始终有确定出口。
        if round_no + 1 < rounds:
            add_event(job["id"],
                      f"本轮刮削被挡（{result.blocking}），留到下一轮再刮", "warn")
            _defer_scrape(job, settings, round_no, result.blocking, consume_round=True)
            return
        add_event(job["id"],
                  f"刮了 {rounds} 轮仍被挡（{result.blocking}），不再等待，转去抽音频转写", "info")
        advance(job["id"], "extract", 10, "字幕站暂时不可用，开始抽音频")
        return

    if round_no + 1 < rounds:
        add_event(job["id"],
                  f"第 {round_no + 1} 轮没刮到，隔一会儿再刮一轮（共 {rounds} 轮）", "info")
        _defer_scrape(job, settings, round_no, "本轮没刮到", consume_round=True)
        return

    add_event(job["id"],
              f"刮了 {rounds} 轮都没有，确认站上没有，转去抽音频转写", "info")
    media_set(str(video), scrape_state="miss")
    advance(job["id"], "extract", 10, "字幕站没有，开始抽音频")


def _defer_scrape(job: dict, settings: Settings, round_no: int, why: str,
                  consume_round: bool = True) -> None:
    """把任务放回刮削队列；只有真正请求过站点才消耗一轮刮削机会。"""
    gap = max(0.0, float(getattr(settings, "scrape_round_gap", 600.0) or 0))
    next_round = round_no + 1 if consume_round else round_no
    next_message = f"{why}，第 {next_round + 1} 轮再刮" if consume_round else f"{why}，稍后再刮"
    update_job(
        job["id"],
        stage="scrape",
        status="pending",
        progress=5,
        attempts=0,
        scrape_round=next_round,
        scrape_blocked=1 if why else 0,
        message=next_message,
        next_attempt_at=datetime.now(timezone.utc).timestamp() + gap,
    )
    add_event(job["id"],
              f"进入「{stage_label('scrape')}」阶段：{next_message}"
              + (f"（{gap / 60:.0f} 分钟后再刮）" if gap else ""),
              "info")


def _write_scraped(job: dict, settings: Settings, video: Path, target: Path,
                   japanese: Path, result) -> bool:
    """把刮到的字幕落盘并按语言决定下一步。返回 True 表示这个任务已经收工。"""
    rendered = subtitles.render_srt(result.cues)
    chars = sum(len(c.text) for c in result.cues)
    if result.language == "zh":
        subtitles.atomic_write(target, rendered, overwrite=True)
        finish(job["id"], "done", "done",
               f"刮削到中文字幕（{result.source_name}，{len(result.cues)} 条）",
               zh_srt=str(target), char_count=chars)
        add_event(job["id"], f"用 {result.provider} 的中文字幕，跳过转写和翻译", "info")
        media_set(str(video), scrape_state="zh", zh_srt=str(target), translate_done=1)
        return True

    # 工作用的日文字幕按视频路径存：删了任务再加回来还能直接翻译，不用重刮
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    working = ja_work_path_for(video)
    subtitles.atomic_write(working, rendered, overwrite=True)
    if settings.keep_japanese_srt:
        subtitles.atomic_write(japanese, rendered, overwrite=True)
    media_set(str(video), scrape_state="ja", ja_srt=str(working),
              cache_fingerprint=source_fingerprint(video))
    advance(job["id"], "translate", 70,
            f"刮削到日文字幕（{result.source_name}，{len(result.cues)} 条），跳过转写",
            ja_srt=str(working), detected_language="ja", char_count=chars)
    return True


def handle_extract(job: dict, settings: Settings) -> None:
    video = Path(job["video_path"])
    root = Path(settings.media_root).expanduser().resolve()
    check_abort()
    if video.is_symlink() or not video.is_file():
        finish(job["id"], "extract", "skipped", "视频已不存在")
        return
    try:
        if not video.resolve().is_relative_to(root):
            finish(job["id"], "extract", "skipped", "视频不在配置的媒体目录内")
            return
    except OSError:
        finish(job["id"], "extract", "skipped", "无法解析视频路径")
        return

    target, japanese = target_paths(video, settings.target_language)
    if target.exists() and not settings.overwrite_existing:
        finish(job["id"], "done", "skipped", "已存在中文字幕", zh_srt=str(target))
        media_set(str(video), zh_srt=str(target), translate_done=1)
        return
    if not settings.overwrite_existing:
        local_subtitle = find_local_subtitle(video)
        if local_subtitle is not None:
            finish(job["id"], "done", "skipped", f"已存在本地字幕：{local_subtitle.name}")
            media_set(str(video), translate_done=1)
            add_event(job["id"], f"同目录已有字幕 {local_subtitle.name}，跳过后续处理", "info")
            return

    duration = asr.probe_duration(video)
    update_job(job["id"], duration=duration, progress=5,
               message=f"时长 {duration / 60:.1f} 分钟" if duration else "已索引")

    # 走到这里说明刮削已经跑完并确认站上没有（或老任务升级上来的兜底）。
    # 已有日文字幕就直接翻译，别再抽音频。
    if japanese.is_file():
        media_set(str(video), ja_srt=str(japanese))
        advance(job["id"], "translate", 70, "复用已有日文字幕", ja_srt=str(japanese))
        return

    audio = existing_audio(job, video)
    if not _usable(audio):
        # 转写队列里音频已经堆满就先不抽，放回抽音频队列等转写消化掉（避免整库 wav 铺满盘）
        if audio_backlog() >= extract_audio_buffer(settings):
            update_job(job["id"], stage="extract", status="pending",
                       message="转写队列已满，稍后再抽音频",
                       next_attempt_at=time.time() + 60)
            return
        audio = audio_path_for(video)
        asr.extract_audio(video, audio)
        add_event(job["id"], "抽音频完成", "info")
    else:
        # 上次抽过、任务删了又加回来：直接复用，省几十分钟
        add_event(job["id"], f"复用已有音频：{audio.name}", "info")
    check_abort()
    media_set(str(video), audio=str(audio), cache_fingerprint=source_fingerprint(video))
    advance(job["id"], "asr", 10, "音频已提取", audio_path=str(audio))


def _drop_audio_cache(job: dict) -> None:
    """永久失败的任务把缓存里的音频删掉，别让没用的 wav 一直占盘（只动 DATA_DIR 内）。"""
    candidates = [audio_path_for(Path(job["video_path"]))]
    if job.get("audio_path"):
        candidates.append(Path(job["audio_path"]))
    data_root = DATA_DIR.expanduser().resolve()
    for path in candidates:
        try:
            if path.suffix.lower() != ".wav":
                continue
            if not path.resolve().is_relative_to(data_root):
                continue
            path.unlink(missing_ok=True)
        except OSError:
            pass


def handle_asr(job: dict, settings: Settings) -> None:
    video = Path(job["video_path"])
    root = Path(settings.media_root).expanduser().resolve()
    check_abort()
    if not _inside(video, root):
        finish(job["id"], "asr", "skipped", "视频不在当前媒体目录内")
        return
    target, _ = target_paths(video, settings.target_language)
    if target.exists() and not settings.overwrite_existing:
        finish(job["id"], "done", "skipped", "已存在中文字幕", zh_srt=str(target))
        media_set(str(video), zh_srt=str(target), translate_done=1)
        return
    if not settings.overwrite_existing:
        local_subtitle = find_local_subtitle(video)
        if local_subtitle is not None:
            finish(job["id"], "done", "skipped", f"已存在本地字幕：{local_subtitle.name}")
            media_set(str(video), translate_done=1)
            add_event(job["id"], f"同目录已有字幕 {local_subtitle.name}，跳过转写", "info")
            return

    audio = Path(job["audio_path"] or "") if job["audio_path"] else existing_audio(job, video)
    if not _usable(audio):
        audio = existing_audio(job, video)
    if not _usable(audio):
        advance(job["id"], "extract", 0, "音频文件丢失，重新提取")
        return

    started = time.time()
    last_push = [0.0]
    last_progress = [0]

    def progress(ratio: float, text: str) -> None:
        check_abort()
        stamp = time.time()
        if stamp - last_push[0] < 2.0 and ratio < 0.99:
            return
        last_push[0] = stamp
        # VAD 阶梯会重新推理；局部窗口进度不能把任务进度从 70% 拉回 10%。
        value = max(last_progress[0], 10 + int(ratio * 60))
        last_progress[0] = value
        update_job(job["id"], progress=value, message=(text or "")[:120])

    # 3GB 小机器上 medium 模型峰值 2.4GB，直接跑会被 cgroup OOM 杀掉。
    # 内存不够时降一档并在任务日志里说明，别让用户只看到「任务莫名失败」。
    model_name, downgrade_note = asr.recommend_model(settings.whisper_model)
    if downgrade_note:
        add_event(job["id"], downgrade_note, "warn")
        update_job(job["id"], message=downgrade_note[:120])

    segments, language, duration = asr.transcribe_audio(
        audio, model_name, asr.threads_for(settings.cpu_threads),
        settings.source_language, beam_size=settings.beam_size,
        batch_size=settings.asr_batch_size, progress=progress,
        total_duration=job["duration"] or 0.0,
        word_timestamps=settings.asr_word_timestamps,
        split_gap=settings.asr_split_gap,
        max_cue_seconds=settings.asr_max_cue_seconds,
        max_cue_chars=settings.asr_max_cue_chars,
    )
    frames = asr.transcript_to_cues(segments)
    if not frames:
        finish(job["id"], "done", "skipped", "未检测到可识别的日语对白")
        if not settings.keep_audio:
            audio.unlink(missing_ok=True)
        return

    # 工作用的日文字幕保持单行：下一步翻译按整条送模型，换行会干扰译文。
    # 真正给播放器看的日文/中文成品统一走 format_cues 两行排版。
    cues = [Cue(i, f["start"], f["end"], f["text"]) for i, f in enumerate(frames, 1)]
    rendered = render_srt(cues)

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    working = ja_work_path_for(video)
    atomic_write(working, rendered, overwrite=True)
    if settings.keep_japanese_srt:
        atomic_write(target_paths(Path(job["video_path"]), settings.target_language)[1],
                     render_srt(format_cues(cues)), overwrite=True)

    elapsed = time.time() - started
    counter_add("asr.media_seconds", duration or 0.0)
    counter_add("asr.wall_seconds", elapsed)
    if not settings.keep_audio:
        audio.unlink(missing_ok=True)

    media_set(str(video), ja_srt=str(working), asr_done=1,
              cache_fingerprint=source_fingerprint(video),
              audio="" if not settings.keep_audio else str(audio))
    advance(job["id"], "translate", 70, f"转写完成 {len(cues)} 条（{elapsed:.0f} 秒）",
            ja_srt=str(working), char_count=sum(len(c.text) for c in cues),
            detected_language=language, asr_seconds=elapsed)


def handle_translate(job: dict, settings: Settings) -> None:
    video = Path(job["video_path"])
    root = Path(settings.media_root).expanduser().resolve()
    check_abort()
    if not _inside(video, root):
        finish(job["id"], "translate", "skipped", "视频不在当前媒体目录内")
        return
    target, _ = target_paths(video, settings.target_language)
    if target.exists() and not settings.overwrite_existing:
        finish(job["id"], "done", "skipped", "已存在中文字幕", zh_srt=str(target))
        media_set(str(video), zh_srt=str(target), translate_done=1)
        return
    if not settings.overwrite_existing:
        local_subtitle = find_local_subtitle(video)
        if local_subtitle is not None:
            finish(job["id"], "done", "skipped", f"已存在本地字幕：{local_subtitle.name}")
            media_set(str(video), translate_done=1)
            add_event(job["id"], f"同目录已有字幕 {local_subtitle.name}，跳过翻译", "info")
            return

    source = existing_ja_work(job, video)
    if not source.is_file():
        fallback = target_paths(video, settings.target_language)[1]
        source = fallback if fallback.is_file() else source
    if not source.is_file():
        advance(job["id"], "asr", 10, "缺少日文字幕，重新转写")
        return

    cues = parse_srt(source.read_text(encoding="utf-8-sig"))
    if not cues:
        finish(job["id"], "done", "skipped", "日文字幕为空")
        return

    # 翻译记忆按渠道分命名空间：机翻结果不能污染大模型缓存。
    # 走降级链时命名空间跟着「实际干活的渠道」走（每批重新算），
    # 免得主渠道恢复后把备用渠道的机翻结果当成自己的缓存直接返回。
    batch_size = max(1, settings.translation_batch_size)
    engine = translator(settings)
    started = time.time()
    hits = 0
    cached_chars = 0
    translated: list[str] = []
    total = len(cues)
    kept = 0  # 翻不过去、保留日文原文的条数

    for start in range(0, total, batch_size):
        check_abort()
        chunk = cues[start:start + batch_size]
        texts = [c.text for c in chunk]
        # 命名空间跟着当前实际干活的渠道走（走降级链时可能是备用渠道）
        provider_now = getattr(engine, "active_name", None) or settings.translate_provider
        model = cache_namespace(provider_now, settings.openai_model,
                                source_language=settings.source_language,
                                target_language=settings.target_language,
                                base_url=settings.openai_base_url)
        cached = tm_lookup(texts, model) if settings.tm_enabled else {}
        result: list[str | None] = [None] * len(chunk)
        missing: list[int] = []
        for i, text in enumerate(texts):
            value = cached.get(f"{model}\x00{text}")
            if value:
                result[i] = value
                hits += 1
                cached_chars += len(text)
            else:
                missing.append(i)

        if missing:
            need = sum(len(texts[i]) for i in missing)
            ensure_budget(need, settings)
            # 翻译引擎内部会重试、拆批、逐条抢救，一卡就是几分钟。
            # 这期间任务表只有「翻译 X/Y 条」不动，用户看不出在干什么，
            # 所以先写一条「正在发第 N 批」的日志，失败时再把原因写进去。
            try:
                outputs = engine.translate([chunk[i] for i in missing])
            except Exception as exc:
                # 这一批没发成功：把预扣的字数退回去，别让预算替失败买单
                counter_add(f"chars:{today()}", -need)
                add_event(job["id"],
                          f"翻译第 {start // batch_size + 1} 批（{start + 1}–"
                          f"{start + len(chunk)} 条）失败：{type(exc).__name__}: {exc}",
                          "error")
                raise
            last_translate_error["text"] = ""
            counter_add("translate.total_chars", need)
            # 主渠道不可用、自动切到备用渠道时如实播报一次，
            # 否则用户只会看到「怎么译文风格变了」而不知道发生了什么
            notes = getattr(engine, "switch_notes", None)
            if notes:
                while notes:
                    add_event(job["id"], notes.pop(0), "warn")
            for i, value in zip(missing, outputs):
                result[i] = value
            # 个别句子反复翻不过时引擎会保留日文原文，这里如实记账并写一条日志，
            # 免得用户看到混杂日文的字幕不知道怎么回事
            missed = getattr(engine, "last_misses", None) or []
            if missed:
                kept += len(missed)
                add_event(job["id"],
                          f"有 {len(missed)} 条反复翻不过，先保留日文原文（例如：{missed[0][:24]}）",
                          "warn")
            if settings.tm_enabled:
                actual_provider = (getattr(engine, "last_provider", None)
                                   or getattr(engine, "active_name", None)
                                   or provider_now)
                actual_model = cache_namespace(
                    actual_provider, settings.openai_model,
                    source_language=settings.source_language,
                    target_language=settings.target_language,
                    base_url=settings.openai_base_url)
                tm_store([(texts[i], result[i] or "") for i in missing], actual_model)

        translated.extend(value or "" for value in result)
        done_ratio = (start + len(chunk)) / total
        update_job(job["id"], progress=70 + int(done_ratio * 29),
                   message=f"翻译 {start + len(chunk)}/{total} 条（缓存命中 {hits}）")

    final_cues = format_cues([Cue(i, c.start, c.end, text)
                              for i, (c, text) in enumerate(zip(cues, translated), 1)])
    atomic_write(target, render_srt(final_cues), overwrite=settings.overwrite_existing)
    elapsed = time.time() - started
    counter_add("translate.wall_seconds", elapsed)
    message = "完成" if not kept else f"完成（{kept} 条保留日文原文）"
    media_set(str(video), zh_srt=str(target), translate_done=1)
    finish(job["id"], "done", "done", message,
           zh_srt=str(target), translate_seconds=elapsed, cached_chars=cached_chars)


HANDLERS = {"scrape": handle_scrape, "extract": handle_extract,
            "asr": handle_asr, "translate": handle_translate}


# --------------------------------------------------------------------- pools


_worker_cap_note: dict[str, int] = {}


def _worker_count(stage: str, settings: Settings) -> int:
    # 刮削以前写死 1；现在可配，但要配合每小时闸门一起用，
    # 开 2 路不会绕过 scrape_hourly_limit 和 scrape_min_interval。
    wanted = max(1, {"scrape": getattr(settings, "scrape_workers", 2),
                     "extract": settings.extract_workers,
                     "asr": settings.asr_workers,
                     "translate": settings.translate_workers}.get(stage, 1))
    if stage != "asr":
        return wanted
    # 转写是唯一会把模型常驻内存的阶段：设置里填了 2 路，机器只剩 3G 时
    # 不能真开 2 路。按当前可用内存给一个硬上限，并且只在数变化时记一次日志。
    suggested = int(suggest_asr_workers(settings).get("suggested_asr_workers") or 1)
    effective = max(1, min(wanted, max(1, suggested)))
    if effective < wanted and _worker_cap_note.get("asr") != wanted:
        _worker_cap_note["asr"] = wanted
        add_event(0, f"转写并发按可用内存从 {wanted} 降到 {effective} 路，"
                     f"避免模型同时驻留把机器打爆", "warn")
    return effective


def _loop(stage: str, index: int) -> None:
    handler = HANDLERS[stage]
    while not stop_event.is_set():
        try:
            settings = current_settings()
            if index >= _worker_count(stage, settings) or blocked(stage):
                stop_event.wait(3)
                continue
            job = claim(stage)
            if job is None:
                stop_event.wait(1.5)
                continue
            add_event(job["id"],
                      f"开始处理「{stage_label(stage)}」：{Path(job['video_path']).name}",
                      "info")
            try:
                handler(job, settings)
            except StaleJobLease as exc:
                # 清理、失效扫描或重新领取已撤销本次租约，晚到结果直接丢弃。
                log.info("discard stale worker result for job %s: %s", job["id"], exc)
            except JobCancelled as exc:
                # 用户点「终止」：直接置失败，不算重试次数，也不自动排队。
                update_job(job["id"], status="failed", error=str(exc),
                           message=str(exc), finished_at=now())
                add_event(job["id"], f"[{stage}] {exc}", "warn")
            except BudgetExceeded as exc:
                update_job(job["id"], status="pending", message=str(exc)[:200],
                           next_attempt_at=budget_block_until["ts"])
                add_event(job["id"], str(exc), "warn")
            except MissingConfigError as exc:
                # 没填接口/密钥：不算失败，不消耗重试次数，挂起等用户在 UI 里配好
                config_wait_reason["text"] = str(exc)[:120]
                config_wait_until["ts"] = time.time() + 300
                update_job(job["id"], status="pending", message=str(exc)[:200],
                           next_attempt_at=time.time() + 300)
                add_event(job["id"], f"[{stage}] 挂起：{exc}", "warn")
            except FatalTranslationError as exc:
                if stage == "translate":
                    last_translate_error["text"] = str(exc)[:200]
                    last_translate_error["ts"] = time.time()
                update_job(job["id"], status="failed", error=str(exc)[:500],
                           message=str(exc)[:200], finished_at=now(), stage=stage)
                add_event(job["id"], f"[{stage}] 不可重试：{exc}", "error")
            except Exception as exc:  # noqa: BLE001
                if stage == "translate":
                    last_translate_error["text"] = f"{type(exc).__name__}: {exc}"[:200]
                    last_translate_error["ts"] = time.time()
                log.exception("job %s stage %s failed", job["id"], stage)
                final = fail(job["id"], f"{type(exc).__name__}: {exc}", stage,
                             job["attempts"], settings.max_attempts)
                if final == "failed" and stage in ("asr", "extract") and not settings.keep_audio:
                    _drop_audio_cache(job)
        except Exception:  # noqa: BLE001  队列本身出错也要活下去
            log.exception("worker %s/%s crashed", stage, index)
            stop_event.wait(5)


def start_pools() -> None:
    if _threads:
        return
    for stage in POOL_STAGES:
        for index in range(MAX_POOL):
            thread = threading.Thread(target=_loop, args=(stage, index), daemon=True,
                                      name=f"{stage}-{index}")
            thread.start()
            _threads.append(thread)


def stop_pools(timeout: float = 5.0) -> None:
    stop_event.set()
    for thread in _threads:
        thread.join(timeout=timeout)
    _threads.clear()


def recover_stale() -> int:
    """进程重启后，把上次跑到一半的任务放回队列。"""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status='pending',message='重启后恢复',lease_id='' "
            "WHERE status='running'")
        return cur.rowcount


# --------------------------------------------------------------------- enqueue


def enqueue_report(root: str | None = None, force: bool = False, limit: int = 0) -> dict:
    """把已索引、条件满足的视频加入队列，并给出「为什么没全进去」的明细。

    起点不再固定是刮削：硬盘上已有音频就从转写开始，已有日文字幕就从翻译开始。
    删了任务再加回来也一样，不会把已经干过的活再干一遍。

    root  限定只处理某个目录（含子目录）；None 表示整库。
    force 用户在 UI 上手动点了「开始处理」，跳过「文件已稳定 120 秒」的闸门。
    limit >0 时最多只入队这么多个（按路径顺序取前面几部），用于先拿几部试水。
    """
    settings = load_settings()
    media_root = Path(settings.media_root).expanduser().resolve()
    scope = Path(root).expanduser().resolve() if root else media_root
    if scope != media_root and not scope.is_relative_to(media_root):
        raise ValueError("目录不在媒体根目录内")

    report = {"queued": 0, "new": 0, "requeued": 0, "already": 0, "done": 0,
              "no_file": 0, "missing": 0, "by_stage": {}}
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM media WHERE status!='missing' ORDER BY path").fetchall()
        # 「源文件已经不在」的索引行不在入队范围里，但必须让 UI 报出来，
        # 否则用户全选一坨目录点入队、结果只看到「没有新增」，会以为功能坏了。
        if scope == media_root:
            clause, params = "1=1", ()
        else:
            clause, params = ("(path=? OR path LIKE ?)",
                              (str(scope), str(scope).rstrip(os.sep) + os.sep + "%"))
        report["missing"] = conn.execute(
            f"SELECT COUNT(*) c FROM media WHERE status='missing' AND {clause}",
            params).fetchone()["c"]
        # 历史任务（完成/失败/跳过/已失效）不能挡住重新入队：只把真正还在
        # pending/running 的任务算「已在队列」，其余记录原行复用重新排队。
        existing_jobs = {r["video_path"]: dict(r) for r in conn.execute(
            "SELECT id, video_path, status, stage FROM jobs").fetchall()}
        media_rows = {r["path"]: dict(r) for r in rows}
        subtitle_dirs: dict[Path, list[str]] = {}

        def directory_names(folder: Path) -> list[str]:
            if folder not in subtitle_dirs:
                try:
                    subtitle_dirs[folder] = [
                        entry.name for entry in os.scandir(folder)
                        if entry.is_file(follow_symlinks=False)
                    ]
                except OSError:
                    subtitle_dirs[folder] = []
            return subtitle_dirs[folder]

        queued = 0
        for row in rows:
            if limit > 0 and queued >= limit:
                break
            video = Path(row["path"])
            if not video.is_file() or video.is_symlink():
                report["no_file"] += 1
                continue
            try:
                resolved = video.resolve()
                if not resolved.is_relative_to(scope):
                    continue
                stat = video.stat()
            except OSError:
                report["no_file"] += 1
                continue
            if not force:
                unchanged = time.time() - datetime.fromisoformat(row["updated_at"]).timestamp()
                if (row["stable_scans"] < 1 or unchanged < settings.min_file_age
                        or stat.st_size != row["size"] or stat.st_mtime != row["mtime"]
                        or time.time() - stat.st_mtime < settings.min_file_age):
                    continue
            existing = existing_jobs.get(str(video))
            if existing and existing["status"] in ("pending", "running"):
                report["already"] += 1
                continue
            stage, extra = resume_stage(
                video, settings, media=media_rows.get(str(video)),
                directory_names=directory_names(video.parent))
            if stage == "done":
                # 已经有中文字幕/本地字幕：不建任务，也不留记录。删了字幕再扫还能重新排队。
                conn.execute("UPDATE media SET translate_done=1 WHERE path=?", (str(video),))
                report["done"] += 1
                continue
            if existing:
                # 复用的历史任务行必须先清掉上一轮残留状态，否则 worker 会把它
                # 当成旧进度继续跑；已抽好的音频/日文字幕由 resume_stage 重新给出。
                conn.execute(
                    "UPDATE jobs SET stage=?, status='pending', attempts=0, next_attempt_at=0, "
                    "progress=0, message='重新加入队列', error='', audio_path=?, ja_srt=?, "
                    "zh_srt='', duration=0, char_count=0, cached_chars=0, detected_language='', "
                    "scrape_round=0, scrape_blocked=0, asr_seconds=0, translate_seconds=0, "
                    "started_at='', finished_at='', lease_id='', updated_at=? WHERE id=?",
                    (stage, extra.get("audio_path", ""), extra.get("ja_srt", ""),
                     time.time(), existing["id"]),
                )
                report["requeued"] += 1
            else:
                columns = {"video_path": str(video), "stage": stage, "status": "pending",
                           "created_at": now(), "updated_at": time.time(), **extra}
                keys = ", ".join(columns)
                marks = ", ".join("?" * len(columns))
                conn.execute(f"INSERT INTO jobs({keys}) VALUES({marks})", tuple(columns.values()))
                existing_jobs[str(video)] = {"status": "pending", "stage": stage}
                report["new"] += 1
            queued += 1
            report["by_stage"][stage] = report["by_stage"].get(stage, 0) + 1
    report["queued"] = queued
    if queued:
        suffix = f"（其中历史记录重新排队 {report['requeued']}）" if report["requeued"] else ""
        add_event(0, f"用户选择目录 {scope}：新入队 {queued} 部{suffix}"
                     + (f"（已有字幕跳过 {report['done']}）" if report["done"] else ""), "info")
    return report


def queue_indexed(root: str | None = None, force: bool = False, limit: int = 0) -> int:
    """老接口：只要入队数量。新代码请用 enqueue_report 拿明细。"""
    return int(enqueue_report(root, force=force, limit=limit)["queued"])


def count_pending(scope: str | None = None) -> dict:
    """给 UI 用：某目录下还有多少没入队、多少在队列里。"""
    settings = load_settings()
    media_root = Path(settings.media_root).expanduser().resolve()
    target_dir = Path(scope).expanduser().resolve() if scope else media_root
    total = queued = 0
    with connect() as conn:
        rows = conn.execute(
            "SELECT m.path AS path, j.status AS status FROM media m "
            "LEFT JOIN jobs j ON j.video_path=m.path "
            "WHERE m.status!='missing'").fetchall()
    for row in rows:
        video = Path(row["path"])
        try:
            if not video.resolve().is_relative_to(target_dir):
                continue
        except OSError:
            continue
        total += 1
        if row["status"] in ("pending", "running"):
            queued += 1
    return {"videos": total, "in_queue": queued, "not_queued": total - queued}


# --------------------------------------------------------------------- stats


def config_ready(settings: Settings) -> bool:
    """当前渠道是否具备发请求的条件。

    谷歌/必应免密钥，永远算就绪；deepl 要 key；openai 要地址+模型+key。
    配了备用渠道时，只要链上有一个能用就算就绪——主 key 失效不该
    把整个队列判成「没配置好」而停在那儿等人工。
    """
    def single(provider: str) -> bool:
        if provider in ("google", "bing"):
            return True
        if provider == "deepl":
            return bool(settings.deepl_api_key)
        return bool(settings.openai_base_url and settings.openai_model
                    and settings.openai_api_key)

    if single(normalize_provider(settings.translate_provider)):
        return True
    return any(single(p) for p in parse_fallback(getattr(settings, "translate_fallback", "")))


MODEL_MEMORY_GB = {"small": 1.0, "medium": 2.4, "large-v3": 4.8}


def _memory_gb() -> tuple[float, float]:
    """(总内存, 当前可用) GB。读不到就给 (0, 0)，界面按「未知」处理。"""
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            values[key] = float(rest.strip().split()[0]) / (1024 * 1024)
        return round(values.get("MemTotal", 0.0), 1), round(values.get("MemAvailable", 0.0), 1)
    except (OSError, ValueError, IndexError):
        return 0.0, 0.0


def suggest_asr_workers(settings: Settings) -> dict:
    """按「可用内存 / 单个模型峰值」给一个转写并发建议。

    单路峰值取实测值（small ≈1.0G，medium ≈2.4G，large-v3 ≈4.8G），
    再留 1.5G 给系统、网页和抽音频，剩下的才拿去开转写。
    """
    total, available = _memory_gb()
    per = MODEL_MEMORY_GB.get(settings.whisper_model, 2.4)
    if available <= 0:
        return {"mem_total_gb": total, "mem_available_gb": 0.0,
                "per_worker_gb": per, "suggested_asr_workers": 0,
                "suggested_note": "读不到内存信息，按经验自己填：8G 机器开 2 路比较稳"}
    usable = max(0.0, available - 1.5)
    suggested = max(1, min(4, int(usable // per)))
    note = (f"可用 {available:.1f}G，{settings.whisper_model} 单路约 {per:.1f}G，"
            f"建议转写并发 {suggested} 路")
    if suggested < settings.asr_workers:
        note += f"；当前填了 {settings.asr_workers} 路，可能被系统 OOM 杀掉"
    return {"mem_total_gb": total, "mem_available_gb": available,
            "per_worker_gb": per, "suggested_asr_workers": suggested,
            "suggested_note": note}


def device_summary(settings: Settings) -> dict:
    """给界面用的一行话：转写固定用 CPU，这里是实际会用的线程数 + 内存建议。"""
    return {
        "device": "cpu",
        "compute_type": "int8",
        "cpu_threads": asr.threads_for(settings.cpu_threads),
        "cpu_count": os.cpu_count() or 1,
        **suggest_asr_workers(settings),
    }


def stats() -> dict:
    with connect() as conn:
        by_status = {r["status"]: r["c"] for r in conn.execute(
            "SELECT status, COUNT(*) c FROM jobs GROUP BY status")}
        by_stage = {r["stage"]: r["c"] for r in conn.execute(
            "SELECT stage, COUNT(*) c FROM jobs WHERE status IN ('pending','running') GROUP BY stage")}
        scrape_rounds = {r["scrape_round"]: r["c"] for r in conn.execute(
            "SELECT scrape_round, COUNT(*) c FROM jobs "
            "WHERE stage='scrape' AND status='pending' GROUP BY scrape_round")}
        row = conn.execute(
            "SELECT COALESCE(SUM(duration),0) d, COALESCE(SUM(asr_seconds),0) a "
            "FROM jobs WHERE duration>0 AND asr_seconds>0").fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(duration),0) d FROM jobs "
            "WHERE status='pending' AND stage IN ('scrape','extract','asr')").fetchone()
        avg = conn.execute(
            "SELECT COALESCE(AVG(duration),0) a FROM jobs WHERE duration>0").fetchone()
        untimed = conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE status='pending' "
            "AND stage IN ('scrape','extract','asr') AND duration<=0").fetchone()["c"]
        indexed = conn.execute("SELECT COUNT(*) c FROM media WHERE status!='missing'").fetchone()["c"]
        missing = conn.execute("SELECT COUNT(*) c FROM media WHERE status='missing'").fetchone()["c"]
        awaiting_cleanup = conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE status='removed'").fetchone()["c"]
    settings = load_settings()

    ratio = (row["d"] / row["a"]) if row and row["a"] > 0 else 0.0
    measured_avg = float(avg["a"] or 0)
    pending_media = float(pending["d"] or 0) + untimed * measured_avg if ratio > 0 else 0.0
    eta = (pending_media / ratio) if ratio > 0 and pending_media > 0 else None

    return {
        "total": sum(by_status.values()),
        "done": by_status.get("done", 0),
        "failed": by_status.get("failed", 0),
        "skipped": by_status.get("skipped", 0),
        "running": by_status.get("running", 0),
        "pending": by_status.get("pending", 0),
        "removed": by_status.get("removed", 0),
        "indexed_videos": indexed,
        "missing_videos": missing,
        "awaiting_cleanup": awaiting_cleanup,
        "by_stage": by_stage,
        # 刮削轮次分布：第 1 轮还有多少、第 2 轮还有多少……给 UI 和 AI 看进度
        "scrape_rounds": scrape_rounds,
        "paused": pause_event.is_set(),
        "pause_reason": pause_info["reason"],
        "blocked": blocked(),
        "asr_ratio": round(ratio, 2),               # 每 1 秒实际耗时处理多少秒素材
        "pending_media_seconds": round(pending_media),
        "eta_seconds": round(eta) if eta else None,
        "chars_today": int(counter_get(f"chars:{today()}")),
        "daily_char_budget": settings.daily_char_budget,
        "chars_total": int(counter_get("translate.total_chars")),
        "workers": {"scrape": _worker_count("scrape", settings),
                    "extract": _worker_count("extract", settings),
                    "asr": _worker_count("asr", settings),
                    "translate": _worker_count("translate", settings)},
        "asr_workers_configured": settings.asr_workers,
        "aborting": aborting(),
        "translate_api": {**limiter.snapshot(),
                          "last_error": last_translate_error["text"],
                          "last_error_age": (int(time.time() - last_translate_error["ts"])
                                             if last_translate_error["ts"] else -1)},
        "config_ready": config_ready(settings),
        "translate_provider": normalize_provider(settings.translate_provider),
        # 备用渠道串（空 = 没配降级）。UI 拿它判断要不要提醒「主渠道挂了」
        "translate_fallback": getattr(settings, "translate_fallback", "") or "",
        # 转写固定 CPU+int8，这里只是实际线程数，方便对照设置
        "asr_device": device_summary(settings),
    }
