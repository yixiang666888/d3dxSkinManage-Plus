"""压缩解压服务"""

from __future__ import annotations

import os
import shutil
import stat
import zipfile
from pathlib import Path, PureWindowsPath

from src.services.seven_zip import open_7z
from src.utils import fs
from src.utils.constants import ARCHIVE_EXTENSIONS, META_DIR
from src.utils.i18n import t as tr
from src.utils.logger import logger

# 可选依赖
try:
    import py7zr

    PY7ZR_AVAILABLE = True
except ImportError:
    PY7ZR_AVAILABLE = False

try:
    import rarfile

    RARFILE_AVAILABLE = True
except ImportError:
    RARFILE_AVAILABLE = False

# RAR 优先使用 unrar2-cffi 自带引擎，rarfile 后端则依赖系统外部解压工具。
try:
    from unrar.cffi import rarfile as _unrar_cffi

    UNRAR_CFFI_AVAILABLE = True
except ImportError:
    UNRAR_CFFI_AVAILABLE = False

# 只要任一后端可用即支持 RAR（解压）
RAR_AVAILABLE = UNRAR_CFFI_AVAILABLE or RARFILE_AVAILABLE


# RAR **创建**只能靠专有的 WinRAR 命令行 rar.exe——开源库（rarfile/unrar2-cffi）皆只解压。
# 探测系统是否装了 WinRAR：先查注册表 HKLM\SOFTWARE\WinRAR\exe64，再扫常见安装路径，
# 最后碰运气看 PATH。找不到 → RAR 压缩不可用（设置里下拉禁用 RAR 项）。
_WINRAR_CACHED: str | None | bool = False  # False=未探测；None=探测过但没有；str=路径


def find_winrar_rar_exe() -> str | None:
    """返回可创建 RAR 的命令行 ``rar.exe`` 绝对路径；未安装 WinRAR 返回 None（带缓存）。"""
    global _WINRAR_CACHED
    if _WINRAR_CACHED is not False:
        return _WINRAR_CACHED  # 已探测（命中 None 或路径）

    import os
    import shutil as _sh

    found: str | None = None

    # 1) 注册表（WinRAR 安装时写 HKLM\SOFTWARE\WinRAR，exe64 指向 WinRAR.exe，同目录必有 rar.exe）
    try:
        import winreg  # 仅用于 Windows。

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\WinRAR") as k:
                    exe64, _ = winreg.QueryValueEx(k, "exe64")
                    cand = Path(exe64).parent / "rar.exe"
                    if cand.is_file():
                        found = str(cand)
                        break
            except OSError:
                continue
    except ImportError:
        pass  # 非 Windows

    # 2) 常见安装目录
    if not found:
        for base in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            cand = Path(base) / "WinRAR" / "rar.exe"
            if cand.is_file():
                found = str(cand)
                break

    # 3) PATH 回退处理
    if not found:
        which = _sh.which("rar")
        if which:
            found = which

    _WINRAR_CACHED = found
    return found


def rar_compress_available() -> bool:
    """当前系统能否创建 RAR（即是否装了 WinRAR 命令行）。"""
    return find_winrar_rar_exe() is not None


class _CompressCancelled(Exception):
    """压缩取消的内部控制信号，仅由归档服务使用。"""


class _ExtractCancelled(Exception):
    """内部信号：解压被暂停控制器终止。"""


