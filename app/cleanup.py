"""清理与重置。

用户会在跑了半截、想改配置重来的时候卡住：没有地方删任务、删索引、删跑坏的字幕。
这里把所有「重来」要用到的动作集中起来，全部走同一个入口，且**必须先预览再执行**。

铁律：
- 只删数据库记录、工作目录里的中间文件、以及媒体目录里的 `.srt` 字幕；
- 永远不碰原视频（扩展名白名单 + 后缀检查双重拦）；
- 删除范围一律限制在媒体根目录内，路径逃逸直接报错。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import AUDIO_DIR, DATA_DIR, VIDEO_EXTENSIONS
from .db import add_event, connect, media_set
from .pipeline import WORK_DIR, audio_path_for, ja_work_path_for
from .subtitles import assert_subtitle_path, target_paths

# 可清理的项。顺序就是 UI 上的顺序。
# orphans = 源文件已经不在、但索引/任务/产物还留着的记录，单独列一项，
# 让用户能「一键删干净」，不用为了清几千条死记录去删整个库。
ITEMS = ("jobs", "orphans", "index", "subtitles", "work", "audio", "tm")


def _subtitle_kinds(target_language: str) -> tuple[str, ...]:
    lang = (target_language or "zh-CN").replace("_", "-")
    return (f".{lang}.srt", ".ja.srt")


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


def _iter_subtitles(scope_path: Path, kinds: tuple[str, ...]):
    if not scope_path.is_dir():
        return
    for current, dirs, files in os.walk(scope_path, followlinks=False):
        dirs[:] = [d for d in dirs if d not in {"@eaDir", "#recycle", ".Trash"}]
        for name in files:
            if name.endswith(kinds):
                yield Path(current) / name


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


def artifacts_for(paths: list[str], target_language: str,
                  rows: list[dict] | None = None) -> list[Path]:
    """这些视频对应的中间产物（音频 / 工作字幕 / 旁边的 .ja.srt / 中文成品）。

    老任务按 job id 命名的文件也一起算进来，否则删任务只删记录、文件永远留在盘上。
    """
    out: list[Path] = []
    for video in paths:
        video_path = Path(video)
        out.append(audio_path_for(video_path))
        out.append(ja_work_path_for(video_path))
        target, sidecar_ja = target_paths(video_path, target_language)
        out.extend([sidecar_ja, target])
    for row in rows or []:
        for key in ("audio_path", "ja_srt", "zh_srt"):
            value = (row.get(key) or "").strip()
            if value:
                out.append(Path(value))
    # 去重且只保留存在的
    seen: set[str] = set()
    uniq: list[Path] = []
    for path in out:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if path.exists():
            uniq.append(path)
    return uniq


def _scoped_cache(scope_path: Path, root: Path, target_language: str,
                  kind: str) -> list[Path]:
    """范围内媒体的缓存；子目录清理绝不退化成删除整个全局缓存目录。"""
    base = (WORK_DIR if kind == "work" else AUDIO_DIR).expanduser().resolve()
    if scope_path == root:
        return [p for p in base.rglob("*") if p.is_file()] if base.exists() else []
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
                subtitles: bool = True, audio: bool = True,
                reset_manifest: bool = True) -> dict[str, Any]:
    """删任务记录，并把它们产出的音频/字幕一并删掉。

    只删 .srt 和抽出来的音频，永远不碰原视频；路径不在媒体根目录内的一律跳过。
    索引里的进度（media 表）同步清空，否则下次入队会以为「已经做过了」。
    """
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
        if not subtitles and path.suffix.lower() == ".srt":
            continue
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
        add_event(0, f"删除 {deleted} 条任务记录，清掉 {removed} 个产物文件", "warn")
    return {"jobs": deleted, "files": removed, "errors": errors}


def _cache_only(paths: list[Path], media_root: Path) -> list[Path]:
    """只保留缓存目录（DATA_DIR 内）里的文件，媒体目录里的一律丢掉。

    换文件名/换扩展名（例如 `X.mp4` 换成 `X.mkv`）时，旧索引行被判成失效，
    但新旧片子共用同一个 `X.zh-CN.srt`——清失效时要是顺手把这个 .srt 删了，
    还在盘上的新片字幕就没了。缓存里的音频/工作字幕才是真属于这条失效记录的。
    """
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

    只动数据库记录和缓存目录（音频 / 工作字幕）；媒体目录里的 .srt 字幕
    一个都不碰——换文件名 / 换扩展名时新旧片子共用同名的 .zh-CN.srt，
    这里删了会把还在盘上的新片字幕一起删掉。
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
    """先算清楚每一项会删多少，不执行任何删除。"""
    root = Path(media_root).expanduser().resolve()
    scope_path = _scope(media_root, scope)
    kinds = _subtitle_kinds(target_language)
    wanted = [i for i in (items or ITEMS) if i in ITEMS]

    where_media, params_media = _like(scope_path, root)
    where_job, params_job = _job_where(scope_path, root)

    out: dict[str, Any] = {"scope": str(scope_path), "root": str(root),
                           "media_root": str(root), "items": {}}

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

    if "subtitles" in wanted:
        found = list(_iter_subtitles(scope_path, kinds))
        out["items"]["subtitles"] = {
            "count": len(found),
            "bytes": sum(p.stat().st_size for p in found if p.exists()),
            "suffixes": list(kinds),
            "samples": [str(p) for p in found[:5]],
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


def _unlink_all(paths) -> tuple[int, list[str]]:
    removed = 0
    errors: list[str] = []
    for path in paths:
        try:
            assert_subtitle_path(path)          # 后缀白名单，非 .srt 一律拒绝
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except Exception as exc:                # noqa: BLE001 - 单个文件失败不该中断整批
            errors.append(f"{path}: {exc}")
    return removed, errors


def clean(media_root: str, scope: str = "", target_language: str = "zh-CN",
          items: list[str] | None = None, also_remove_video_lock: bool = True) -> dict[str, Any]:
    """执行清理。返回每一项实际删掉的数量。

    调用方应先调 :func:`preview` 让用户确认。
    """
    root = Path(media_root).expanduser().resolve()
    scope_path = _scope(media_root, scope)
    kinds = _subtitle_kinds(target_language)
    wanted = [i for i in (items or ITEMS) if i in ITEMS]
    result: dict[str, Any] = {"scope": str(scope_path), "items": {},
                              "errors": []}

    where_media, params_media = _like(scope_path, root)
    where_job, params_job = _job_where(scope_path, root)

    if wanted and any(item in wanted for item in ("jobs", "orphans", "subtitles", "work", "audio")):
        with connect() as conn:
            active = [r["id"] for r in conn.execute(
                f"SELECT id FROM jobs WHERE status='running' AND {where_job}", params_job).fetchall()]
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

    if "subtitles" in wanted:
        found = list(_iter_subtitles(scope_path, kinds))
        removed, errors = _unlink_all(found)
        result["items"]["subtitles"] = removed
        result["errors"].extend(errors)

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
    add_event(0, f"清理完成（范围 {scope_path}）：{label or '无可清理项'}", "warn")
    return result


def disk_usage() -> dict[str, Any]:
    """数据目录占了多少，给设置页一个直观数字。"""
    out: dict[str, Any] = {}
    for key, path in (("data", DATA_DIR), ("work", WORK_DIR), ("audio", AUDIO_DIR)):
        n, b = _dir_stat(path)
        out[key] = {"path": str(path), "files": n, "bytes": b}
    return out
