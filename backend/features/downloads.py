# features/downloads.py — 文件下载分发：管理员上传文件到服务器，生成公开下载链接
#
# 文件本体落盘在 backend/download_files/<token><ext>（gitignored，不随部署上传），
# 元数据每文件一行；公开链接 = /api/dl/<token>（22 位随机串，不可枚举，无需登录）。
# 更新文件沿用同一 token，链接不变；删除即失效。
# 上传上限 5GB（按 4MB 分块流式落盘，不把整份文件读进内存——大文件走 spool 临时文件）；
# 线上 nginx 的 client_max_body_size / proxy_request_buffering 需同步放开才会真正到得了应用层。
# 响应一律按附件下载，html/svg/js 等危险类型降级为 octet-stream，避免同源存储型 XSS。

import os
import re
import secrets
import shutil
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Session, joinedload, relationship

from database import Base, get_db
from deps import _client_ip, _log, require_admin
from models import User
from ratelimit import SlidingWindow
from schemas import MessageResponse

router = APIRouter()

_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "download_files"))
_MAX_BYTES = 5 * 1024 * 1024 * 1024        # 单个文件上限 5GB
_MAX_MB = _MAX_BYTES // 1024 // 1024
_CHUNK = 4 * 1024 * 1024                   # 流式读写的分块大小
_MAX_NAME = 200
_MAX_NOTE = 200
# 这些类型若按原 MIME 返回，同源打开可执行脚本（存储型 XSS），一律降级为二进制流
_RISKY_EXT = {".html", ".htm", ".xhtml", ".svg", ".xml", ".js", ".mjs", ".css"}
_dl_ip = SlidingWindow(120, 60)   # 公开下载限流：同一 IP 每分钟 120 次


class DownloadFile(Base):
    """下载分发文件 —— 一行一个文件，文件本体在服务器磁盘上（stored 为磁盘文件名）"""
    __tablename__ = "download_files"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    token = Column(String(32), unique=True, nullable=False, index=True, comment="公开下载令牌（链接用，随机不可枚举）")
    filename = Column(String(_MAX_NAME), nullable=False, comment="展示与下载文件名（可改，不影响链接）")
    stored = Column(String(80), nullable=False, comment="磁盘文件名（token + 后缀）")
    size = Column(Integer, nullable=False, default=0, server_default="0", comment="文件大小（字节）")
    content_type = Column(String(120), nullable=False, default="application/octet-stream", comment="响应 MIME")
    note = Column(String(_MAX_NOTE), nullable=True, comment="备注")
    uploader_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True, comment="上传者")
    downloads = Column(Integer, nullable=False, default=0, server_default="0", comment="下载次数")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), comment="上传时间")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="更新时间")

    uploader = relationship("User")

    def __repr__(self):
        return f"<DownloadFile(id={self.id}, filename='{self.filename}')>"


class DownloadFileItem(BaseModel):
    id: int
    filename: str
    size: int
    note: Optional[str] = None
    downloads: int
    uploader: Optional[str] = None
    url: str
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class DownloadFileListResponse(BaseModel):
    total: int
    files: list[DownloadFileItem] = []
    backups: Optional["ArtifactBackupList"] = None   # 站点产物目录里的最新备份（如 AntiSIT 安装包）


# ── 站点产物备份：服务器上 dist 的某些子目录（apk / market …）只保留最新文件，
#    管理员在「文件下载」界面能直接看到最新那份并拿到链接 ──
# 产物根目录 = 站点前端产物根。线上后端在 <站点根>/backend/，dist 在 <站点根>/dist/；
# 部署布局不同时用环境变量 SITE_DIST_ROOT 指定（本地开发默认 dist/ 下没有 apk/market，列表自然为空）。
def _default_dist_root() -> str:
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    for cand in (os.path.join(backend_dir, "..", "dist"),        # 线上：<站点根>/dist
                 os.path.join(backend_dir, "dist")):              # 兜底：backend/dist
        if os.path.isdir(cand):
            return os.path.abspath(cand)
    return os.path.abspath(os.path.join(backend_dir, "..", "dist"))


_ARTIFACT_ROOT = os.path.abspath(os.getenv("SITE_DIST_ROOT") or _default_dist_root())
# (目录, 展示名, 参与「最新备份」评选的文件后缀, 只看文件名带这个前缀的)
_BACKUP_DIRS = (
    ("apk", "AntiSIT 安装包", (".apk",), "AntiSIT-"),
)
# 这些伴生/清单文件永远不当成「产物本体」
_BACKUP_SKIP = (".sha256", ".sha1", ".md5", ".json", ".txt", ".sig", ".md", ".part")
_ARTIFACT_MAX = 400       # 产物目录最多列多少个文件（dist 下目录通常很小）


class ArtifactFile(BaseModel):
    name: str
    path: str              # 相对 dist 的 URL 路径（前端拼站点域名）
    size: int
    modified: Optional[datetime] = None


class ArtifactBackupGroup(BaseModel):
    key: str
    label: str
    latest: Optional[ArtifactFile] = None      # 目录里最新的一份（按修改时间）
    latest_sha256: Optional[ArtifactFile] = None  # 同名 .sha256 伴生文件（若有）
    updated_at: Optional[datetime] = None
    count: int = 0                            # 该目录现有文件数