class ArchiveService:
    """压缩解压服务

    支持 ZIP、7z、RAR 格式的解压和 ZIP 格式的压缩。
    """

    @staticmethod
    def is_supported(path: str | Path) -> bool:
        """判断文件是否为支持的压缩格式"""
        return Path(path).suffix.lower() in ARCHIVE_EXTENSIONS

    def extract(
        self, archive_path: str | Path, dest_dir: str | Path, progress_cb=None, checkpoint=None, should_cancel=None
    ) -> Path | None:
        """解压归档并返回目标目录，失败时返回 None。

        progress_cb 可接收 0～1 的处理进度，具体精度由归档后端提供；
        进度通知失败不影响解压操作。
        """
        archive = Path(archive_path)
        dest = Path(dest_dir)

        suffix = archive.suffix.lower()

        try:
            if suffix == ".zip":
                return self._extract_zip(archive, dest, progress_cb, checkpoint, should_cancel)
            elif suffix == ".7z":
                return self._extract_7z(archive, dest, progress_cb, checkpoint, should_cancel)
            elif suffix == ".rar":
                return self._extract_rar(archive, dest, progress_cb, checkpoint, should_cancel)
            else:
                logger.error("不支持的压缩格式: %s", suffix)
                return None
        except _ExtractCancelled:
            logger.info("解压已终止: %s", archive.name)
            return None
        except Exception as e:
            logger.error("解压失败 (%s): %s", archive.name, e)
            return None

    @staticmethod
    def _emit_progress(progress_cb, frac: float) -> None:
        """上报进度并隔离回调异常，保持归档操作继续执行。"""
        if progress_cb is None:
            return
        try:
            progress_cb(max(0.0, min(1.0, frac)))
        except Exception:
            pass

    @staticmethod
    def _check_extract_continue(checkpoint=None, should_cancel=None) -> None:
        """检查取消标记与调用方检查点，任一拒绝继续时抛出统一的解压取消异常。"""
        if should_cancel is not None and should_cancel():
            raise _ExtractCancelled()
        if checkpoint is not None and not checkpoint():
            raise _ExtractCancelled()

    @staticmethod
    def _safe_member_name(name: str) -> str:
        """统一两种路径分隔符，拒绝绝对路径、父目录及 Windows 路径别名。"""
        normalized = name.replace("\\", "/")
        parts = [part for part in normalized.split("/") if part and part != "."]
        if (
            not parts
            or normalized.startswith("/")
            or PureWindowsPath(normalized).drive
            or any(part == ".." or ":" in part or "\x00" in part or part.rstrip(" .") != part for part in parts)
        ):
            raise ValueError(tr("不安全的归档路径：{path}", path=name))
        return "/".join(parts)

    @staticmethod
    def _safe_output_path(target: Path, name: str) -> Path:
        """写盘前规范路径别名，拒绝根目录重解析及成员路径越界。"""
        output = target / ArchiveService._safe_member_name(name)
        root = target.absolute()
        try:
            resolved_root = root.resolve()
            if resolved_root != root:
                # Windows 短名称会展开为长名称，路径文本变化不能证明经过了链接。
                # 目标目录可能尚未创建，仍须检查全部祖先以拒绝符号链接及连接点。
                for directory in (root, *root.parents):
                    try:
                        info = os.lstat(fs.native_path(directory))
                    except FileNotFoundError:
                        continue
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        raise ValueError
            output.resolve().relative_to(resolved_root)
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError(tr("不安全的归档路径：{path}", path=name)) from error
        return output

    def _validate_zip_members(self, infos, target: Path) -> None:
        """整包预检 ZIP 路径与 Unix 链接标记，避免先写安全成员再发现危险成员。"""
        for info in infos:
            self._safe_output_path(target, info.filename)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(tr("不支持归档链接：{path}", path=info.filename))

    def _validate_7z_members(self, reader, target: Path | None = None) -> None:
        """预检原始成员、链接及重复成员生成的名称；临时目录创建前先检查元数据。"""
        duplicates: dict[str, int] = {}
        for info in reader.files:
            if target is None:
                self._safe_member_name(info.filename)
            else:
                self._safe_output_path(target, info.filename)
            if info.is_symlink or info.is_junction:
                raise ValueError(tr("不支持归档链接：{path}", path=info.filename))
            if info.filename in duplicates:
                output_name = f"{info.filename}_{duplicates[info.filename]}"
                duplicates[info.filename] += 1
                if target is not None:
                    self._safe_output_path(target, output_name)
            else:
                duplicates[info.filename] = 0

    @staticmethod
    def _rar_is_link(info, kind: str) -> bool:
        """拒绝 RAR 符号链接及目录连接，保留仅指向同包文件的类型 4、5 引用。"""
        if kind == "cffi":
            header = info._header.headerDataEx
            redirection = getattr(header, "RedirType", 0)
            mode = getattr(header, "FileAttr", getattr(info._header, "FileAttr", 0))
            return redirection not in (0, 4, 5) or (getattr(info, "create_system", None) == 3 and stat.S_ISLNK(mode))
        is_link = getattr(info, "is_symlink", False)
        redirection = getattr(info, "file_redir", None)
        return bool(is_link() if callable(is_link) else is_link) or bool(redirection and redirection[0] not in (4, 5))

    def _validate_rar_members(self, reader, kind: str, target: Path) -> None:
        """写盘前检查全部 RAR 成员及复制引用，目录成员的重定向也不得被跳过。"""
        for info in reader.infolist():
            self._safe_output_path(target, info.filename)
            if self._rar_is_link(info, kind):
                raise ValueError(tr("不支持归档链接：{path}", path=info.filename))
            if not self._rar_is_dir(info, kind):
                self._rar_resolve_member(reader, kind, info)

    @staticmethod
    def _single_top_directory(entries) -> str | None:
        """根据成员类型判断解压根，避免将单个根文件当作目录。"""
        tops: set[str] = set()
        for name, is_directory in entries:
            normalized = ArchiveService._safe_member_name(name)
            first, separator, _rest = normalized.partition("/")
            if not first or (not separator and not is_directory):
                return None
            tops.add(first)
        return tops.pop() if len(tops) == 1 else None

    def _extract_zip(
        self,
        archive: Path,
        dest: Path,
        progress_cb=None,
        checkpoint=None,
        should_cancel=None,
    ) -> Path | None:
        """解压 ZIP（逐数据块上报/暂停，避免大文件在暂停后继续写盘）。"""
        extract_folder = self._safe_output_path(dest, archive.stem)
        if extract_folder.exists():
            extract_folder = self._get_unique_path(extract_folder)

        with zipfile.ZipFile(fs.native_path(archive), "r") as zf:
            infos = zf.infolist()
            top = self._single_top_directory((info.filename, info.is_dir()) for info in infos)
            target = dest if top else extract_folder
            self._validate_zip_members(infos, target)
            fs.ensure_dir(target)

            total_bytes = max(1, sum(max(0, info.file_size) for info in infos))
            done_bytes = 0
            self._emit_progress(progress_cb, 0.02)
            for info in infos:
                self._check_extract_continue(checkpoint, should_cancel)
                outp = self._safe_output_path(target, info.filename)
                if info.is_dir():
                    fs.ensure_dir(outp)
                    continue
                fs.ensure_dir(outp.parent)
                with zf.open(info, "r") as src_fh, open(fs.native_path(outp), "wb") as dst_fh:
                    while True:
                        self._check_extract_continue(checkpoint, should_cancel)
                        chunk = src_fh.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                        done_bytes += len(chunk)
                        self._emit_progress(progress_cb, done_bytes / total_bytes)
            return (dest / top) if top else extract_folder

    def _extract_7z(
        self,
        archive: Path,
        dest: Path,
        progress_cb=None,
        checkpoint=None,
        should_cancel=None,
    ) -> Path | None:
        """解压 7z。

        通过 ExtractCallback 累计文件写出字节数，并映射为 0.05 至 0.95 的进度。
        """
        if not PY7ZR_AVAILABLE:
            logger.error("py7zr 未安装，无法解压 .7z 文件")
            return None

        extract_folder = self._safe_output_path(dest, archive.stem)
        if extract_folder.exists():
            extract_folder = self._get_unique_path(extract_folder)

        with open_7z(archive) as sz:
            top = self._single_top_directory((info.filename, info.is_directory) for info in sz.list())
            target = dest if top else extract_folder
            self._validate_7z_members(sz, target)
            fs.ensure_dir(target)

            self._check_extract_continue(checkpoint, should_cancel)
            self._emit_progress(progress_cb, 0.05)
            cb = self._make_7z_extract_callback(sz, progress_cb, checkpoint, should_cancel)
            if cb is not None:
                sz.extractall(path=fs.native_path(target), callback=cb)
            else:
                sz.extractall(path=fs.native_path(target))
            self._check_extract_continue(checkpoint, should_cancel)
            self._emit_progress(progress_cb, 0.95)
            return (dest / top) if top else extract_folder

    def _make_7z_extract_callback(
        self,
        sz,
        progress_cb,
        checkpoint=None,
        should_cancel=None,
    ):
        """构造按写入字节数报告解压进度的 py7zr 回调。

        不需要进度或取消检查时返回 None；无法确定总大小时只检查取消。
        逐文件累加写入长度，并隔离进度通知异常。
        """
        if progress_cb is None and checkpoint is None and should_cancel is None:
            return None
        from py7zr.callbacks import ExtractCallback

        try:
            total = 0
            for info in sz.list():
                if not getattr(info, "is_directory", False):
                    total += int(getattr(info, "uncompressed", 0) or 0)
        except Exception:
            total = 0
        emit = self._emit_progress
        check = self._check_extract_continue

        class _Cb(ExtractCallback):
            """适配 7z 解压回调，将成员边界上的取消检查和累计进度转发给调用方。"""

            def __init__(self):
                """将已完成成员的累计写入字节数初始化为零。"""
                self._done = 0

            def report_start_preparation(self):
                """在归档准备阶段检查调用方是否允许继续解压。"""
                check(checkpoint, should_cancel)

            def report_start(self, processing_file_path, processing_bytes):
                """开始处理归档成员前检查取消和调用方检查点。"""
                check(checkpoint, should_cancel)

            def report_update(self, decompressed_bytes):
                """处理成员内部进度回调时检查取消，不把未完成成员计入累计进度。"""
                check(checkpoint, should_cancel)

            def report_end(self, processing_file_path, wrote_bytes):
                """累计已完成成员的写入字节数，将解压进度映射至 5%～95%；取消异常继续向上传播。"""
                try:
                    check(checkpoint, should_cancel)
                    self._done += int(wrote_bytes)
                    if total > 0:
                        frac = 0.05 + 0.90 * min(1.0, self._done / total)
                        emit(progress_cb, frac)
                except _ExtractCancelled:
                    raise
                except Exception:
                    pass

            def report_postprocess(self):
                """满足解压回调协议，后处理阶段无需额外操作。"""
                pass

            def report_warning(self, message):
                """接收归档库警告回调，不单独转发警告消息。"""
                pass

        return _Cb()

    def _extract_rar(
        self,
        archive: Path,
        dest: Path,
        progress_cb=None,
        checkpoint=None,
        should_cancel=None,
    ) -> Path | None:
        """解压 RAR

        首选 unrar2-cffi（自带解压引擎，无需外部工具），缺失时回退 rarfile。
        """
        if not RAR_AVAILABLE:
            logger.error(
                "无可用 RAR 解压后端（请安装 unrar2-cffi，或在系统中安装 WinRAR/7-Zip/unrar），无法解压 .rar 文件"
            )
            return None

        extract_folder = self._safe_output_path(dest, archive.stem)
        if extract_folder.exists():
            extract_folder = self._get_unique_path(extract_folder)

        rf, kind = self._rar_open(archive)
        if rf is None:
            return None

        # cffi 目录项不带尾斜杠，必须按 infolist 的目录标记区分根文件。
        top = self._single_top_directory((info.filename, self._rar_is_dir(info, kind)) for info in rf.infolist())
        target = dest if top else extract_folder
        self._validate_rar_members(rf, kind, target)

        # 粗粒度进度：rar 两后端 extractall 均不逐条回调 → 只报起止（0.05→0.95）。
        self._emit_progress(progress_cb, 0.05)
        if top:
            self._rar_extract_all(rf, kind, dest, progress_cb, checkpoint, should_cancel)
            self._emit_progress(progress_cb, 0.95)
            return dest / top
        self._rar_extract_all(rf, kind, extract_folder, progress_cb, checkpoint, should_cancel)
        self._emit_progress(progress_cb, 0.95)
        return extract_folder

    # RAR 后端适配（统一 unrar.cffi / rarfile 的 API 差异）

    @staticmethod
    def _rar_open(archive: Path):
        """打开 RAR，返回 ``(rf, kind)``。

        kind: ``'cffi'``（unrar2-cffi，首选）/ ``'rarfile'``（系统工具）。两者皆缺
        返回 ``(None, '')``。
        """
        if UNRAR_CFFI_AVAILABLE:
            return _unrar_cffi.RarFile(fs.native_path(archive)), "cffi"
        if RARFILE_AVAILABLE:
            # WinRAR 的安装器通常不修改 PATH；rarfile 默认只找 PATH 中的 unrar。
            # 复用创建 RAR 时的安装探测，同时保留调用方配置的可用工具路径。
            if not shutil.which(rarfile.UNRAR_TOOL):
                rar_exe = find_winrar_rar_exe()
                if rar_exe:
                    unrar_exe = Path(rar_exe).with_name("UnRAR.exe")
                    if unrar_exe.is_file():
                        rarfile.UNRAR_TOOL = str(unrar_exe)
            return rarfile.RarFile(fs.native_path(archive), "r"), "rarfile"
        return None, ""

    @staticmethod
    def _rar_is_dir(info, kind: str) -> bool:
        """目录项判定：两后端都用方法，但名字不同（cffi: ``is_dir`` / rarfile: ``isdir``）。"""
        return info.is_dir() if kind == "cffi" else info.isdir()

    @staticmethod
    def _rar_crc32(info, kind: str) -> int | None:
        """按 RAR 校验类型判断 CRC 是否可用，保留有效的零值。

        随包引擎的 HashType 为 1 时记录 CRC-32，其他类型没有可用于内容指纹的 CRC。
        rarfile 已将未记录的 CRC 表示为 None。
        """
        if kind == "cffi" and info._header.headerDataEx.HashType != 1:
            return None
        return getattr(info, "CRC", None)

    @staticmethod
    def _rar_file_names(rf, kind: str) -> list[str]:
        """RAR 内文件清单（排除目录项）。cffi 的目录项不带尾斜杠，故统一走 infolist 过滤。"""
        return [it.filename for it in rf.infolist() if not ArchiveService._rar_is_dir(it, kind)]

    @staticmethod
    def _rar_resolve_member(rf, kind: str, info):
        """将文件复制或硬链接引用解析为归档内的真实文件成员。

        随包引擎未填充引用目标名，使用 rarfile 的纯元数据解析补齐，仍由随包引擎读取内容。
        引用链不得循环，不接受符号链接或目录连接，也不访问归档外的文件。
        """
        ArchiveService._safe_member_name(info.filename)
        if ArchiveService._rar_is_link(info, kind):
            raise ValueError(tr("不支持归档链接：{path}", path=info.filename))
        if kind == "cffi":
            redir_type = getattr(info._header.headerDataEx, "RedirType", 0)
            if not redir_type:
                return info
            if redir_type not in (4, 5):
                raise ValueError(f"Unsupported RAR redirection: {info.filename}")
            if not RARFILE_AVAILABLE:
                raise ValueError("RAR file references require rarfile metadata support")
            with rarfile.RarFile(rf.filename) as metadata:
                resolved = ArchiveService._rar_resolve_member(
                    metadata, "rarfile", metadata.getinfo(info.filename.replace("\\", "/"))
                )
            by_name = {member.filename.replace("\\", "/"): member for member in rf.infolist()}
            resolved = by_name[resolved.filename.replace("\\", "/")]
        else:
            visited: set[str] = set()
            resolved = info
            while getattr(resolved, "file_redir", None):
                if resolved.filename in visited:
                    raise ValueError(f"Cyclic RAR file reference: {resolved.filename}")
                visited.add(resolved.filename)
                redir_type, _flags, target = resolved.file_redir
                if redir_type not in (4, 5):
                    raise ValueError(f"Unsupported RAR redirection: {resolved.filename}")
                ArchiveService._safe_member_name(target)
                resolved = rf.getinfo(target)
                ArchiveService._safe_member_name(resolved.filename)
                if ArchiveService._rar_is_link(resolved, kind):
                    raise ValueError(tr("不支持归档链接：{path}", path=resolved.filename))
        if ArchiveService._rar_is_dir(resolved, kind):
            raise ValueError(f"RAR file reference points to a directory: {info.filename}")
        return resolved

    @staticmethod
    def _rar_read_member(rf, kind: str, name: str) -> bytes:
        """读取成员的真实内容并校验长度，防止文件引用被误读取为空字节。"""
        by_name = {member.filename.replace("\\", "/"): member for member in rf.infolist()}
        info = by_name[name.replace("\\", "/")]
        resolved = ArchiveService._rar_resolve_member(rf, kind, info)
        data = rf.read(resolved.filename)
        if len(data) != resolved.file_size:
            raise ValueError(f"Incomplete RAR member: {name}")
        return data

    @staticmethod
    def _rar_stream_member_cffi(rf, kind: str, name: str, out_fh) -> int:
        """流式解压单个成员写入 out_fh，返回写入字节数。

        unrar2-cffi 的整成员 read() 用收集器按 ``bytes +=`` 逐块拼接，是 O(n²)
        内存复制（287MB 成员实测数十秒）；此处改用 C 回调逐块直写磁盘，
        语义保持一致：CRC 由引擎校验，长度与 file_size 不符即报错。
        暂停/取消仍遵循成员边界约定（见 _rar_extract_all）。
        """
        from unrar.cffi.unrarlib import RarArchive

        by_name = {member.filename.replace("\\", "/"): member for member in rf.infolist()}
        info = by_name[name.replace("\\", "/")]
        resolved = ArchiveService._rar_resolve_member(rf, kind, info)
        state = [0]

        def collector(chunk: bytes) -> None:
            out_fh.write(chunk)
            state[0] += len(chunk)

        with RarArchive.open_for_processing(fs.native_path(rf.filename)) as rar:
            for header in rar.iterate_headers():
                if header.FileNameW == resolved.filename:
                    header.test(collector)
                    break
                header.skip()
            else:
                raise ValueError(f"RAR member not found: {name}")
        if state[0] != resolved.file_size:
            raise ValueError(f"Incomplete RAR member: {name}")
        return state[0]

    def _rar_extract_all(
        self,
        rf,
        kind: str,
        target: Path,
        progress_cb=None,
        checkpoint=None,
        should_cancel=None,
    ) -> None:
        """将 RAR 内容解压到目标目录。

        两种后端均逐成员读取并写入；全部成员须在首次写盘前通过路径与链接预检。
        """
        self._validate_rar_members(rf, kind, target)
        fs.ensure_dir(target)
        infos = list(rf.infolist())
        files = [it for it in infos if not self._rar_is_dir(it, kind)]
        total = max(1, len(files))
        done = 0
        for it in infos:
            self._check_extract_continue(checkpoint, should_cancel)
            outp = self._safe_output_path(target, it.filename)
            if self._rar_is_dir(it, kind):
                fs.ensure_dir(outp)
                continue
            fs.ensure_dir(outp.parent)
            with open(fs.native_path(outp), "wb") as out_fh:
                if kind == "rarfile":
                    resolved = self._rar_resolve_member(rf, kind, it)
                    with rf.open(resolved) as src_fh:
                        while True:
                            self._check_extract_continue(checkpoint, should_cancel)
                            chunk = src_fh.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            out_fh.write(chunk)
                else:
                    # unrar.cffi 整成员 read 的收集器为 O(n²) 拼接；改流式回调直写。
                    self._rar_stream_member_cffi(rf, kind, it.filename, out_fh)
            done += 1
            self._emit_progress(progress_cb, 0.05 + 0.90 * done / total)

    @staticmethod
    def _iter_files_with_sizes(source: Path, checkpoint=None, should_cancel=None):
        """收集 source 下所有文件 + 各自大小 + 总字节。返回 (files, sizes, total)。"""
        files: list[Path] = []
        sizes: list[int] = []
        total = 0
        for fp in sorted(fs.iter_files(source)):
            if should_cancel is not None and should_cancel():
                raise _CompressCancelled()
            if checkpoint is not None and not checkpoint():
                raise _CompressCancelled()
            if fs.is_file(fp):
                try:
                    sz = os.path.getsize(fs.native_path(fp))
                except OSError:
                    sz = 0
                files.append(fp)
                sizes.append(sz)
                total += sz
        return files, sizes, total

    def compress_to_zip(
        self, source_dir: str | Path, output_path: str | Path, progress_cb=None, should_cancel=None, checkpoint=None
    ) -> bool:
        """压缩为包含同名顶层目录的 ZIP。

        顶层目录避免手动解压时将成员散落到目标目录；内容指纹会剥离单一顶层，
        不影响不同存储形式的内容比较。progress_cb 按已写入字节比例报告进度；
        每个文件写入前检查 should_cancel，取消时删除未完成归档。
        """
        source = Path(source_dir)
        output = Path(output_path)

        if not fs.is_dir(source):
            logger.error("源文件夹不存在: %s", source)
            return False

        try:
            fs.ensure_dir(output.parent)
            files, sizes, total = self._iter_files_with_sizes(source, checkpoint, should_cancel)
            done = 0
            with zipfile.ZipFile(fs.native_path(output), "w", zipfile.ZIP_DEFLATED) as zf:
                for file_path, fsize in zip(files, sizes):
                    if should_cancel and should_cancel():
                        logger.info("压缩被取消(zip): %s", source.name)
                        raise _CompressCancelled()
                    if checkpoint is not None and not checkpoint():
                        raise _CompressCancelled()
                    arcname = file_path.relative_to(source.parent).as_posix()
                    info = zipfile.ZipInfo.from_file(fs.native_path(file_path), arcname)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    with (
                        open(fs.native_path(file_path), "rb") as src_fh,
                        zf.open(info, "w", force_zip64=True) as dst_fh,
                    ):
                        while True:
                            if should_cancel and should_cancel():
                                raise _CompressCancelled()
                            if checkpoint is not None and not checkpoint():
                                raise _CompressCancelled()
                            chunk = src_fh.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            dst_fh.write(chunk)
                            done += len(chunk)
                            if progress_cb and total > 0:
                                try:
                                    progress_cb(done / total)
                                except Exception:
                                    pass

            logger.info("压缩完成: %s -> %s", source.name, output.name)
            return True
        except _CompressCancelled:
            try:
                fs.unlink(output, missing_ok=True)
            except OSError:
                pass
            return False
        except Exception as e:
            logger.error("压缩失败: %s", e)
            return False

    def compress_to_7z(
        self, source_dir: str | Path, output_path: str | Path, progress_cb=None, should_cancel=None, checkpoint=None
    ) -> bool:
        """使用 py7zr 压缩为含同名顶层目录的 7z。

        每个文件写入后按累计字节比例报告进度；单个大文件写入期间无法继续细分。
        """
        if not PY7ZR_AVAILABLE:
            logger.error("py7zr 未安装，无法创建 .7z")
            return False
        source = Path(source_dir)
        output = Path(output_path)
        if not fs.is_dir(source):
            logger.error("源文件夹不存在: %s", source)
            return False
        try:
            fs.ensure_dir(output.parent)
            # 使用较低的 LZMA2 压缩等级，减少已压缩贴图和缓冲数据的重复压缩开销。
            filters = None
            try:
                filters = [{"id": py7zr.FILTER_LZMA2, "preset": 1}]
            except AttributeError:
                filters = None
            files, sizes, total = self._iter_files_with_sizes(source, checkpoint, should_cancel)
            done = 0
            with py7zr.SevenZipFile(fs.native_path(output), "w", filters=filters) as sz:
                for file_path, fsize in zip(files, sizes):
                    if should_cancel and should_cancel():
                        logger.info("压缩被取消(7z): %s", source.name)
                        raise _CompressCancelled()
                    if checkpoint is not None and not checkpoint():
                        raise _CompressCancelled()
                    arcname = file_path.relative_to(source.parent)
                    sz.write(fs.native_path(file_path), str(arcname).replace("\\", "/"))
                    done += fsize
                    if progress_cb and total > 0:
                        try:
                            progress_cb(done / total)
                        except Exception:
                            pass
            logger.info("压缩完成(7z): %s -> %s", source.name, output.name)
            return True
        except _CompressCancelled:
            try:
                fs.unlink(output, missing_ok=True)
            except OSError:
                pass
            return False
        except Exception as e:
            logger.error("7z 压缩失败: %s", e)
            # 半成品清理，避免残留损坏包被后续误认成 mod
            try:
                fs.unlink(output, missing_ok=True)
            except OSError:
                pass
            return False

    def compress_to_rar(
        self, source_dir: str | Path, output_path: str | Path, progress_cb=None, should_cancel=None, checkpoint=None
    ) -> bool:
        """调用 WinRAR 的 rar.exe 压缩为含顶层目录的 RAR，不可用时返回 False。

        通过 -idn 隐藏文件名并保留百分比，从标准输出解析实时进度；
        进度解析失败不影响压缩结果。
        """
        rar_exe = find_winrar_rar_exe()
        if not rar_exe:
            logger.error("未检测到 WinRAR（rar.exe），无法创建 .rar")
            return False
        source = Path(source_dir)
        output = Path(output_path)
        if not source.exists() or not source.is_dir():
            logger.error("源文件夹不存在: %s", source)
            return False
        try:
            import re
            import subprocess

            output.parent.mkdir(parents=True, exist_ok=True)
            output.unlink(missing_ok=True)  # 压缩前移除同名归档，以满足 RAR 工具的写入要求。
            creationflags = 0
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                creationflags = subprocess.CREATE_NO_WINDOW  # 不弹黑框
            # 使用 -idn 隐藏文件名并保留进度。按二进制读取输出，
            # 以回车或换行分块解析百分比，避免系统编码横幅造成解码失败。
            proc = subprocess.Popen(
                [rar_exe, "a", "-ep1", "-r", "-o+", "-idn", str(output), source.name],
                cwd=str(source.parent),
                creationflags=creationflags,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            pct_re = re.compile(rb"(\d{1,3})%")
            last = -1
            try:
                # 后台读取标准输出，主循环以队列超时轮询取消状态，
                # 避免压缩器长时间无输出时阻塞取消请求。
                import os as _os
                import queue as _queue
                import threading as _threading

                _CANCEL_POLL_S = 0.05
                chunks: _queue.Queue = _queue.Queue(maxsize=64)
                fd = proc.stdout.fileno() if proc.stdout else None

                def _pump() -> None:
                    """从 RAR 子进程输出管道读取进度并投递到有界队列，结束时发送空块哨兵。"""
                    try:
                        while True:
                            try:
                                block = _os.read(fd, 4096)
                            except OSError:
                                block = b""
                            if not block:
                                break
                            try:
                                chunks.put(block, timeout=1.0)
                            except _queue.Full:
                                pass  # 队列已满时跳过本次进度数据，继续排空子进程输出。
                    finally:
                        chunks.put(b"")  # 结束哨兵

                pump = None
                if fd is not None:
                    pump = _threading.Thread(target=_pump, name="rar-progress-pump", daemon=True)
                    pump.start()

                while fd is not None:
                    # 取消时终止 RAR 子进程。
                    if should_cancel and should_cancel():
                        logger.info("压缩被取消(rar)，终止 rar.exe: %s", source.name)
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        try:
                            output.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return False
                    if checkpoint is not None and not checkpoint():
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        return False
                    try:
                        chunk = chunks.get(timeout=_CANCEL_POLL_S)
                    except _queue.Empty:
                        # 无输出时继续轮询仍在执行的进程，进程结束后处理结果。
                        if proc.poll() is not None and chunks.empty():
                            break
                        continue
                    if not chunk:
                        break
                    for m in pct_re.finditer(chunk):
                        pct = min(100, int(m.group(1)))
                        if pct > last and progress_cb:  # 单调推进，忽略回跳/重复
                            last = pct
                            try:
                                progress_cb(pct / 100.0)
                            except Exception:
                                pass
            except Exception:
                pass
            proc.wait(timeout=600)
            if proc.returncode != 0 or not output.exists():
                logger.error("RAR 压缩失败 (rc=%s)", proc.returncode)
                try:
                    output.unlink(missing_ok=True)
                except OSError:
                    pass
                return False
            logger.info("压缩完成(rar): %s -> %s", source.name, output.name)
            return True
        except Exception as e:
            logger.error("RAR 压缩异常: %s", e)
            try:
                output.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def compress(
        self,
        source_dir: str | Path,
        output_base: str | Path,
        fmt: str = "zip",
        progress_cb=None,
        should_cancel=None,
        checkpoint=None,
    ) -> Path | None:
        """按指定格式压缩文件夹，返回实际产物路径，失败返回 None。

        output_base 不含扩展名，方法按 zip、7z 或 rar 添加后缀。RAR 工具不可用时改用 ZIP。
        所有格式均包含同名顶层目录，progress_cb 和 should_cancel 透传至压缩器。
        取消时中止压缩并清理未完成文件。
        """
        fmt = (fmt or "zip").lower()
        base = Path(output_base)
        if fmt == "7z" and PY7ZR_AVAILABLE:
            out = base.with_suffix(".7z")
            return out if self.compress_to_7z(source_dir, out, progress_cb, should_cancel, checkpoint) else None
        if fmt == "rar" and rar_compress_available():
            out = base.with_suffix(".rar")
            if self.compress_to_rar(source_dir, out, progress_cb, should_cancel, checkpoint):
                return out
            # 取消时不回退 zip（否则又跑一遍压缩，白等）
            if should_cancel and should_cancel():
                return None
            # rar 失败 → 回退 zip
            logger.warning("RAR 压缩失败，回退 ZIP: %s", base.name)
        elif fmt == "rar":
            logger.warning("未安装 WinRAR，RAR 存储回退 ZIP: %s", base.name)
        elif fmt == "7z":
            logger.warning("py7zr 不可用，7z 存储回退 ZIP: %s", base.name)
        # 默认 / 回退：zip
        out = base.with_suffix(".zip")
        return out if self.compress_to_zip(source_dir, out, progress_cb, should_cancel, checkpoint) else None

    # 向归档追加 .d3dxmeta 元数据成员。

    def inject_member_7z(
        self, archive_path: str | Path, arcname: str, data: bytes, allow_rewrite: bool = False
    ) -> bool:
        """向 7z 追加成员，已有同名成员时按 allow_rewrite 决定是否重写。

        新增成员作为独立块追加，无需重新压缩原有数据；同名覆盖会重建归档。
        默认禁止重写并返回 False，调用方须明确处理该结果。
        """
        if not PY7ZR_AVAILABLE:
            return False
        archive = Path(archive_path)
        try:
            arcname = self._safe_member_name(arcname)
            # 探测是否已存在同名成员，决定走「追加快路径」还是回退外置 sidecar
            with open_7z(archive) as sz:
                self._validate_7z_members(sz)
                existing = set(sz.getnames())
            if arcname in existing:
                if not allow_rewrite:
                    # 不在主线程做多秒级整包重压；返回 False → 上层写外置 sidecar 回退处理。
                    return False
                return self._rewrite_7z_with_member(archive, arcname, data)
            # 快路径：追加模式，仅写新块，不重压既有 99MB 内容
            with py7zr.SevenZipFile(str(archive), mode="a") as sz:
                sz.writestr(data, arcname)
            return True
        except Exception as e:
            # 追加失败也不做慢速重压（除非显式允许）——回退外置 sidecar。
            logger.warning("7z 追加成员失败: %s", e)
            if allow_rewrite:
                return self._rewrite_7z_with_member(archive, arcname, data)
            return False

    def _rewrite_7z_with_member(self, archive: Path, arcname: str, data: bytes) -> bool:
        """慢路径：解全包→写/覆盖成员→整包重压。仅用于覆盖已存在成员（追加会重复）。"""
        if not PY7ZR_AVAILABLE:
            return False
        from src.utils.temp_dirs import mkdtemp

        tmpdir = None
        tmp_out = None
        try:
            arcname = self._safe_member_name(arcname)
            with open_7z(archive) as sz:
                self._validate_7z_members(sz)
                tmpdir = Path(mkdtemp(prefix="7z_inject_"))
                self._validate_7z_members(sz, tmpdir)
                sz.extractall(path=str(tmpdir))
            target = self._safe_output_path(tmpdir, arcname)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            tmp_out = archive.with_name(archive.stem + "_inject_tmp.7z")
            tmp_out.unlink(missing_ok=True)
            with py7zr.SevenZipFile(str(tmp_out), mode="w") as sz:
                for fp in sorted(tmpdir.rglob("*")):
                    if fp.is_file():
                        sz.write(str(fp), str(fp.relative_to(tmpdir)).replace("\\", "/"))
            archive.unlink(missing_ok=True)
            tmp_out.replace(archive)
            return True
        except Exception as e:
            logger.error("7z 注入成员失败 (%s): %s", arcname, e)
            try:
                if tmp_out is not None:
                    tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        finally:
            if tmpdir is not None:
                shutil.rmtree(str(tmpdir), ignore_errors=True)

    def remove_members_7z(self, archive_path: str | Path, pred) -> bool:
        """从 .7z 移除满足 ``pred(name)`` 的成员（整包重压实现）。无匹配则免重压直接成功。"""
        if not PY7ZR_AVAILABLE:
            return False
        archive = Path(archive_path)
        from src.utils.temp_dirs import mkdtemp

        tmpdir = None
        try:
            with open_7z(archive) as sz:
                self._validate_7z_members(sz)
                names = [n for n in sz.getnames()]
                if not any(pred(n) for n in names):
                    return True
                tmpdir = Path(mkdtemp(prefix="7z_strip_"))
                self._validate_7z_members(sz, tmpdir)
                sz.extractall(path=str(tmpdir))
            tmp_out = archive.with_name(archive.stem + "_strip_tmp.7z")
            tmp_out.unlink(missing_ok=True)
            with py7zr.SevenZipFile(str(tmp_out), mode="w") as sz:
                for fp in sorted(tmpdir.rglob("*")):
                    if not fp.is_file():
                        continue
                    rel = str(fp.relative_to(tmpdir)).replace("\\", "/")
                    if pred(rel):
                        continue
                    sz.write(str(fp), rel)
            archive.unlink(missing_ok=True)
            tmp_out.replace(archive)
            return True
        except Exception as e:
            logger.error("7z 移除成员失败: %s", e)
            return False
        finally:
            if tmpdir is not None:
                shutil.rmtree(str(tmpdir), ignore_errors=True)

    def inject_member_rar(self, archive_path: str | Path, arcname: str, data: bytes) -> bool:
        """向已存在的 .rar 追加/覆盖成员（WinRAR ``rar a`` + ``-ap<内部路径前缀>``）。

        WinRAR 支持向已有归档就地追加成员，无需整包重建。把待写内容落到临时暂存目录，
        用 ``-ap{top}`` 指定归档内路径前缀，使成员进到 ``{top}/.d3dxmeta/info.json``。
        """
        rar_exe = find_winrar_rar_exe()
        if not rar_exe:
            return False
        archive = Path(archive_path)
        try:
            arcname = self._safe_member_name(arcname)
        except ValueError as error:
            logger.error("RAR 注入成员异常: %s", error)
            return False
        # 拆出「归档内目录前缀」与「文件名」：rar 用 -ap 指定前缀、参数只给要加的本地文件
        if "/" in arcname:
            prefix, fname = arcname.rsplit("/", 1)
        else:
            prefix, fname = "", arcname
        import subprocess

        from src.utils.temp_dirs import mkdtemp

        tmpdir = Path(mkdtemp(prefix="rar_inject_"))
        try:
            # 先剔除旧的同路径成员（覆盖语义），再加新的
            self.remove_members_rar(archive, lambda n: n.replace("\\", "/") == arcname)
            local = self._safe_output_path(tmpdir, fname)
            local.write_bytes(data)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            cmd = [rar_exe, "a", "-o+", "-idq", "-ep"]
            if prefix:
                cmd.append(f"-ap{prefix}")
            cmd += [str(archive), fname]
            proc = subprocess.run(cmd, cwd=str(tmpdir), creationflags=creationflags, capture_output=True, timeout=300)
            if proc.returncode != 0:
                logger.error(
                    "RAR 注入成员失败 (rc=%s): %s",
                    proc.returncode,
                    (proc.stderr or b"").decode("utf-8", "ignore")[:200],
                )
                return False
            return True
        except Exception as e:
            logger.error("RAR 注入成员异常: %s", e)
            return False
        finally:
            shutil.rmtree(str(tmpdir), ignore_errors=True)

    def remove_members_rar(self, archive_path: str | Path, pred) -> bool:
        """从 .rar 删除满足 ``pred(name)`` 的成员（WinRAR ``rar d``）。无匹配则直接成功。"""
        rar_exe = find_winrar_rar_exe()
        if not rar_exe:
            return False
        archive = Path(archive_path)
        if not archive.exists():
            return True
        try:
            targets = [n for n in self.list_contents(archive) if pred(n.replace("\\", "/"))]
            if not targets:
                return True
            import subprocess

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            # rar d 匹配成员名须用归档内的原生路径分隔符（WinRAR 在 Windows 下用反斜杠）：
            # 传正斜杠会匹配不到、返回 rc=10（no files deleted）。故用 list_contents 返回的原样。
            cmd = [rar_exe, "d", "-idq", str(archive)] + list(targets)
            proc = subprocess.run(cmd, creationflags=creationflags, capture_output=True, timeout=300)
            return proc.returncode == 0
        except Exception as e:
            logger.error("RAR 删除成员异常: %s", e)
            return False

    # 内容读取

    def list_contents(self, archive_path: str | Path) -> list[str]:
        """列出压缩包中的文件（不含目录条目）

        参数：
            archive_path: 压缩包路径

        返回：
            文件路径列表（内部相对路径）
        """
        archive = Path(archive_path)
        suffix = archive.suffix.lower()

        try:
            if suffix == ".zip":
                with zipfile.ZipFile(fs.native_path(archive), "r") as zf:
                    return [n for n in zf.namelist() if not n.endswith("/")]
            elif suffix == ".7z":
                if not PY7ZR_AVAILABLE:
                    logger.error("py7zr 未安装，无法读取 .7z 文件")
                    return []
                with open_7z(archive) as sz:
                    return [info.filename for info in sz.list() if not info.is_directory]
            elif suffix == ".rar":
                if not RAR_AVAILABLE:
                    logger.error("无可用 RAR 解压后端，无法读取 .rar 文件")
                    return []
                rf, kind = self._rar_open(archive)
                if rf is None:
                    return []
                return self._rar_file_names(rf, kind)
            else:
                logger.error("不支持的压缩格式: %s", suffix)
                return []
        except Exception as e:
            logger.error("列出压缩包内容失败 (%s): %s", archive.name, e)
            return []

    def list_entries(self, archive_path: str | Path) -> list[tuple[str, int, int]] | None:
        """只读归档成员表，返回路径、解压后大小及 CRC-32，不解压文件。

        目录成员被排除，路径统一为正斜杠并保留归档顶层。空归档返回空列表；
        空文件未记录 CRC 时使用空字节的固定校验值 0；其他成员缺少可用 CRC 时返回 None。
        无法读取成员表时同样返回 None。
        调用方须通过实际内容计算相同字段，保持内容指纹公式一致。
        """
        archive = Path(archive_path)
        suffix = archive.suffix.lower()

        def _accept(rel: str, size, crc) -> tuple[str, int, int] | None:
            """归一成员大小和 CRC；零字节成员无需数据流也能确定校验值。"""
            if crc is None and size == 0:
                crc = 0
            if crc is None:
                return None
            size = int(size or 0)
            crc = int(crc) & 0xFFFFFFFF
            return rel.replace("\\", "/"), size, crc

        try:
            if suffix == ".zip":
                with zipfile.ZipFile(fs.native_path(archive), "r") as zf:
                    infos = [i for i in zf.infolist() if not i.is_dir()]
                    raw = [(i.filename, i.file_size, i.CRC) for i in infos]
            elif suffix == ".7z":
                if not PY7ZR_AVAILABLE:
                    return None
                with open_7z(archive) as sz:
                    infos = [i for i in sz.list() if not i.is_directory]
                    raw = [(i.filename, i.uncompressed, i.crc32) for i in infos]
            elif suffix == ".rar":
                if not RAR_AVAILABLE:
                    return None
                rf, kind = self._rar_open(archive)
                if rf is None:
                    return None
                raw = []
                for info in rf.infolist():
                    if self._rar_is_dir(info, kind):
                        continue
                    resolved = self._rar_resolve_member(rf, kind, info)
                    raw.append((info.filename, resolved.file_size, self._rar_crc32(resolved, kind)))
            else:
                return None
        except Exception as e:
            logger.debug("读取归档成员表失败，将回退逐字节 (%s): %s", archive.name, e)
            return None

        entries: list[tuple[str, int, int]] = []
        for name, size, crc in raw:
            accepted = _accept(name, size, crc)
            if accepted is None:
                # 任一成员缺少可用 CRC 时读取完整归档内容，不能忽略该成员后生成身份。
                logger.debug("归档成员缺可用 CRC，整包回退逐字节: %s -> %s", archive.name, name)
                return None
            entries.append(accepted)
        return entries

    def read_all_inis(self, archive_path: str | Path) -> dict:
        """一次打开归档并读取全部 INI，排除元数据目录。

        返回成员名称与字节内容的映射，避免逐个读取时反复初始化归档及解压器。
        """
        archive = Path(archive_path)
        suffix = archive.suffix.lower()
        result: dict[str, bytes] = {}

        def _is_ini(n: str) -> bool:
            """筛选不属于管理元数据目录的 INI 文件成员，兼容归档中的两种路径分隔符。"""
            nn = n.replace("\\", "/")
            return not nn.endswith("/") and nn.lower().endswith(".ini") and META_DIR not in nn.split("/")

        try:
            if suffix == ".zip":
                with zipfile.ZipFile(fs.native_path(archive), "r") as zf:
                    for n in zf.namelist():
                        if _is_ini(n):
                            result[n] = zf.read(n)
            elif suffix == ".7z":
                if not PY7ZR_AVAILABLE:
                    return {}
                # py7zr 通过单次打开和定向提取接口读取归档成员。
                # 仅提取 INI 成员到临时目录后读取，避免解压无关的大型纹理文件。
                from src.utils.temp_dirs import mkdtemp

                with open_7z(archive) as sz:
                    self._validate_7z_members(sz)
                    names = [n for n in sz.getnames() if _is_ini(n)]
                    if not names:
                        return {}
                    tmpdir = Path(mkdtemp(prefix="7z_inis_"))
                    try:
                        self._validate_7z_members(sz, tmpdir)
                        sz.extract(path=str(tmpdir), targets=names)
                        for n in names:
                            fp2 = self._safe_output_path(tmpdir, n)
                            if fp2.is_file():
                                result[n] = fp2.read_bytes()
                    finally:
                        shutil.rmtree(str(tmpdir), ignore_errors=True)
            elif suffix == ".rar":
                if not RAR_AVAILABLE:
                    return {}
                rf, kind = self._rar_open(archive)
                if rf is None:
                    return {}
                for n in self._rar_file_names(rf, kind):
                    if _is_ini(n):
                        try:
                            result[n] = self._rar_read_member(rf, kind, n)
                        except Exception:
                            pass
        except Exception as e:
            logger.error("批量读归档 ini 失败 (%s): %s", archive.name, e)
        return result

    def read_file(self, archive_path: str | Path, internal_path: str) -> bytes | None:
        """从压缩包中读取单个文件的内容

        参数：
            archive_path: 压缩包路径
            internal_path: 压缩包内的文件相对路径

        返回：
            文件字节内容，失败返回 None
        """
        archive = Path(archive_path)
        suffix = archive.suffix.lower()

        try:
            self._safe_member_name(internal_path)
            if suffix == ".zip":
                with zipfile.ZipFile(fs.native_path(archive), "r") as zf:
                    return zf.read(internal_path)
            elif suffix == ".7z":
                if not PY7ZR_AVAILABLE:
                    return None
                # 使用 py7zr 的 extract 接口提取单个成员到临时目录，再读取其内容。
                from src.utils.temp_dirs import mkdtemp

                with open_7z(archive) as sz:
                    self._validate_7z_members(sz)
                    tmpdir = Path(mkdtemp(prefix="7z_read_"))
                    try:
                        self._validate_7z_members(sz, tmpdir)
                        sz.extract(path=str(tmpdir), targets=[internal_path])
                        out = self._safe_output_path(tmpdir, internal_path)
                        return out.read_bytes() if out.is_file() else None
                    finally:
                        shutil.rmtree(str(tmpdir), ignore_errors=True)
            elif suffix == ".rar":
                if not RAR_AVAILABLE:
                    return None
                rf, kind = self._rar_open(archive)
                if rf is None:
                    return None
                return self._rar_read_member(rf, kind, internal_path)
            else:
                return None
        except Exception as e:
            logger.error("读取压缩包文件失败 (%s/%s): %s", archive.name, internal_path, e)
            return None

    def extract_files(self, archive_path: str | Path, internal_paths: list[str], dest_dir: str | Path) -> list[Path]:
        """从压缩包中提取指定文件到目标目录

        参数：
            archive_path: 压缩包路径
            internal_paths: 要提取的文件列表（内部路径）
            dest_dir: 解压目标目录

        返回：
            提取成功的文件路径列表
        """
        archive = Path(archive_path)
        dest = Path(dest_dir)
        suffix = archive.suffix.lower()
        extracted: list[Path] = []

        try:
            for name in internal_paths:
                self._safe_output_path(dest, name)
            if suffix == ".zip":
                with zipfile.ZipFile(fs.native_path(archive), "r") as zf:
                    self._validate_zip_members(zf.infolist(), dest)
                    fs.ensure_dir(dest)
                    for name in internal_paths:
                        try:
                            info = zf.getinfo(name)
                        except KeyError:
                            continue
                        output = self._safe_output_path(dest, name)
                        if info.is_dir():
                            fs.ensure_dir(output)
                        else:
                            fs.ensure_dir(output.parent)
                            with zf.open(info) as source, open(fs.native_path(output), "wb") as target:
                                shutil.copyfileobj(source, target)
                        extracted.append(output)
            elif suffix == ".7z":
                if not PY7ZR_AVAILABLE:
                    return []
                with open_7z(archive) as sz:
                    self._validate_7z_members(sz, dest)
                    fs.ensure_dir(dest)
                    sz.extract(path=fs.native_path(dest), targets=internal_paths)
                    for name in internal_paths:
                        p = self._safe_output_path(dest, name)
                        if fs.exists(p):
                            extracted.append(p)
            elif suffix == ".rar":
                if not RAR_AVAILABLE:
                    return []
                rf, kind = self._rar_open(archive)
                if rf is None:
                    return []
                self._validate_rar_members(rf, kind, dest)
                fs.ensure_dir(dest)
                # 两后端都提供 read，用 read+写入磁盘统一实现（unrar.cffi 无 extract）
                for name in internal_paths:
                    try:
                        data = self._rar_read_member(rf, kind, name)
                        outp = self._safe_output_path(dest, name)
                        fs.ensure_dir(outp.parent)
                        with open(fs.native_path(outp), "wb") as f:
                            f.write(data)
                        extracted.append(outp)
                    except Exception:
                        pass
        except Exception as e:
            logger.error("提取压缩包文件失败 (%s): %s", archive.name, e)

        return extracted

    # ZIP 修改

    def remove_files_from_zip(self, zip_path: str | Path, internal_paths: list[str]) -> bool:
        """从 ZIP 中批量移除文件（通过重建 ZIP 实现）

        参数：
            zip_path: ZIP 文件路径
            internal_paths: 要移除的文件路径列表

        返回：
            是否成功
        """
        zip_path = Path(zip_path)
        remove_set = set(internal_paths)
        try:
            temp_path = zip_path.parent / f"{zip_path.stem}_tmp.zip"
            with zipfile.ZipFile(zip_path, "r") as zf_in:
                with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as zf_out:
                    for item in zf_in.infolist():
                        if item.filename not in remove_set:
                            zf_out.writestr(item, zf_in.read(item.filename))
            temp_path.replace(zip_path)
            logger.info("已从 ZIP 批量移除 %d 个文件", len(internal_paths))
            return True
        except Exception as e:
            logger.error("从 ZIP 批量移除文件失败: %s", e)
            temp_path = zip_path.parent / f"{zip_path.stem}_tmp.zip"
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            return False

    @staticmethod
    def _get_unique_path(path: Path) -> Path:
        """获取不冲突的路径"""
        counter = 1
        base = path
        while path.exists():
            path = base.parent / f"{base.name}_{counter}"
            counter += 1
        return path
