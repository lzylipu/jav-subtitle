"""SQLite storage: schema, settings, job queue, translation memory, counters."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from . import secretbox
from .config import DB_PATH, ENCRYPTED_FIELDS, Settings

BEIJING = timezone(timedelta(hours=8))  # 项目写死北京时间，跟容器 TZ 无关

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS media (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    stable_scans INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'present',
    scrape_state TEXT NOT NULL DEFAULT '',
    ja_srt TEXT NOT NULL DEFAULT '',
    zh_srt TEXT NOT NULL DEFAULT '',
    audio TEXT NOT NULL DEFAULT '',
    asr_done INTEGER NOT NULL DEFAULT 0,
    translate_done INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL DEFAULT '',
    cache_fingerprint TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_path TEXT NOT NULL UNIQUE,
    priority INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT 'scrape',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    progress INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    audio_path TEXT NOT NULL DEFAULT '',
    ja_srt TEXT NOT NULL DEFAULT '',
    zh_srt TEXT NOT NULL DEFAULT '',
    duration REAL NOT NULL DEFAULT 0,
    char_count INTEGER NOT NULL DEFAULT 0,
    cached_chars INTEGER NOT NULL DEFAULT 0,
    detected_language TEXT NOT NULL DEFAULT '',
    scrape_round INTEGER NOT NULL DEFAULT 0,
    scrape_blocked INTEGER NOT NULL DEFAULT 0,
    asr_seconds REAL NOT NULL DEFAULT 0,
    translate_seconds REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0,
    lease_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_jobs_queue ON jobs(status, stage, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_jobs_updated ON jobs(updated_at);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id, id);

CREATE TABLE IF NOT EXISTS tm (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counters (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 0
);
"""


def now() -> str:
    # 固定北京时间（UTC+8），不依赖容器 TZ / 宿主机时区；日志和任务时间都按这个走
    return datetime.now(BEIJING).isoformat(timespec="seconds")


