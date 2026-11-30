"""清除自带程序集上的「不可信」标记，避免 .NET 拒绝加载。

两类标记都会让 .NET Framework 拒绝加载程序集，pythonnet 初始化失败、
pywebview 起不来，界面表现就是**黑屏**：

1. ``Zone.Identifier`` 数据流（``ZoneId=3``）——从 zip 解压出来的文件会被
   Windows 打上，对应「右键压缩包 → 属性 → 勾选解除锁定」；
2. 低完整性级别（mandatory integrity label = Low）——目录被沙箱、安全软件或
   「低权限运行」的工具降级后，其中新建/改写的文件会继承 Low 标签
   （``icacls`` 里的 ``Mandatory Label\\Low``）。

两种情况最终都报同一句：

    RuntimeError: Failed to resolve Python.Runtime.Loader.Initialize
    from ...\\_internal\\pythonnet\\runtime\\Python.Runtime.dll

本模块让程序在启动时自己把标记清掉，用户「解压即用」，无需手动解除锁定。
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

_ZONE_STREAM = ":Zone.Identifier"

# 真正需要 .NET 加载的程序集：pythonnet 的运行时 DLL，以及 pywebview 的
# WebView2 托管 DLL（含 runtimes/ 下的原生 loader）。只清这几处即可，
# 不必遍历上千个文件。
_TARGET_GLOBS = (
    "pythonnet/runtime/*.dll",
    "webview/lib/**/*.dll",
)

#: 完整性级别 RID（SID 的最后一个子权威值）。
_SECURITY_MANDATORY_LOW_RID = 0x00001000
_SECURITY_MANDATORY_MEDIUM_RID = 0x00002000
_LABEL_SECURITY_INFORMATION = 0x00000010
_SE_FILE_OBJECT = 1
_SYSTEM_MANDATORY_LABEL_ACE_TYPE = 0x11


class _Acl(ctypes.Structure):
    _fields_ = (
        ("AclRevision", wintypes.BYTE),
        ("Sbz1", wintypes.BYTE),
        ("AclSize", wintypes.WORD),
        ("AceCount", wintypes.WORD),
        ("Sbz2", wintypes.WORD),
    )


class _AceHeader(ctypes.Structure):
    _fields_ = (
        ("AceType", wintypes.BYTE),
        ("AceFlags", wintypes.BYTE),
        ("AceSize", wintypes.WORD),
    )


class _Sid(ctypes.Structure):
    _fields_ = (
        ("Revision", wintypes.BYTE),
        ("SubAuthorityCount", wintypes.BYTE),
        ("IdentifierAuthority", wintypes.BYTE * 6),
    )


def _delete_zone_stream(path: Path) -> bool:
    """删除 ``path`` 上的 Zone.Identifier 数据流；确实删掉了才返回 True。"""
    if os.name != "nt":
        return False
    delete_file = ctypes.windll.kernel32.DeleteFileW
    delete_file.argtypes = [wintypes.LPCWSTR]
    delete_file.restype = wintypes.BOOL
    return bool(delete_file(str(path) + _ZONE_STREAM))


def has_zone_identifier(path: Path) -> bool:
    """判断文件是否带 Internet 区域标记（无标记或非 NTFS 返回 False）。"""
    try:
        with open(str(path) + _ZONE_STREAM, "r", errors="replace"):
            return True
    except OSError:
        return False


def bundled_root() -> Path | None:
    """冻结包的内置资源根目录（``_internal``）；源码模式返回 None。"""
    base = getattr(sys, "_MEIPASS", None)
    return Path(base) if base else None


def unblock_bundled_assemblies(root: Path | None = None) -> int:
    """清除自带程序集上的 Internet 区域标记，返回实际处理的数量。

    ``root`` 缺省取 :func:`bundled_root`；源码模式（无 ``_MEIPASS``）直接跳过。
    """
    base = root if root is not None else bundled_root()
    if base is None or not base.is_dir():
        return 0
    count = 0
    for pattern in _TARGET_GLOBS:
        for path in base.glob(pattern):
            if has_zone_identifier(path) and _delete_zone_stream(path):
                count += 1
    return count


def _first_label_rid(sacl_address: int) -> int | None:
    """从 SACL 里取第一条强制完整性标签 ACE 的 RID。"""
    acl = _Acl.from_address(sacl_address)
    offset = sacl_address + ctypes.sizeof(_Acl)
    for _ in range(acl.AceCount):
        ace = _AceHeader.from_address(offset)
        if not ace.AceSize:
            return None
        if ace.AceType == _SYSTEM_MANDATORY_LABEL_ACE_TYPE:
            sid_address = (
                offset + ctypes.sizeof(_AceHeader) + ctypes.sizeof(wintypes.DWORD)
            )
            sid = _Sid.from_address(sid_address)
            count = sid.SubAuthorityCount
            if not count:
                return None
            authorities = (wintypes.DWORD * count).from_address(
                sid_address + ctypes.sizeof(_Sid)
            )
            return int(authorities[count - 1])
        offset += ace.AceSize
    return None


def integrity_level(path: str | Path) -> int | None:
    """读取文件的强制完整性级别（RID）；读不到返回 None。

    常见取值：``0x1000`` Low、``0x2000`` Medium、``0x3000`` High。
    注意：没有显式标签的文件/目录（绝大多数情况）继承父目录的默认值，
    不会留下标签 ACE，此时返回 None——它**不是**低完整性。
    """
    if os.name != "nt":
        return None
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_info = advapi32.GetNamedSecurityInfoW
    get_info.argtypes = (
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    get_info.restype = wintypes.DWORD
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    sacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    code = get_info(
        str(path),
        _SE_FILE_OBJECT,
        _LABEL_SECURITY_INFORMATION,
        None,
        None,
        None,
        ctypes.byref(sacl),
        ctypes.byref(descriptor),
    )
    if code or not sacl.value:
        if descriptor.value:
            local_free(descriptor)
        return None
    try:
        return _first_label_rid(sacl.value)
    finally:
        local_free(descriptor)


def raise_integrity(path: str | Path, level: str = "Medium") -> bool:
    """把文件完整性级别提到 ``level``；改不动（如低权限进程）返回 False。"""
    if os.name != "nt":
        return False
    try:
        completed = subprocess.run(
            ["icacls", str(path), "/setintegritylevel", level],
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _pythonnet_runtime_dir(root: Path | None) -> Path | None:
    """定位 pythonnet 运行时目录：冻结包看 ``root``，源码模式看 site-packages。"""
    if root is not None:
        candidate = root / "pythonnet" / "runtime"
        return candidate if candidate.is_dir() else None
    try:
        spec = importlib.util.find_spec("pythonnet")
    except (ImportError, ValueError):
        return None
    origin = getattr(spec, "origin", None) if spec is not None else None
    if not origin:
        return None
    candidate = Path(origin).parent / "runtime"
    return candidate if candidate.is_dir() else None


def unblock_low_integrity_assemblies(root: Path | None = None) -> int:
    """把被降到低完整性级别的自带程序集提升回 Medium，返回处理数量。

    ``root`` 缺省：冻结包取 :func:`bundled_root`，源码模式取已安装的
    ``pythonnet/runtime``。
    """
    base = root if root is not None else bundled_root()
    directory = _pythonnet_runtime_dir(base)
    if directory is None:
        return 0
    count = 0
    for path in directory.glob("*.dll"):
        level = integrity_level(path)
        if level is not None and level < _SECURITY_MANDATORY_MEDIUM_RID:
            if raise_integrity(path):
                count += 1
    return count
