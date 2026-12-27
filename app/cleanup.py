"""清理与重置。

清理允许动配置/数据目录（DATA_DIR）里的数据库记录和缓存：
任务记录、媒体索引、失效记录、翻译记忆、抽取音频、临时工作字幕。
铁律：
- 媒体库（所有媒体目录）里的文件一律只读/只写、绝不删除，包括程序写进去的
  和原本自带的字幕，不管能不能识别，任何清理入口都不碰；
- 原视频永远不碰；
- 作用范围限制在媒体根目录内，路径逃逸直接报错。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import AUDIO_DIR, DATA_DIR
from .db import add_event, connect, media_set
from .pipeline import WORK_DIR, audio_path_for, ja_work_path_for
from .subtitles import assert_subtitle_path

# 可清理的配置/数据库/缓存项。媒体库里的字幕（subtitles）永远不在可清理列表里。
ITEMS = ("jobs", "orphans", "index", "work", "audio", "tm")


def _scope(media_root: str, scope: str) -> Path:
    """把 scope 解析成绝对路径，并保证它落在媒体根目录内。"""
    root = Path(media_root).expanduser().resolve()
    if not scope:
        return root
    path = Path(scope).expanduser().resolve()
    if path != root and not path.is_relative_to(root):
        raise ValueError("目录不在媒体根目录内")
    return path


def _like(scope_path: Path, root: Path) -> tuple[str, tuple[Any, ...]]:
    """生成 media/jobs 的 ``path`` 前缀条件。scope 就是根目录时不加限制。"""
    if scope_path == root:
        return "1=1", ()
    prefix = str(scope_path).rstrip(os.sep) + os.sep
    return "(path = ? OR path LIKE ?)", (str(scope_path), prefix + "%")


def _job_where(scope_path: Path, root: Path) -> tuple[str, tuple[Any, ...]]:
    if scope_path == root:
        return "1=1", ()
    prefix = str(scope_path).rstrip(os.sep) + os.sep
    return "(video_path = ? OR video_path LIKE ?)", (str(scope_path), prefix + "%")


def _dir_stat(path: Path) -> tuple[int, int]:
    """(文件数, 字节数)"""
    if not path.exists():
        return 0, 0
    files = 0
    size = 0
    for current, _dirs, names in os.walk(path, followlinks=False):
        for name in names:
            try:
                size += (Path(current) / name).stat().st_size
                files += 1
            except OSError:
                pass
    return files, size


def _orphan_media(scope_path: Path, root: Path) -> list[str]:
    """源文件已不存在的索引行（只在这个 scope 内）。"""
    where, params = _like(scope_path, root)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT path FROM media WHERE status='missing' AND {where}", params).fetchall()
    return [r["path"] for r in rows]


def _cache_roots() -> tuple[Path, ...]:
    """允许清理的缓存根目录；数据库文件、媒体目录都不在列表里。"""
    return (AUDIO_DIR.expanduser().resolve(), WORK_DIR.expanduser().resolve())


def _is_cache_file(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if not resolved.is_file():
        return False
    return any(resolved.is_relative_to(root) for root in _cache_roots())


def artifacts_for(paths: list[str], target_language: str = "zh-CN",
                  rows: list[dict] | None = None) -> list[Path]:
    """这些视频对应的**缓存**产物：抽取音频 / 工作目录临时字幕。

    只返回 DATA_DIR/audio 与 DATA_DIR/work 里的文件；媒体库旁的
    `.ja.srt` / `.zh-CN.srt` 永远不进入删除清单。``target_language`` 参数仅为
    兼容旧调用保留。
    """
    del target_language
    out: list[Path] = []
    for video in paths:
        video_path = Path(video)
        out.append(audio_path_for(video_path))
        out.append(ja_work_path_for(video_path))
    for row in rows or []:
        for key in ("audio_path", "ja_srt"):
            value = (row.get(key) or "").strip()
            if value:
                out.append(Path(value))
    # 去重、只保留缓存目录里真实存在的文件
    seen: set[str] = set()
    uniq: list[Path] = []
    for path in out:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        if _is_cache_file(resolved):
            uniq.append(resolved)
    return uniq


def _scoped_cache(scope_path: Path, root: Path, target_language: str,
                  kind: str) -> list[Path]:
    """范围内媒体的缓存；子目录清理绝不退化成删除整个全局缓存目录。"""
    base = (WORK_DIR if kind == "work" else AUDIO_DIR).expanduser().resolve()
    if not base.exists():
        return []
    if scope_path == root:
        return [p for p in base.rglob("*") if p.is_file()]
    where_media, params_media = _like(scope_path, root)
    where_job, params_job = _job_where(scope_path, root)
    with connect() as conn:
        paths = [r["path"] for r in conn.execute(
            f"SELECT path FROM media WHERE {where_media}", params_media).fetchall()]
        paths += [r["video_path"] for r in conn.execute(
            f"SELECT video_path FROM jobs WHERE {where_job}", params_job).fetchall()]
    rows = _jobs_for(paths)
    out = []
    for path in artifacts_for(paths, target_language, rows):
        try:
            if path.resolve().is_relative_to(base):
                out.append(path)
        except OSError:
            continue
    return out


def _jobs_for(paths: list[str]) -> list[dict]:
    if not paths:
        return []
    with connect() as conn:
        marks = ",".join("?" * len(paths))
        rows = conn.execute(
            f"SELECT * FROM jobs WHERE video_path IN ({marks})", paths).fetchall()
    return [dict(r) for r in rows]


def delete_jobs(job_ids: list[int], target_language: str = "zh-CN",
                subtitles: bool = False, audio: bool = True,
                reset_manifest: bool = True) -> dict[str, Any]:
    """删任务记录，并清掉它们对应的缓存音频/工作字幕。

    媒体库里的 `.zh-CN.srt` / `.ja.srt` 永远不删；``subtitles`` 参数仅为兼容
    旧接口保留，不再有任何删除媒体字幕的效果。
    """
    del subtitles
    if not job_ids:
        return {"jobs": 0, "files": 0, "errors": []}
    with connect() as conn:
        marks = ",".join("?" * len(job_ids))
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM jobs WHERE id IN ({marks})", job_ids).fetchall()]
    active = [r["id"] for r in rows if r["status"] == "running"]
    if active:
        raise ValueError(f"任务 {active} 正在运行，请先终止并等待 worker 退出后再清理")
    paths = [r["video_path"] for r in rows]
    victims = artifacts_for(paths, target_language, rows)
    removed = 0
    errors: list[str] = []
    for path in victims:
        if path.suffix.lower() in {".wav", ".m4a", ".mp3", ".flac"} and not audio:
            continue
        if path.name.endswith((".mp4", ".mkv", ".avi", ".ts", ".m2ts", ".mov", ".rmvb", ".wmv")):
            continue  # 原视频永不删除，双保险
        try:
            if path.suffix.lower() == ".srt":
                assert_subtitle_path(path)
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except Exception as exc:                      # noqa: BLE001 - 单文件失败不中断
            errors.append(f"{path}: {exc}")
    with connect() as conn:
        conn.execute(f"DELETE FROM events WHERE job_id IN ({marks})", job_ids)
        cur = conn.execute(f"DELETE FROM jobs WHERE id IN ({marks})", job_ids)
        deleted = cur.rowcount
    if reset_manifest:
        for path in paths:
            media_set(path, audio="", ja_srt="", zh_srt="", asr_done=0,
                      translate_done=0, scrape_state="", cache_fingerprint="")
    if deleted:
        add_event(0, f"删除 {deleted} 条任务记录，清掉 {removed} 个缓存文件（媒体库字幕保留）", "warn")
    return {"jobs": deleted, "files": removed, "errors": errors}


def _cache_only(paths: list[Path], media_root: Path) -> list[Path]:
    """只保留缓存目录（DATA_DIR 内）里的文件，媒体目录里的一律丢掉。"""
    data_root = DATA_DIR.expanduser().resolve()
    out: list[Path] = []
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(data_root):
            continue
        if resolved.is_relative_to(media_root):
            continue
        if any(resolved.is_relative_to(root) for root in _cache_roots()):
            out.append(path)
    return out


def orphans_cache_artifacts(paths: list[str], target_language: str,
                            rows: list[dict] | None = None,
                            media_root: Path | None = None) -> list[Path]:
    """失效记录能清的产物：只限缓存（音频 / 工作字幕），媒体目录的 .srt 不碰。"""
    candidates = artifacts_for(paths, target_language, rows)
    root = (media_root or Path("/media")).expanduser().resolve()
    return _cache_only(candidates, root)


def delete_orphans(scope_path: Path, root: Path, target_language: str = "zh-CN") -> dict[str, Any]:
    """删掉「源文件已不存在」的那批索引、任务记录与缓存产物。

    缓存产物只限 DATA_DIR 里的音频/工作字幕；媒体目录里的 `.srt` 字幕一个都不碰。
    """
    paths = _orphan_media(scope_path, root)
    if not paths:
        return {"index": 0, "jobs": 0, "files": 0, "errors": []}
    rows = _jobs_for(paths)
    victims = orphans_cache_artifacts(paths, target_language, rows, root)
    removed = 0
    errors: list[str] = []
    for path in victims:
        try:
            if path.suffix.lower() == ".srt":
                assert_subtitle_path(path)
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except Exception as exc:                      # noqa: BLE001
            errors.append(f"{path}: {exc}")
    ids = [r["id"] for r in rows]
    with connect() as conn:
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM events WHERE job_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM jobs WHERE id IN ({marks})", ids)
        marks = ",".join("?" * len(paths))
        conn.execute(f"DELETE FROM media WHERE path IN ({marks})", paths)
    add_event(0, f"清理已删除文件的记录：{len(paths)} 部影片、{len(ids)} 条任务、"
              f"{removed} 个缓存文件（媒体目录字幕不删）", "warn")
    return {"index": len(paths), "jobs": len(ids), "files": removed, "errors": errors}


def preview(media_root: str, scope: str = "", target_language: str = "zh-CN",
            items: list[str] | None = None) -> dict[str, Any]:
    """先算清楚清理会删多少，不执行任何删除。媒体库文件不计入、也永远不会删。"""
    root = Path(media_root).expanduser().resolve()
    scope_path = _scope(media_root, scope)
    wanted = [i for i in (items or ITEMS) if i in ITEMS]
    out: dict[str, Any] = {"scope": str(scope_path), "root": str(root),
                           "media_root": str(root), "items": {}}
    where_media, params_media = _like(scope_path, root)
    where_job, params_job = _job_where(scope_path, root)

    if "jobs" in wanted:
        with connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM jobs WHERE {where_job}", params_job).fetchone()
            per = conn.execute(
                f"SELECT status, COUNT(*) AS n FROM jobs WHERE {where_job} GROUP BY status",
                params_job).fetchall()
        out["items"]["jobs"] = {"count": row["n"],
                                "by_status": {r["status"]: r["n"] for r in per}}

    if "index" in wanted:
        with connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM media WHERE {where_media}", params_media).fetchone()
        out["items"]["index"] = {"count": row["n"]}

    if "orphans" in wanted:
        paths = _orphan_media(scope_path, root)
        rows = _jobs_for(paths)
        victims = orphans_cache_artifacts(paths, target_language, rows, root)
        out["items"]["orphans"] = {
            "count": len(paths),
            "videos": len(paths),
            "jobs": len(rows),
            "files": len(victims),
            "bytes": sum(p.stat().st_size for p in victims),
            "samples": paths[:5],
        }

    if "work" in wanted:
        found = _scoped_cache(scope_path, root, target_language, "work")
        out["items"]["work"] = {"count": len(found),
                                "bytes": sum(p.stat().st_size for p in found),
                                "path": str(WORK_DIR)}

    if "audio" in wanted:
        found = _scoped_cache(scope_path, root, target_language, "audio")
        out["items"]["audio"] = {"count": len(found),
                                 "bytes": sum(p.stat().st_size for p in found),
                                 "path": str(AUDIO_DIR)}

    if "tm" in wanted:
        with connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM tm").fetchone()
        out["items"]["tm"] = {"count": row["n"]}

    return out


def clean(media_root: str, scope: str = "", target_language: str = "zh-CN",
          items: list[str] | None = None, also_remove_video_lock: bool = True) -> dict[str, Any]:
    """执行清理：配置目录/数据库/缓存可清，媒体库里的文件一律不删。

    不会删除媒体库目录里的任何文件（包括所有 `.srt` 字幕与原视频）。
    """
    del also_remove_video_lock
    root = Path(media_root).expanduser().resolve()
    scope_path = _scope(media_root, scope)
    wanted = [i for i in (items or ITEMS) if i in ITEMS]
    result: dict[str, Any] = {"scope": str(scope_path), "items": {},
                              "errors": []}
    if not wanted:
        return result
    where_media, params_media = _like(scope_path, root)
    where_job, params_job = _job_where(scope_path, root)

    if any(item in wanted for item in ("jobs", "orphans", "work", "audio")):
        with connect() as conn:
            active = [r["id"] for r in conn.execute(
                f"SELECT id FROM jobs WHERE status='running' AND {where_job}",
                params_job).fetchall()]
        if active:
            raise ValueError(f"范围内仍有运行中任务 {active}，请先终止并等待退出后再清理")

    if "jobs" in wanted:
        with connect() as conn:
            ids = [r["id"] for r in conn.execute(
                f"SELECT id FROM jobs WHERE {where_job}", params_job).fetchall()]
            if ids:
                marks = ",".join("?" * len(ids))
                conn.execute(f"DELETE FROM events WHERE job_id IN ({marks})", ids)
                conn.execute(f"DELETE FROM jobs WHERE id IN ({marks})", ids)
        result["items"]["jobs"] = len(ids)

    if "index" in wanted:
        with connect() as conn:
            cur = conn.execute(f"DELETE FROM media WHERE {where_media}", params_media)
            result["items"]["index"] = cur.rowcount

    if "orphans" in wanted:
        res = delete_orphans(scope_path, root, target_language)
        result["items"]["orphans"] = res["index"]
        result["errors"].extend(res["errors"])

    if "work" in wanted:
        found = _scoped_cache(scope_path, root, target_language, "work")
        for path in found:
            try:
                path.unlink()
                result["items"]["work"] = result["items"].get("work", 0) + 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                result["errors"].append(f"{path}: {exc}")

    if "audio" in wanted:
        found = _scoped_cache(scope_path, root, target_language, "audio")
        for path in found:
            try:
                path.unlink()
                result["items"]["audio"] = result["items"].get("audio", 0) + 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                result["errors"].append(f"{path}: {exc}")

    if "tm" in wanted:
        with connect() as conn:
            cur = conn.execute("DELETE FROM tm")
            result["items"]["tm"] = cur.rowcount

    label = " / ".join(f"{k} {v}" for k, v in result["items"].items())
    add_event(0, f"清理（范围 {scope_path}）：{label or '无可清理项'}（媒体库文件未删除）", "info")
    return result


def disk_usage() -> dict[str, Any]:
    """数据目录占了多少，给设置页一个直观数字。"""
    out: dict[str, Any] = {}
    for key, path in (("data", DATA_DIR), ("work", WORK_DIR), ("audio", AUDIO_DIR)):
        n, b = _dir_stat(path)
        out[key] = {"path": str(path), "files": n, "bytes": b}
    return out