def today() -> str:
    return datetime.now(BEIJING).strftime("%Y-%m-%d")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """与旧版不同：这里显式 close，避免 2000 个任务把连接句柄耗光。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# 老库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加字段，
# 所以升级时要把新列逐条补上（重复执行无害）。
MIGRATIONS = (
    ("jobs", "scrape_round", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "scrape_blocked", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "lease_id", "TEXT NOT NULL DEFAULT ''"),
    # 媒体索引从「有没有这个文件」升级成「这部片干到哪一步了」。
    # 全部按视频路径记录，删任务不会把进度一起删掉。
    ("media", "status", "TEXT NOT NULL DEFAULT 'present'"),
    ("media", "scrape_state", "TEXT NOT NULL DEFAULT ''"),
    ("media", "ja_srt", "TEXT NOT NULL DEFAULT ''"),
    ("media", "zh_srt", "TEXT NOT NULL DEFAULT ''"),
    ("media", "audio", "TEXT NOT NULL DEFAULT ''"),
    ("media", "asr_done", "INTEGER NOT NULL DEFAULT 0"),
    ("media", "translate_done", "INTEGER NOT NULL DEFAULT 0"),
    ("media", "fingerprint", "TEXT NOT NULL DEFAULT ''"),
    ("media", "cache_fingerprint", "TEXT NOT NULL DEFAULT ''"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    # 刮削是新的第一道阶段：老库里还没抽音频的 extract 任务要回到 scrape 重新排队，
    # 否则升级后这批片子会跳过刮削直接去抽音频。已经抽好音频（audio_path 有值）
    # 和已经在转写/翻译的任务保持原位，不白跑一趟。
    conn.execute(
        "UPDATE jobs SET stage='scrape', scrape_round=0, scrape_blocked=0 "
        "WHERE stage='extract' AND status IN ('pending','failed') AND audio_path=''")


def init_db() -> None:
    _CLAIM.job_id = None
    _CLAIM.lease_id = ""
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


# ---------------------------------------------------------------- settings


def load_settings() -> Settings:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='main'").fetchone()
    if not row:
        return Settings()
    data = json.loads(row["value"])
    # 落库时密钥是密文；这里解密回明文只给进程内存用，不经过任何 API。
    for field in ENCRYPTED_FIELDS:
        if isinstance(data.get(field), str):
            data[field] = secretbox.decrypt(data[field])
    return Settings.from_dict(data)


def save_settings(settings: Settings) -> None:
    data = asdict(settings)
    for field in ENCRYPTED_FIELDS:
        if isinstance(data.get(field), str):
            data[field] = secretbox.encrypt(data[field])
    payload = json.dumps(data, ensure_ascii=False)
    with _LOCK, connect() as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES('main',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (payload,),
        )


# ---------------------------------------------------------------- events


def add_event(job_id: int, message: str, level: str = "info") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO events(job_id,created_at,level,message) VALUES(?,?,?,?)",
            (job_id, now(), level, message[:2000]),
        )


def job_events(job_id: int, limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?", (job_id, limit)
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------------------------------------------------------------- queue


class StaleJobLease(RuntimeError):
    """任务已被删除、替换或取消后，旧 worker 试图继续写入。"""


_CLAIM = threading.local()


def claim(stage: str) -> dict[str, Any] | None:
    """原子领取任务并颁发运行租约，旧 worker 的晚到写入必须被拒绝。"""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM jobs WHERE status='pending' AND stage=? "
            "AND next_attempt_at<=? ORDER BY priority DESC, id LIMIT 1",
            (stage, datetime.now(timezone.utc).timestamp()),
        ).fetchone()
        if row is None:
            return None
        lease = secrets.token_urlsafe(18)
        conn.execute(
            "UPDATE jobs SET status='running',lease_id=?,updated_at=?,started_at=CASE WHEN started_at='' "
            "THEN ? ELSE started_at END WHERE id=?",
            (lease, datetime.now(timezone.utc).timestamp(), now(), row["id"]),
        )
        data = dict(row)
    data["status"] = "running"
    data["lease_id"] = lease
    _CLAIM.job_id = data["id"]
    _CLAIM.lease_id = lease
    return data


def update_job(job_id: int, **fields: Any) -> None:
    if not fields:
        return
    expected_lease = fields.pop("expected_lease", None)
    if expected_lease is None and getattr(_CLAIM, "job_id", None) == job_id:
        expected_lease = getattr(_CLAIM, "lease_id", "")
    fields["updated_at"] = datetime.now(timezone.utc).timestamp()
    keys = ", ".join(f"{k}=?" for k in fields)
    with connect() as conn:
        if expected_lease:
            cur = conn.execute(
                f"UPDATE jobs SET {keys} WHERE id=? AND lease_id=? AND status='running'",
                (*fields.values(), job_id, expected_lease))
            if cur.rowcount == 0:
                raise StaleJobLease(f"任务 {job_id} 已被取消、删除或重新领取，停止旧 worker 写入")
        else:
            conn.execute(f"UPDATE jobs SET {keys} WHERE id=?", (*fields.values(), job_id))


STAGE_LABELS = {"scrape": "刮削", "extract": "抽音频", "asr": "转写", "translate": "翻译"}


def stage_label(stage: str) -> str:
    return STAGE_LABELS.get(stage, stage)


def advance(job_id: int, stage: str, progress: int, message: str, **extra: Any) -> None:
    """把任务推进到下一阶段并重新置为 pending。"""
    payload = {
        "stage": stage,
        "status": "pending",
        "progress": progress,
        "message": message,
        "attempts": 0,
        "next_attempt_at": 0.0,
        **extra,
    }
    update_job(job_id, **payload)
    # 阶段切换写一条事件：日志页靠这个显示「进度走到哪一步了」
    add_event(job_id, f"进入「{stage_label(stage)}」阶段：{message}", "info")


STATUS_LABELS = {"done": "完成", "failed": "失败", "skipped": "跳过",
                 "pending": "待处理", "running": "处理中"}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def finish(job_id: int, stage: str, status: str = "done", message: str = "", **extra: Any) -> None:
    level = "info" if status == "done" else "warn"
    tail = (message or "").strip()
    # 日志给用户看，别中英混排：done/done 这种原样吐出来很怪
    # stage 有时传的是 "done" 这种终态而不是阶段名（pipeline 收尾就是这么调的），
    # 认不出是真阶段就别硬塞进文案里
    if stage in STAGE_LABELS:
        head = f"任务{status_label(status)}（{STAGE_LABELS[stage]}阶段）"
    else:
        head = f"任务{status_label(status)}"
    # message 常常就是「完成」两个字，跟状态重复，没必要写成「任务完成：完成」
    if not tail or tail == status_label(status):
        add_event(job_id, head, level)
    else:
        add_event(job_id, f"{head}：{tail}", level)
    update_job(
        job_id,
        stage=stage,
        status=status,
        progress=100,
        message=message,
        error="",
        finished_at=now(),
        **extra,
    )


def fail(job_id: int, error: str, stage: str, attempts: int, max_attempts: int, base_delay: float = 30.0) -> str:
    """失败处理：未超过上限则退避重排，超过则标记 failed。返回最终 status。"""
    message = error[:500]
    if attempts + 1 >= max_attempts:
        update_job(
            job_id,
            attempts=attempts + 1,
            status="failed",
            error=message,
            message=message,
            finished_at=now(),
        )
        add_event(job_id, f"[{stage}] 最终失败：{error[:800]}", "error")
        return "failed"
    delay = min(base_delay * (2 ** attempts), 3600)
    update_job(
        job_id,
        attempts=attempts + 1,
        status="pending",
        stage=stage,
        error=message,
        message=f"{message}（{int(delay)} 秒后重试）",
        next_attempt_at=datetime.now(timezone.utc).timestamp() + delay,
    )
    add_event(job_id, f"[{stage}] 第 {attempts + 1} 次失败，{int(delay)} 秒后重试：{error[:600]}", "warn")
    return "pending"


# ---------------------------------------------------------------- translation memory


def tm_lookup(texts: list[str], model: str) -> dict[str, str]:
    if not texts:
        return {}
    keys = [f"{model}\x00{t}" for t in texts]
    found: dict[str, str] = {}
    with connect() as conn:
        for chunk_start in range(0, len(keys), 400):
            chunk = keys[chunk_start:chunk_start + 400]
            marks = ",".join("?" * len(chunk))
            rows = conn.execute(f"SELECT key,target FROM tm WHERE key IN ({marks})", chunk).fetchall()
            for row in rows:
                found[row["key"]] = row["target"]
    return found


def tm_store(pairs: list[tuple[str, str, str]], model: str) -> None:
    if not pairs:
        return
    stamp = now()
    with connect() as conn:
        conn.executemany(
            "INSERT INTO tm(key,source,target,created_at) VALUES(?,?,?,?) ON CONFLICT(key) DO NOTHING",
            [(f"{model}\x00{src}", src, tgt, stamp) for src, tgt in pairs],
        )


# ---------------------------------------------------------------- counters


def counter_add(key: str, value: float) -> float:
    with connect() as conn:
        conn.execute(
            "INSERT INTO counters(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
            (key, value),
        )
        row = conn.execute("SELECT value FROM counters WHERE key=?", (key,)).fetchone()
    return float(row["value"]) if row else value


def counter_get(key: str) -> float:
    with connect() as conn:
        row = conn.execute("SELECT value FROM counters WHERE key=?", (key,)).fetchone()
    return float(row["value"]) if row else 0.0


def counter_reserve(key: str, need: float, budget: float) -> tuple[bool, float]:
    """原子地「检查预算并预扣」，返回 (是否允许, 扣之前的已用量)。

    以前是 counter_get 看一眼、发完请求再 counter_add，多线程时两个 worker
    会同时判定「还剩够」，一起把额度打穿。这里把判断和记账放进同一个
    BEGIN IMMEDIATE 事务，谁能扣到谁才发请求。
    """
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM counters WHERE key=?", (key,)).fetchone()
        used = float(row["value"]) if row else 0.0
        if budget > 0 and used + need > budget:
            return False, used
        conn.execute(
            "INSERT INTO counters(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
            (key, float(need)),
        )
    return True, used


# ---------------------------------------------------------------- media manifest


def source_fingerprint(video: Path, stat: os.stat_result | None = None) -> str:
    """轻量源文件指纹：大小 + 首尾各 1MiB，避免为队列重哈希整部电影。"""
    info = stat or video.stat()
    digest = hashlib.sha256()
    digest.update(str(info.st_size).encode("ascii"))
    with video.open("rb") as handle:
        digest.update(handle.read(1024 * 1024))
        if info.st_size > 1024 * 1024:
            handle.seek(max(0, info.st_size - 1024 * 1024))
            digest.update(handle.read(1024 * 1024))
    return f"{info.st_size}:{digest.hexdigest()}"


def media_cache_matches(media: dict[str, Any], video: Path) -> bool:
    """只有产物指纹与当前源文件一致，路径哈希缓存才允许续跑。"""
    if not media:
        return True
    try:
        info = video.stat()
    except OSError:
        return False
    cached = str(media.get("cache_fingerprint") or "")
    if cached:
        return cached == source_fingerprint(video, info)
    # 老库没有产物指纹时保留兼容；但扫描已确认文件发生变化就必须重来。
    return media.get("size") == info.st_size and media.get("mtime") == info.st_mtime


MEDIA_STATE_FIELDS = ("status", "scrape_state", "ja_srt", "zh_srt", "audio",
                      "asr_done", "translate_done", "cache_fingerprint")


def media_get(path: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM media WHERE path=?", (path,)).fetchone()
    return dict(row) if row else None


def media_set(path: str, **fields: Any) -> None:
    """按视频路径记「这部片干到哪了」。不认识的字段直接丢掉。"""
    data = {k: v for k, v in fields.items() if k in MEDIA_STATE_FIELDS}
    if not data:
        return
    keys = ", ".join(f"{k}=?" for k in data)
    with connect() as conn:
        conn.execute(f"UPDATE media SET {keys} WHERE path=?", (*data.values(), str(path)))


def media_missing(root: str, seen: set[str]) -> int:
    """把 root 下这次没扫到的索引行标成 missing，并把它们的未完成任务也标掉。

    只标记、不删除：用户想彻底清掉时走「清理 / 删除已失效记录」，
    那时候才连同日志、音频、字幕一起删。
    """
    prefix = root.rstrip(os.sep) + os.sep
    with connect() as conn:
        rows = conn.execute(
            "SELECT path FROM media WHERE (path=? OR path LIKE ?) AND status!='missing'",
            (root, prefix + "%")).fetchall()
        stale = [r["path"] for r in rows if r["path"] not in seen]
        for path in stale:
            conn.execute("UPDATE media SET status='missing' WHERE path=?", (path,))
            # 已经完成/跳过的历史不动，只把还没跑完的从队列里摘出去
            conn.execute(
                "UPDATE jobs SET status='removed',message='源文件已不存在',lease_id='' "
                "WHERE video_path=? AND status IN ('pending','failed','running')", (path,))
    return len(stale)


def media_restore(paths: set[str]) -> int:
    """文件回来了：索引恢复 present，之前被摘掉的任务重新排队。"""
    if not paths:
        return 0
    items = list(paths)
    with connect() as conn:
        marks = ",".join("?" * len(items))
        conn.execute(f"UPDATE media SET status='present' WHERE path IN ({marks})", items)
        cur = conn.execute(
            f"UPDATE jobs SET status='pending', message='文件回来了，重新排队' "
            f"WHERE video_path IN ({marks}) AND status='removed'", items)
        return cur.rowcount
