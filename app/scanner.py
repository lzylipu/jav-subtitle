"""只读递归索引：扫描媒体目录，并按目录汇总视频数量。

v3 新增「本地索引」能力：
- 扫描一次就把所有视频落进 media 表；
- 之后可以在 Web UI 按目录浏览「这个文件夹里有多少个视频、多少已完成、多少还没做」；
- 也可以只对选中的目录下加入队，不必整库一起跑。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable

from .config import VIDEO_EXTENSIONS
from .db import connect, media_missing, media_restore, now, source_fingerprint
from .subtitles import find_local_subtitle

SKIP_DIRS = {".git", "@eaDir", "#recycle", ".Trash", "$RECYCLE.BIN", ".stfolder",
             "__pycache__", "node_modules", ".DS_Store"}


def iter_videos(root: Path) -> Iterable[Path]:
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (Path(current) / d).is_symlink()]
        for name in files:
            video = Path(current) / name
            if video.suffix.lower() in VIDEO_EXTENSIONS and not video.is_symlink():
                yield video


def scan_media(root: str) -> dict[str, int]:
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise FileNotFoundError(f"媒体目录不存在: {root_path}")
    discovered = updated = 0
    seen: set[str] = set()
    revived: set[str] = set()
    subtitle_dirs: dict[Path, list[str]] = {}

    def _dir_names(folder: Path) -> list[str]:
        if folder not in subtitle_dirs:
            try:
                subtitle_dirs[folder] = [
                    entry.name for entry in os.scandir(folder)
                    if entry.is_file(follow_symlinks=False)
                ]
            except OSError:
                subtitle_dirs[folder] = []
        return subtitle_dirs[folder]

    with connect() as conn:
        prefix = str(root_path).rstrip(os.sep) + os.sep
        for row in conn.execute(
                "SELECT path FROM media WHERE (path=? OR path LIKE ?) AND status='missing'",
                (str(root_path), prefix + "%")).fetchall():
            revived.add(row["path"])
        for video in iter_videos(root_path):
            try:
                stat = video.stat()
            except OSError:
                continue
            path = str(video)
            seen.add(path)
            local_subtitle = find_local_subtitle(video, _dir_names(video.parent))
            row = conn.execute("SELECT size,mtime,fingerprint FROM media WHERE path=?", (path,)).fetchone()
            stamp = now()
            if row:
                changed = row["size"] != stat.st_size or row["mtime"] != stat.st_mtime
                if changed:
                    try:
                        fingerprint = source_fingerprint(video, stat)
                    except OSError:
                        continue
                    conn.execute(
                        "UPDATE media SET size=?,mtime=?,fingerprint=?,updated_at=?,stable_scans=0,"
                        "status='present',ja_srt='',zh_srt='',audio='',asr_done=0,"
                        "translate_done=?,scrape_state='',cache_fingerprint='invalid' WHERE path=?",
                        (stat.st_size, stat.st_mtime, fingerprint, stamp,
                         1 if local_subtitle else 0, path),
                    )
                else:
                    # 只累加稳定次数，不动 updated_at：updated_at 语义是「上次内容变化时间」，
                    # 每次扫描都刷新会让 120 秒稳定闸门永远不通过。指纹在实际生成产物时计算，
                    # 不为全库巡检额外读取每部影片的首尾数据。
                    conn.execute(
                        "UPDATE media SET stable_scans=stable_scans+1,status='present'"
                        + (",translate_done=1" if local_subtitle else "")
                        + " WHERE path=?", (path,)
                    )
                updated += 1
            else:
                conn.execute(
                    "INSERT INTO media(path,size,mtime,fingerprint,discovered_at,updated_at,"
                    "translate_done) VALUES(?,?,?,?,?,?,?)",
                    (path, stat.st_size, stat.st_mtime, "", stamp, stamp,
                     1 if local_subtitle else 0),
                )
                discovered += 1
            if (discovered + updated) % 200 == 0:
                # 大库扫描分批落盘，避免单个长写事务阻塞 Web 和 worker 的 SQLite 访问。
                conn.commit()
    # 索引要跟硬盘对齐：这次没扫到的，标成「已删除」而不是继续留在列表里骗人
    missing = media_missing(str(root_path), seen)
    media_restore(revived & seen)
    return {"discovered": discovered, "updated": updated, "missing": missing,
            "restored": len(revived & seen), "total": discovered + updated}


def indexed_media(limit: int = 0) -> list[dict]:
    sql = "SELECT * FROM media ORDER BY path"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql).fetchall()]


def _blank() -> dict[str, int]:
    return {"videos": 0, "done": 0, "running": 0, "pending": 0, "failed": 0,
            "new": 0, "missing": 0, "removed": 0}


def library_tree(root: str, path: str = "", limit_children: int = 500) -> dict[str, Any]:
    """按目录汇总视频数量。

    返回 `path` 这一层的直接子目录，每个子目录带「含子目录在内」的递归计数，
    外加当前目录直属视频的计数。视频只从 media 表取，所以必须先扫描（索引）。
    """
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise FileNotFoundError(f"媒体目录不存在: {root_path}")
    current = (Path(path).expanduser().resolve() if path else root_path)
    try:
        if not current.is_relative_to(root_path):
            raise ValueError("目录不在媒体根目录内")
    except OSError as exc:  # pragma: no cover
        raise ValueError(f"无法解析目录: {exc}") from exc
    if not current.is_dir():
        raise FileNotFoundError(f"目录不存在: {current}")

    with connect() as conn:
        rows = conn.execute(
            "SELECT m.path AS path, m.status AS media_status, m.translate_done AS zh_done, "
            "j.status AS status FROM media m LEFT JOIN jobs j ON j.video_path = m.path"
        ).fetchall()

    counts: dict[str, dict[str, int]] = {}   # 含所有子目录的递归计数
    direct: dict[str, dict[str, int]] = {}   # 只算本层直属视频

    for row in rows:
        video = Path(row["path"])
        try:
            folder = video.parent.resolve()
        except OSError:
            continue
        if not _is_within(folder, root_path):
            continue
        if row["media_status"] == "missing":
            bucket = "missing"
        else:
            status = row["status"]
            bucket = ("done" if status in ("done", "skipped") or row["zh_done"] else
                      "new" if status is None else
                      "failed" if status == "failed" else
                      "removed" if status == "removed" else
                      "running" if status == "running" else "pending")

        here = direct.setdefault(str(folder), _blank())
        here["videos"] += 1
        here[bucket] += 1

        # 先算自己，再一路往上累加到根目录
        node = folder
        while True:
            agg = counts.setdefault(str(node), _blank())
            agg["videos"] += 1
            agg[bucket] += 1
            if node == root_path:
                break
            parent_node = node.parent
            if parent_node == node:   # 根目录保护
                break
            node = parent_node

    children: list[dict[str, Any]] = []
    try:
        entries = sorted([p for p in current.iterdir() if p.is_dir()],
                         key=lambda p: p.name.lower())
    except OSError as exc:
        raise FileNotFoundError(f"无法读取目录: {exc}") from exc
    for entry in entries[:limit_children]:
        if entry.name in SKIP_DIRS or entry.is_symlink():
            continue
        stats = counts.get(str(entry), _blank())
        if stats["videos"] == 0:
            continue
        children.append({"name": entry.name, "path": str(entry), **stats})

    self_stats = counts.get(str(current), _blank())
    direct_stats = direct.get(str(current), _blank())
    return {
        "root": str(root_path),
        "path": str(current),
        "parent": str(current.parent) if current != root_path else "",
        "depth": len(current.relative_to(root_path).parts) if current != root_path else 0,
        # direct = 本层直属、且文件还在盘上的数量（失效的单独由 self.missing 报）
        "self": {**self_stats, "direct": direct_stats["videos"] - direct_stats["missing"]},
        "children": children,
        "children_total": len(children),
        "library_total": counts.get(str(root_path), _blank()),
    }


def _is_within(child: Path, parent: Path) -> bool:
    try:
        return child == parent or child.is_relative_to(parent)
    except (OSError, ValueError):
        return False