class ArtifactBackupList(BaseModel):
    root: str
    groups: list[ArtifactBackupGroup] = []


def _artifact_file(rel: str) -> Optional[ArtifactFile]:
    """把 dist 下的相对路径转成清单条目（不存在/越界返回 None）"""
    full = os.path.abspath(os.path.join(_ARTIFACT_ROOT, rel))
    if not full.startswith(_ARTIFACT_ROOT + os.sep) or not os.path.isfile(full):
        return None
    try:
        st = os.stat(full)
    except OSError:
        return None
    return ArtifactFile(
        name=os.path.basename(full),
        path="/" + rel.replace(os.sep, "/"),
        size=st.st_size,
        modified=datetime.fromtimestamp(st.st_mtime),
    )


def _artifact_entries(folder: str, suffixes: tuple, prefix: str = "") -> list:
    """目录下符合后缀/前缀、不是软链、不是伴生清单的真实文件（最新备份只在这些里挑）"""
    try:
        entries = [e for e in os.scandir(folder)
                   if e.is_file(follow_symlinks=False) and not e.is_symlink()]
    except OSError:
        return []
    out = []
    for e in entries:
        lower = e.name.lower()
        if lower.startswith(".") or any(lower.endswith(s) for s in _BACKUP_SKIP):
            continue
        if prefix and not e.name.startswith(prefix):
            continue
        if suffixes and not any(lower.endswith(s) for s in suffixes):
            continue
        out.append(e)
    return out


def _artifact_group(key: str, label: str, suffixes: tuple, prefix: str = "") -> ArtifactBackupGroup:
    """扫描一个产物目录：取最新的一份（忽略 .sha256 / .json / 软链），并附上它的 .sha256"""
    folder = os.path.join(_ARTIFACT_ROOT, key)
    group = ArtifactBackupGroup(key=key, label=label)
    real = _artifact_entries(folder, suffixes, prefix)
    group.count = len(real)
    if len(real) > _ARTIFACT_MAX:
        real = real[:_ARTIFACT_MAX]
    newest = max(real, key=lambda e: e.stat().st_mtime, default=None)
    if newest is not None:
        rel = os.path.join(key, newest.name)
        group.latest = _artifact_file(rel)
        group.updated_at = group.latest.modified if group.latest else None
        sha = _artifact_file(rel + ".sha256")
        group.latest_sha256 = sha
    return group


def _artifact_backups() -> ArtifactBackupList:
    """只读清单：产物目录里最新的一份 + 同名 .sha256（清理旧文件后剩下的就是它）。
    故意不复制、不写库——一次 88MB 级的同步拷贝会把列表接口拖住，而且磁盘上会多一份。"""
    return ArtifactBackupList(
        root=_ARTIFACT_ROOT,
        groups=[_artifact_group(k, lb, sfx, pf) for k, lb, sfx, pf in _BACKUP_DIRS],
    )


def _item(f: DownloadFile) -> DownloadFileItem:
    """序列化一行（url 为相对路径，前端拼站点域名得到可分享的完整链接）"""
    return DownloadFileItem(
        id=f.id, filename=f.filename, size=f.size or 0, note=f.note,
        downloads=f.downloads or 0,
        uploader=(f.uploader.nickname or f.uploader.username) if f.uploader else None,
        url=f"/api/dl/{f.token}", created_at=f.created_at, updated_at=f.updated_at,
    )


def _safe_name(raw: str, fallback: str) -> str:
    """取纯文件名做展示与下载名：去路径分隔与控制字符，仅作字符串使用，不参与磁盘路径"""
    name = os.path.basename((raw or "").replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip(" .")
    return (name or fallback)[:_MAX_NAME]


def _ext_of(raw: str) -> str:
    """保留后缀里的字母数字（最多 12 位），防止后缀携带路径/特殊字符"""
    ext = re.sub(r"[^a-z0-9]", "", os.path.splitext(raw or "")[1].lower().lstrip("."))[:12]
    return "." + ext if ext else ""


def _mime_of(stored: str, declared: Optional[str]) -> str:
    if os.path.splitext(stored)[1].lower() in _RISKY_EXT:
        return "application/octet-stream"
    return ((declared or "").strip() or "application/octet-stream")[:120]


def _remove(stored: str) -> None:
    """删除磁盘文件（缺失视为已删除，不报错）"""
    try:
        os.remove(os.path.join(_ROOT, stored))
    except OSError:
        pass


def _ensure_disk_room(need: int) -> None:
    """写 5GB 级文件前先看盘：解析 multipart 时 Starlette 已把整份落到临时目录，
    空间不足就提前给 507，而不是写到一半 ENOSPC 留下半截文件。"""
    try:
        free = shutil.disk_usage(_ROOT if os.path.isdir(_ROOT) else os.path.dirname(_ROOT)).free
    except OSError:
        return
    if free < need + 256 * 1024 * 1024:
        raise HTTPException(status_code=507,
                            detail=f"服务器磁盘空间不足（可用 {free // 1024 // 1024}MB，需要 {need // 1024 // 1024}MB）")


def _stream_to_disk(file: UploadFile, stored: str, expected: int = 0) -> int:
    """把上传的分块流式写进磁盘（不整体读进内存，5GB 也不会把进程撑爆），返回字节数。
    超限/空文件一律清理已写入的残片再抛错，避免留下半截文件。"""
    _ensure_disk_room(expected)
    os.makedirs(_ROOT, exist_ok=True)
    path = os.path.join(_ROOT, stored)
    total = 0
    try:
        with open(path, "wb") as fh:
            while True:
                chunk = file.file.read(_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_BYTES:
                    raise HTTPException(status_code=413,
                                        detail=f"文件超过 {_MAX_MB}MB（5GB）上限")
                fh.write(chunk)
    except BaseException:
        _remove(stored)
        raise
    if total == 0:
        _remove(stored)
        raise HTTPException(status_code=400, detail="文件内容为空")
    return total


def _get(db: Session, file_id: int) -> DownloadFile:
    row = db.query(DownloadFile).filter(DownloadFile.id == file_id).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="文件不存在")
    return row


@router.get("/api/admin/downloads", response_model=DownloadFileListResponse, tags=["管理员"])
def admin_list_downloads(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """下载链接列表（仅管理员，按上传时间倒序）"""
    rows = (
        db.query(DownloadFile)
        .options(joinedload(DownloadFile.uploader))
        .order_by(DownloadFile.created_at.desc(), DownloadFile.id.desc())
        .all()
    )
    return DownloadFileListResponse(total=len(rows), files=[_item(r) for r in rows],
                                    backups=_artifact_backups())


@router.post("/api/admin/downloads", response_model=DownloadFileItem,
             status_code=status.HTTP_201_CREATED, tags=["管理员"])
def admin_create_download(
    admin: User = Depends(require_admin),
    file: UploadFile = File(...),
    name: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    """上传文件并生成公开下载链接（仅管理员，POST multipart：file 必填，name/note 可选）"""
    original = file.filename or "download"
    token = secrets.token_urlsafe(16)
    stored = token + _ext_of(original)
    size = _stream_to_disk(file, stored, file.size or 0)
    row = DownloadFile(
        token=token,
        filename=_safe_name(name or original, "download" + _ext_of(original)),
        stored=stored,
        size=size,
        content_type=_mime_of(stored, file.content_type),
        note=(note or "").strip()[:_MAX_NOTE] or None,
        uploader_id=admin.id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    row.uploader = admin   # 供 _item 取上传者显示名
    _log(f"[downloads] 新增 id={row.id} {row.filename} {row.size}B by {admin.username}")
    return _item(row)


@router.put("/api/admin/downloads/{file_id}", response_model=DownloadFileItem, tags=["管理员"])
def admin_update_download(
    file_id: int,
    _admin: User = Depends(require_admin),
    file: Optional[UploadFile] = File(default=None),
    name: Optional[str] = Form(default=None),
    note: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
):
    """更新文件（仅管理员）：传 file 替换内容（沿用同一 token，链接不变），name/note 改展示名与备注"""
    row = _get(db, file_id)
    if file is not None:
        stored = row.token + _ext_of(file.filename or row.filename)
        size = _stream_to_disk(file, stored, file.size or 0)
        if stored != row.stored:
            _remove(row.stored)
        row.stored = stored
        row.size = size
        row.content_type = _mime_of(stored, file.content_type)
        if not (name or "").strip():
            row.filename = _safe_name(file.filename, row.filename)
    if name is not None and name.strip():
        row.filename = _safe_name(name, row.filename)
    if note is not None:
        row.note = note.strip()[:_MAX_NOTE] or None
    db.commit()
    db.refresh(row)
    _log(f"[downloads] 更新 id={row.id} {row.filename} {row.size}B")
    return _item(row)


@router.delete("/api/admin/downloads/{file_id}", response_model=MessageResponse, tags=["管理员"])
def admin_delete_download(
    file_id: int,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """删除文件及其下载链接（仅管理员，磁盘文件一并清除）"""
    row = _get(db, file_id)
    _remove(row.stored)
    db.delete(row)
    db.commit()
    _log(f"[downloads] 删除 id={file_id} {row.filename}")
    return MessageResponse(message="文件已删除，下载链接已失效")


@router.get("/api/dl/{token}", tags=["下载"])
def public_download(token: str, request: Request, db: Session = Depends(get_db)):
    """公开下载（无需登录）：token 即凭据；按附件返回，下载次数 +1"""
    if len(token) > 32 or not _dl_ip.allow(_client_ip(request)):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    row = db.query(DownloadFile).filter(DownloadFile.token == token).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="链接无效或文件已被删除")
    if os.path.basename(row.stored) != row.stored or not os.path.isfile(os.path.join(_ROOT, row.stored)):
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="文件已从服务器移除，请联系站务")
    row.downloads = (row.downloads or 0) + 1
    db.commit()
    return FileResponse(os.path.join(_ROOT, row.stored),
                        media_type=row.content_type, filename=row.filename)
