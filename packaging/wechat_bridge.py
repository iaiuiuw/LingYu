"""微信桥接模块：通过 wxauto (UI Automation) 连接微信桌面客户端"""

import asyncio
import ctypes
import html
import hashlib
import importlib.util
import json
import multiprocessing
import os
import queue
import random
import re
import secrets
import subprocess
import sys
import tempfile
import time
import threading
import traceback
from ctypes import wintypes
from typing import Callable, Awaitable
from dataclasses import dataclass
from enum import Enum

from loguru import logger


def _running_process_names() -> set[str]:
    """Return lower-case executable names without relying on tasklist.

    Some Windows sessions deny access to tasklist even though the current
    user can inspect processes through the Win32 API.  That made a healthy
    WeChat client look like it was not running after a restart.
    """
    names: set[str] = set()
    if os.name == "nt":
        try:
            TH32CS_SNAPPROCESS = 0x00000002
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.CreateToolhelp32Snapshot.argtypes = [
                wintypes.DWORD,
                wintypes.DWORD,
            ]
            kernel32.Process32FirstW.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(PROCESSENTRY32W),
            ]
            kernel32.Process32NextW.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(PROCESSENTRY32W),
            ]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

            snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            if snapshot != INVALID_HANDLE_VALUE:
                try:
                    entry = PROCESSENTRY32W()
                    entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                    has_entry = bool(
                        kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
                    )
                    while has_entry:
                        names.add(entry.szExeFile.lower())
                        has_entry = bool(
                            kernel32.Process32NextW(
                                snapshot,
                                ctypes.byref(entry),
                            )
                        )
                finally:
                    kernel32.CloseHandle(snapshot)
        except Exception as e:
            logger.debug(f"通过 Win32 API 读取进程失败: {e}")

    if names:
        return names

    # Last-resort fallback for environments where the snapshot API is blocked.
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            timeout=5,
        )
        output = result.stdout.decode("utf-8", errors="ignore").lower()
        for line in output.splitlines():
            first = line.split(",", 1)[0].strip().strip('"')
            if first:
                names.add(first)
    except Exception as e:
        logger.debug(f"回退读取微信进程失败: {e}")
    return names


def _visible_window_process_ids(executable_names: set[str]) -> set[int]:
    """Find visible top-level window owners for the requested processes."""
    pids: set[int] = set()
    if os.name != "nt":
        return pids

    wanted = {name.lower() for name in executable_names}
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        enum_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HWND,
            wintypes.LPARAM,
        )

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True

            process_id = wintypes.DWORD()
            user32.GetWindowThreadProcessId(
                hwnd,
                ctypes.byref(process_id),
            )
            if not process_id.value:
                return True

            handle = kernel32.OpenProcess(
                0x1000,  # PROCESS_QUERY_LIMITED_INFORMATION
                False,
                process_id.value,
            )
            if not handle:
                return True
            try:
                size = wintypes.DWORD(1024)
                buffer = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(
                    handle,
                    0,
                    buffer,
                    ctypes.byref(size),
                ):
                    executable = os.path.basename(buffer.value).lower()
                    if executable in wanted:
                        pids.add(process_id.value)
            finally:
                kernel32.CloseHandle(handle)
            return True

        user32.EnumWindows(enum_proc(callback), 0)
    except Exception as e:
        logger.debug(f"读取微信窗口进程失败: {e}")
    return pids


def _capture_window_region(
    hwnd: int,
    box: tuple[int, int, int, int] | None = None,
):
    """Capture a window with PrintWindow and crop absolute screen coordinates.

    PIL's ImageGrab depends on an attached interactive desktop. Remote,
    locked, or service-backed Windows sessions can deny that API even though
    the target window is alive. PrintWindow works through the window's device
    context in those sessions and keeps OCR available.
    """
    from PIL import Image
    import win32gui
    import win32ui

    if not hwnd or not win32gui.IsWindow(hwnd):
        raise RuntimeError("微信窗口句柄无效")

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise RuntimeError("微信窗口尺寸无效")

    hwnd_dc = win32gui.GetWindowDC(hwnd)
    if not hwnd_dc:
        raise RuntimeError("无法获取微信窗口设备上下文")

    source_dc = None
    memory_dc = None
    bitmap = None
    try:
        source_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        memory_dc = source_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(source_dc, width, height)
        memory_dc.SelectObject(bitmap)

        flags = getattr(win32gui, "PW_RENDERFULLCONTENT", 0x00000002)
        captured = bool(
            ctypes.windll.user32.PrintWindow(
                hwnd,
                memory_dc.GetSafeHdc(),
                flags,
            )
        )
        if not captured:
            captured = bool(
                ctypes.windll.user32.PrintWindow(
                    hwnd,
                    memory_dc.GetSafeHdc(),
                    0,
                )
            )
        if not captured:
            raise RuntimeError("PrintWindow 截图失败")

        info = bitmap.GetInfo()
        data = bitmap.GetBitmapBits(True)
        image = Image.frombuffer(
            "RGB",
            (info["bmWidth"], info["bmHeight"]),
            data,
            "raw",
            "BGRX",
            0,
            1,
        )

        if box is not None:
            crop_left = max(left, int(box[0]))
            crop_top = max(top, int(box[1]))
            crop_right = min(right, int(box[2]))
            crop_bottom = min(bottom, int(box[3]))
            if crop_right <= crop_left or crop_bottom <= crop_top:
                raise RuntimeError("截图区域不在微信窗口内")
            image = image.crop(
                (
                    crop_left - left,
                    crop_top - top,
                    crop_right - left,
                    crop_bottom - top,
                )
            )

        # Some remote sessions return an all-black DC without reporting an
        # error. Treat that as a failed capture so the next fallback runs.
        if max(image.convert("L").getextrema()) == 0:
            raise RuntimeError("PrintWindow 返回空白图像")
        return image
    finally:
        if bitmap is not None:
            try:
                win32gui.DeleteObject(bitmap.GetHandle())
            except Exception:
                pass
        if memory_dc is not None:
            try:
                memory_dc.DeleteDC()
            except Exception:
                pass
        if source_dc is not None:
            try:
                source_dc.DeleteDC()
            except Exception:
                pass
        try:
            win32gui.ReleaseDC(hwnd, hwnd_dc)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# OCR 兼容层
# ---------------------------------------------------------------------------

# OCR 是「UIA 失效时唯一的会话定位手段」（find_session / _search_chat 都靠它），
# 但它有两个环境坑：
#
# 1. wechatauto 里写死了 ``from winsdk...``。winsdk 已停止维护，wheel 只到
#    cp311，Python 3.13 装不上；当前环境装的是它的继任者 winrt（模块名
#    ``winrt.windows.*``，API 一致）。这里注册别名，让老 import 语句走通。
# 2. ``uiautomation`` 在 import 时把主线程 CoInitialize 成 **STA**，而 winrt 3.x
#    的 IAsyncOperation 在 STA 线程里 await 会**死锁**（实测 60 秒不返回，表现
#    就是「OCR 卡死」）。新线程默认是 MTA，把 OCR 丢到专用单线程池里跑就正常
#    （实测 0.13~0.19 秒）。CHANGELOG 里那句「ScreenOCR 挑线程：主线程调用
#    8314ms 超时」就是这个问题，只是当时没定位到原因。
_OCR_TIMEOUT_SECONDS = 12.0
_OCR_EXECUTOR = None
_OCR_EXECUTOR_LOCK = threading.Lock()

_WINSDK_SUBMODULES = (
    "windows",
    "windows.foundation",
    "windows.foundation.collections",
    "windows.media",
    "windows.media.ocr",
    "windows.graphics",
    "windows.graphics.imaging",
    "windows.storage",
    "windows.storage.streams",
)


def _ensure_winsdk_alias() -> bool:
    """把 winrt 暴露成 wechatauto 期望的 ``winsdk`` 模块名。"""
    if "winsdk" in sys.modules:
        return True
    try:
        import winrt
    except ImportError:
        return False
    sys.modules["winsdk"] = winrt
    for sub in _WINSDK_SUBMODULES:
        try:
            sys.modules[f"winsdk.{sub}"] = importlib.import_module(f"winrt.{sub}")
        except Exception:
            continue
    return True


def _ocr_executor():
    """返回专用 OCR 线程池（单线程，固定跑在 MTA 线程上）。"""
    global _OCR_EXECUTOR
    with _OCR_EXECUTOR_LOCK:
        if _OCR_EXECUTOR is None:
            from concurrent.futures import ThreadPoolExecutor

            _OCR_EXECUTOR = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="lingyu-ocr",
            )
        return _OCR_EXECUTOR


def _install_wechatauto_ocr_compat() -> None:
    """让 wechatauto 的 WinRT OCR 在 STA 主线程环境里也能用。"""
    _ensure_winsdk_alias()
    try:
        from wechatauto.guia import ScreenOCR
    except Exception as e:
        logger.debug(f"加载 wechatauto OCR 兼容层失败: {e}")
        return

    if getattr(ScreenOCR, "_lingyu_threaded", False):
        return

    original = ScreenOCR.__dict__.get("recognize")
    if isinstance(original, staticmethod):
        original = original.__func__
    if original is None:
        return

    def threaded_recognize(image):
        """在 MTA 线程里执行 OCR；失败或超时返回空列表，不抛异常。"""
        try:
            return _ocr_executor().submit(original, image).result(
                timeout=_OCR_TIMEOUT_SECONDS
            )
        except Exception as e:
            logger.debug(f"OCR 识别失败，返回空结果: {type(e).__name__}: {e}")
            return []

    ScreenOCR.recognize = staticmethod(threaded_recognize)
    ScreenOCR._lingyu_threaded = True
    logger.debug("已启用 OCR 兼容层（winsdk→winrt 别名 + 独立 MTA 线程）")


# ---------------------------------------------------------------------------
# 会话名匹配兼容层
# ---------------------------------------------------------------------------

# OCR 会把会话名前的未读角标/图标读成「．．」「0」这类噪声，也会把消息预览的
# 类型标记（[文件] / [图片] / [表情]）拼进同一行。不剥掉这些，
# ``_name_matches`` 的 ``a in b`` 判断就会失败——实测「绝区零群」被读成
# 「．．绝区」后直接匹配不上，5 个会话只能定位到 3 个。
_OCR_NAME_NOISE_RE = re.compile(r"\[[^\]]{1,10}\]")
_OCR_NAME_STRIP_CHARS = "．.·-—_~ \u3000[]【】()（）:：|｜0123456789"


def _clean_ocr_name(text: str) -> str:
    """剥掉 OCR 会话名里的噪声前缀与消息类型标记。"""
    value = _OCR_NAME_NOISE_RE.sub("", str(text or ""))
    return value.strip().lstrip(_OCR_NAME_STRIP_CHARS).strip()


def _install_wechatauto_name_match_compat() -> None:
    """让 wechatauto 的会话名匹配容忍 OCR 噪声前缀。

    原始 ``WeChatGUI._name_matches`` 只做子串判断，清洗后再比较能救回
    「．．绝区」→「绝区零群」这类命中；同时给模糊匹配加最短长度保护，
    避免清洗后只剩一个字时误点到别的会话。
    """
    try:
        from wechatauto.guia import WeChatGUI
    except Exception as e:
        logger.debug(f"加载 wechatauto 会话名匹配兼容层失败: {e}")
        return

    if getattr(WeChatGUI, "_lingyu_name_match", False):
        return

    def tolerant_name_matches(ocr_name: str, target: str) -> bool:
        a = _clean_ocr_name(ocr_name)
        b = (target or "").strip()
        if not a or not b:
            return False
        if a == b:
            return True
        # 清洗后只剩一个字时不做模糊匹配：容易误点到别的会话
        if len(a) < 2:
            return False
        if a in b:
            return True
        if b in a and len(a) >= 3:
            return True
        return False

    WeChatGUI._name_matches = staticmethod(tolerant_name_matches)
    WeChatGUI._lingyu_name_match = True
    logger.debug("已启用会话名匹配兼容层（OCR 噪声前缀清洗）")


def _install_wechatauto_screenshot_compat() -> None:
    """Make wechatauto OCR survive RDP and restricted desktop sessions."""
    try:
        from wechatauto.guia import WeChatGUI
    except Exception as e:
        logger.debug(f"加载 wechatauto 截图兼容层失败: {e}")
        return

    if getattr(WeChatGUI, "_wechatbot_safe_screenshot", False):
        return

    def safe_grab_screen(self, box=None):
        from PIL import ImageGrab

        errors: list[str] = []
        last_error: Exception | None = None

        for delay in (0.0, 0.12):
            if delay:
                time.sleep(delay)
            try:
                return (
                    ImageGrab.grab(bbox=box, all_screens=True)
                    if box
                    else ImageGrab.grab(all_screens=True)
                )
            except Exception as exc:
                last_error = exc
                errors.append(f"桌面截图: {exc}")

        hwnd = int(getattr(self, "main_hwnd", 0) or 0)
        try:
            return _capture_window_region(hwnd, box)
        except Exception as exc:
            last_error = exc
            errors.append(f"窗口截图: {exc}")

        # A disconnected RDP session can leave the window iconized. Restore
        # it and retry both capture paths once before surfacing the error.
        try:
            if hwnd:
                user32 = ctypes.windll.user32
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 9)
                else:
                    user32.ShowWindow(hwnd, 5)
                user32.SetForegroundWindow(hwnd)
                time.sleep(0.2)
        except Exception as exc:
            errors.append(f"唤醒窗口: {exc}")

        try:
            return _capture_window_region(hwnd, box)
        except Exception as exc:
            last_error = exc
            errors.append(f"窗口重试: {exc}")

        try:
            return (
                ImageGrab.grab(bbox=box, all_screens=True)
                if box
                else ImageGrab.grab(all_screens=True)
            )
        except Exception as exc:
            last_error = exc
            errors.append(f"桌面重试: {exc}")

        logger.debug("截图兼容层尝试失败: " + "；".join(errors))
        raise RuntimeError(f"屏幕截图失败：{last_error}")

    WeChatGUI._grab_screen = safe_grab_screen
    WeChatGUI._wechatbot_safe_screenshot = True


def _install_wechatauto_input_box_guard() -> None:
    """让 ``guia.get_input_box()`` 在探测失败时**真的**返回 ``None``。

    wechatauto 的 ``get_input_box()`` 连续探测失败后会兜底返回一个按 ``render_h``
    比例算出来的**猜测矩形**，**永不返回 None**；而它自己的 docstring 写的是
    「探测失败返回 None（不再回退到默认布局，避免在错误坐标上误点）」。

    库里的安全网**全部**建立在「失败返回 None」这个假设上，于是被这一个返回值
    同时废掉：

    * ``focus_input()`` 的 ``if not box: return False`` —— 死代码；
    * 文本发送的 ``if not box: 重试``（6 次）—— 死代码；
    * ``_open_chat_and_settle()`` 的 5 次重试 —— 永远「成功」；
    * ``wx.open_chat()`` 的成败判断 —— 永远成功；
    * ``send_file()`` 的「会话复用」捷径 —— 输入框没就绪也照走。

    后果：附件被粘到猜测坐标上、根本没进输入框，而
    ``_paste_attachment_and_send`` 对**非图片**附件是**无条件 return True** 的，
    于是整条链路记成「发送成功」。0.8.7 实测：群聊 101.6 MB 视频下载成功、
    发送落空、日志记成功，聊天里什么都没多出来。

    这里把兜底换成 ``None``，并在放弃前**强制重新校准一次**（忽略
    ``_auto_recalibrated`` 的「每会话一次」限制，30 秒内不重复校准），
    让库原本的重试逻辑真正生效；定位不到就明确失败，不再往错误坐标上盲粘。
    """
    try:
        from wechatauto.guia import WeChatGUI
    except Exception as exc:  # pragma: no cover - 缺依赖时安静跳过
        logger.debug(f"加载 wechatauto 输入框兼容层失败: {exc}")
        return

    if getattr(WeChatGUI, "_wechatbot_strict_input_box", False):
        return

    WeChatGUI.get_input_box = _strict_input_box
    WeChatGUI._wechatbot_strict_input_box = True
    logger.info("已启用输入框严格定位：探测失败不再回退到猜测坐标")


#: 输入框定位的探测轮数 / 间隔，以及「强制重新校准」的最小间隔（秒）。
#: 抽成模块常量便于测试直接调小，不必真等 3 秒。
_INPUT_BOX_PROBE_ATTEMPTS = 6
_INPUT_BOX_PROBE_INTERVAL = 0.5
_INPUT_BOX_RECALIBRATE_INTERVAL = 30.0


def _strict_input_box(gui) -> tuple | None:
    """严格版输入框定位：UIA 优先 → 像素探测 → 重校准，全失败返回 ``None``。

    与 wechatauto 原实现的两点区别：

    * **不再兜底返回猜测矩形**——正是那个兜底让库里所有 ``if not box:`` 的
      安全网失效（细节见 :func:`_install_wechatauto_input_box_guard`）。
    * **像素探测换成从右半侧起扫**（:func:`_probe_input_box_rightside`），
      不再依赖可能是默认值的 ``sidebar_ratio``。
    """
    # 1) UIA 优先：矩形精确、不需要截屏，窗口缩在托盘里也照样有值。
    box = _uia_input_box(gui)
    if box:
        return box

    probe = _probe_input_box_rightside
    for _ in range(_INPUT_BOX_PROBE_ATTEMPTS):
        box = probe(gui)
        if box:
            return box
        time.sleep(_INPUT_BOX_PROBE_INTERVAL)
        gui._update_render_rect()

    # 探测失败：强制重新校准一次再试。原实现被 ``_auto_recalibrated`` 限制成
    # 「每会话只触发一次」，第二次失败就再也救不回来了。校准开销大，
    # 这个间隔内不重复做。
    now = time.time()
    if now - getattr(gui, "_wechatbot_last_recalibrate", 0.0) > _INPUT_BOX_RECALIBRATE_INTERVAL:
        gui._wechatbot_last_recalibrate = now
        gui._auto_recalibrated = False
        try:
            gui.calibrate_layout()
        except Exception as exc:
            logger.debug(f"重新校准微信布局失败: {exc}")
        box = _uia_input_box(gui)
        if box:
            logger.info("重新校准布局后（UIA）成功定位输入框")
            return box
        for _ in range(3):
            box = probe(gui)
            if box:
                logger.info("重新校准布局后成功定位输入框")
                return box
            time.sleep(_INPUT_BOX_PROBE_INTERVAL)
            gui._update_render_rect()

    logger.warning(
        "输入框定位失败（UIA + 像素探测 + 重新校准都没成功），本次放弃粘贴——"
        "宁可报失败，也不把附件粘到猜测出来的错误位置上"
    )
    return None


#: UIA 取输入框失败后的冷却时间（秒）。UIA 首次初始化或控件树异常时会抛错，
#: 而 ``get_input_box`` 是热路径，不能每次都白等一次超时。
_UIA_INPUT_BOX_RETRY_INTERVAL = 30.0
_uia_input_box_disabled_until = 0.0


def _uia_input_box(gui) -> tuple | None:
    """用 UIA 拿聊天输入框矩形，换算成渲染相对坐标（``(x0,y0,x1,y1)``）。

    UIA 给的 ``mmui::ChatInputField`` 矩形是**精确**的，而且不需要截屏——比
    像素探测可靠得多：像素探测依赖 ``right_pane_left``，而它来自
    ``sidebar_ratio``，那个值可能压根没测出来（见 :func:`_probe_input_box_rightside`）。

    UIA 层本身不可用时按 ``_UIA_INPUT_BOX_RETRY_INTERVAL`` 冷却，避免在
    ``get_input_box`` 这种热路径上反复付超时代价。
    """
    global _uia_input_box_disabled_until
    if time.time() < _uia_input_box_disabled_until:
        return None
    try:
        uia = gui._get_uia()
        if uia is None:
            _uia_input_box_disabled_until = time.time() + _UIA_INPUT_BOX_RETRY_INTERVAL
            return None
        ctrl = uia._chat_input(getattr(uia, "_win", None))
        if ctrl is None:
            return None
        rect = ctrl.BoundingRectangle
        left, top = int(rect.left), int(rect.top)
        right, bottom = int(rect.right), int(rect.bottom)
        if right - left < 50 or bottom - top < 30:
            return None
        ox = int(getattr(gui, "origin_x", 0) or 0)
        oy = int(getattr(gui, "origin_y", 0) or 0)
        return (left - ox, top - oy, right - ox, bottom - oy)
    except Exception as exc:  # noqa: BLE001 - UIA 不可用就走像素兜底
        logger.debug(f"UIA 取输入框矩形失败: {exc}")
        _uia_input_box_disabled_until = time.time() + _UIA_INPUT_BOX_RETRY_INTERVAL
        return None


def _probe_input_box_rightside(gui) -> tuple | None:
    """像素探测兜底：探测行**从右半侧起扫**，不依赖 ``right_pane_left``。

    wechatauto 原版从 ``right_pane_left``（= ``sidebar_ratio * render_w``）开始
    扫整行，要求该行 ≥80% 是白（>240）。但 ``sidebar_ratio`` 可能是**没测出来
    的默认值** 0.22——``calibrate_layout()`` 的「搜索」OCR 锚点失败后会静默回落
    到默认比例，而同一份布局文件里 ``send_button_ratio`` 却是实测值，很容易
    让人以为整份配置都是可信的。

    本机实测真值 ≈0.384：多扫进去的 274px 会话列表底色是 ``(238,238,240)``，
    不满足 >240，把白度从 **0.988 压到 0.782**，正好卡在 0.80 阈值之下，
    探测**必然失败**——日志里刷屏的「输入框定位失败」就是这么来的。

    输入框永远在聊天区（右侧），所以直接从右半侧起扫即可，彻底不依赖侧栏校准。
    """
    render_w = int(getattr(gui, "render_w", 0) or 0)
    render_h = int(getattr(gui, "render_h", 0) or 0)
    if render_w <= 0 or render_h <= 0:
        return None
    origin_x = int(getattr(gui, "origin_x", 0) or 0)
    origin_y = int(getattr(gui, "origin_y", 0) or 0)
    # 探测行起点：至少半窗宽，绝不落进会话列表。
    pane_left = max(int(getattr(gui, "right_pane_left", 0) or 0),
                    int(render_w * 0.5))
    sx = origin_x + (pane_left + render_w) // 2

    for probe_off in (150, 120, 200, 250, 350, 100, 450):
        probe_y = render_h - probe_off
        if probe_y <= int(render_h * 0.50):
            continue
        sy = origin_y + probe_y
        row = gui._grab_screen((origin_x + pane_left, sy,
                                origin_x + render_w, sy + 1))
        px = row.load()
        width = row.size[0]
        if width <= 0:
            continue
        white = sum(1 for x in range(0, width, 2) if sum(px[x, 0]) / 3 > 240)
        if white / max(1, (width + 1) // 2) < 0.8:
            continue
        scan_top = origin_y + int(render_h * 0.50)
        col = gui._grab_screen((sx, scan_top, sx + 1, sy + 1))
        pc = col.load()
        dy = sy - scan_top
        y0 = dy
        while y0 > 0 and sum(pc[0, y0]) / 3 > 240:
            y0 -= 1
        y0 += 1
        y1 = dy
        while y1 < col.size[1] - 1 and sum(pc[0, y1]) / 3 > 240:
            y1 += 1
        g = y0 - 1
        while g >= 0 and sum(pc[0, g]) / 3 <= 240:
            g -= 1
        divider_h = (y0 - 1) - g
        y0_abs = scan_top + y0 - origin_y
        y1_abs = scan_top + y1 - origin_y
        if (1 <= divider_h <= 4
                and y1_abs - y0_abs >= 150
                and y0_abs >= int(render_h * 0.45)
                and y1_abs >= int(render_h * 0.85)):
            return (pane_left, y0_abs, render_w, y1_abs)
    return None


# ---------------------------------------------------------------------------
# 恢复微信主窗可见性
# ---------------------------------------------------------------------------
#
# 为什么需要：窗口被缩到托盘时（``WS_VISIBLE`` 被清掉）``GetWindowRect`` 仍然
# 返回完全正确的矩形，但 ``ImageGrab.grab`` 抓到的是**别的程序的画面**——所有
# 基于像素的判断（输入框探测、会话定位）会一起失效。
#
# 顺带说明这里的私有 user32 句柄：``ctypes.windll.user32`` 是**进程内共享单例**，
# 给它设 ``argtypes``/``restype`` 会连带改掉 wechatauto 自己的调用签名（它用的是
# 同一个对象，而且它显式设过 ``SendMessageW.argtypes``）。单独
# ``WinDLL("user32")`` 拿一份独立句柄，就能放心声明签名。

#: ``ShowWindow`` 的显示状态常量。
_SW_SHOW = 5
_SW_RESTORE = 9

#: ``SetWindowPos`` 的标志位：不动位置、不改大小，只把窗口显示出来。
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040

#: 从托盘恢复窗口最多等多久（秒）。0.5 秒太短——实测微信从托盘回来常要 1 秒以上。
_RESTORE_WINDOW_TIMEOUT = 3.0

#: 私有 user32 句柄（惰性创建）。
_USER32 = None


def _user32():
    """惰性创建带显式签名的私有 user32 句柄（与 wechatauto 互不影响）。"""
    global _USER32
    if _USER32 is None:
        lib = ctypes.WinDLL("user32", use_last_error=True)
        lib.IsWindowVisible.argtypes = [wintypes.HWND]
        lib.IsWindowVisible.restype = wintypes.BOOL
        lib.IsWindow.argtypes = [wintypes.HWND]
        lib.IsWindow.restype = wintypes.BOOL
        lib.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        lib.ShowWindow.restype = wintypes.BOOL
        lib.SetForegroundWindow.argtypes = [wintypes.HWND]
        lib.SetForegroundWindow.restype = wintypes.BOOL
        lib.GetForegroundWindow.argtypes = []
        lib.GetForegroundWindow.restype = wintypes.HWND
        lib.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        lib.GetAncestor.restype = wintypes.HWND
        lib.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        lib.GetWindowThreadProcessId.restype = wintypes.DWORD
        lib.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        lib.SetWindowPos.restype = wintypes.BOOL
        # 句柄是 64 位的：不声明 restype 会被截断成 int32，找到的窗口也用不了。
        lib.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        lib.FindWindowW.restype = wintypes.HWND
        _USER32 = lib
    return _USER32


def _force_show_window(hwnd: int) -> None:
    """把窗口从托盘 / 最小化状态**真正**显示出来。

    只调 ``ShowWindow(SW_SHOW)`` 时，托盘里的微信常常只改了状态位、画面并没有
    回来（``IsWindowVisible`` 仍为假）。再补一次 ``SW_RESTORE`` 和带
    ``SWP_SHOWWINDOW`` 的 ``SetWindowPos`` 才稳。
    """
    u32 = _user32()
    handle = wintypes.HWND(hwnd)
    try:
        u32.ShowWindow(handle, _SW_SHOW)
        u32.ShowWindow(handle, _SW_RESTORE)
        u32.SetWindowPos(
            handle,
            wintypes.HWND(0),
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW,
        )
        u32.SetForegroundWindow(handle)
    except Exception as exc:  # noqa: BLE001 - 恢复失败由调用方按「仍不可见」处理
        logger.debug(f"恢复窗口显示失败: {exc}")


def _wechat_main_hwnd(gui) -> int:
    """取微信主窗口句柄；缓存句柄失效时按标题重新找一个。

    微信重启 / 重新登录后旧句柄会失效，而 ``gui.main_hwnd`` 是连接时缓存的，
    拿着失效句柄去 ``ShowWindow`` 什么也不会发生，只能判成「窗口不可见」。
    """
    u32 = _user32()
    hwnd = int(getattr(gui, "main_hwnd", 0) or 0)
    if hwnd and u32.IsWindow(wintypes.HWND(hwnd)):
        return hwnd
    found = int(u32.FindWindowW(None, "微信") or 0)
    if found:
        try:
            gui.main_hwnd = found  # 回写，后续调用不必再找
        except Exception:  # noqa: BLE001 - 属性只读时忽略
            pass
        logger.debug(f"微信主窗口句柄已刷新: {hwnd} -> {found}")
        return found
    return hwnd

def _ensure_wechat_visible(gui) -> bool:
    """确认微信主窗**真的可见**；不可见就恢复显示并置前。

    为什么必须先做这一步：窗口被缩到托盘时（``WS_VISIBLE`` 被清掉）
    ``GetWindowRect`` **仍然返回完全正确的矩形**，但 ``ImageGrab.grab`` 抓到的
    是**别的程序的画面**——所有基于像素的判断（输入框探测、会话定位）会一起
    失效，表现为日志里刷屏的「输入框定位失败」+「无法打开会话」。

    实测过：按微信窗口矩形抓屏，抓到的是 WorkBuddy 自己的窗口。

    返回值是**「可以继续发送吗」**而不是「窗口可见吗」：拿不到句柄（判断不了）
    时返回 ``True``——判断不了就不阻断，别把没问题的发送拦下来；只有**确认
    不可见且恢复失败**才返回 ``False``。
    """
    try:
        hwnd = _wechat_main_hwnd(gui)
        if not hwnd:
            return True
        u32 = _user32()
        if u32.IsWindowVisible(wintypes.HWND(hwnd)):
            return True
        logger.warning("微信主窗当前不可见（可能在托盘里），正在恢复显示…")
        # 从托盘回来不是瞬间的事：轮询到超时为止，别 0.5 秒就判死刑——
        # 那样只会把一次本来能发出去的附件直接放弃掉。
        deadline = time.monotonic() + _RESTORE_WINDOW_TIMEOUT
        while True:
            _force_show_window(hwnd)
            if u32.IsWindowVisible(wintypes.HWND(hwnd)):
                logger.info("微信主窗已恢复显示")
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        logger.error("微信主窗仍不可见，无法进行依赖画面/点击的发送")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"恢复微信主窗显示失败（忽略，按可见继续）: {exc}")
        return True


def _ensure_wechat_foreground(gui, timeout: float = 1.5) -> bool:
    """确认微信主窗是实际前台窗口，避免全局键盘落到其他程序。"""
    try:
        hwnd = _wechat_main_hwnd(gui)
        if not hwnd:
            logger.error("无法取得微信主窗口句柄，拒绝执行键盘发送")
            return False
        u32 = _user32()
        handle = wintypes.HWND(hwnd)
        if not u32.IsWindowVisible(handle):
            logger.warning("微信主窗口不可见，拒绝执行键盘发送")
            return False
        deadline = time.monotonic() + max(0.1, timeout)
        while True:
            foreground = int(u32.GetForegroundWindow() or 0)
            if _window_process_is_foreground(hwnd):
                logger.info(f"微信进程窗口已确认在前台 main={hwnd} foreground={foreground}")
                return True
            _force_show_window(hwnd)
            if time.monotonic() >= deadline:
                logger.error(
                    f"微信窗口无法置前，拒绝发送 hwnd={hwnd} foreground={foreground}"
                )
                return False
            time.sleep(0.05)
    except Exception as exc:
        logger.error(f"确认微信前台窗口失败，拒绝发送: {exc}")
        return False


def _window_process_is_foreground(hwnd: int) -> bool:
    """前台窗可以是微信主窗的子窗；按所属进程验证。"""
    if not hwnd:
        return False
    u32 = _user32()
    foreground = int(u32.GetForegroundWindow() or 0)
    if not foreground:
        return False
    foreground_root = int(
        u32.GetAncestor(wintypes.HWND(foreground), 2) or foreground
    )
    if foreground_root == int(hwnd):
        return True
    foreground_pid = wintypes.DWORD()
    window_pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(wintypes.HWND(foreground), ctypes.byref(foreground_pid))
    u32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(window_pid))
    return bool(foreground_pid.value and foreground_pid.value == window_pid.value)


def _install_wechatauto_uia_compat() -> None:
    """Keep UIA usable when Windows blocks third-party module enumeration.

    The packaged wechatauto driver filters visible windows by inspecting
    ``Weixin.dll``.  Some desktop sessions deny that module scan even though
    UI Automation itself works, which makes a logged-in WeChat look absent.
    The fallback below only enumerates visible windows owned by Weixin.exe and
    never clicks, scans, or otherwise handles a login prompt.
    """
    _install_wechatauto_screenshot_compat()
    _install_wechatauto_input_box_guard()
    _install_wechatauto_ocr_compat()
    _install_wechatauto_name_match_compat()

    try:
        from wechatauto.uia_driver import WeChatUIA
    except Exception as e:
        logger.debug(f"加载 wechatauto UIA 兼容层失败: {e}")
        return

    if getattr(WeChatUIA, "_wechatbot_safe_hwnds", False):
        return

    try:
        import uiautomation as auto

        def paste_into_without_setfocus(self, ctrl, text: str, clear: bool = True) -> None:
            started = time.monotonic()
            try:
                clicked = self._click_ctrl(ctrl)
            except Exception as exc:
                raise RuntimeError(f"send_uncertain: 输入框点击异常: {exc}") from exc
            if not clicked:
                raise RuntimeError("send_uncertain: 鼠标点击微信输入框未确认成功")
            hwnd = int(getattr(self._win, "NativeWindowHandle", 0) or 0)
            if not _window_process_is_foreground(hwnd):
                foreground = int(_user32().GetForegroundWindow() or 0)
                raise RuntimeError(
                    f"鼠标点击后微信不在前台，拒绝发送按键 foreground={foreground}"
                )
            logger.info(
                f"UIA 输入框已用鼠标聚焦 [{threading.get_ident()}] "
                f"elapsed={time.monotonic() - started:.2f}s"
            )
            try:
                if clear:
                    auto.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)
                self._clip_set(text)
                auto.SendKeys("{Ctrl}v", waitTime=0.05)
            except Exception as exc:
                # 已点击输入框，后续状态不可判定；禁止回退重发。
                raise RuntimeError(f"send_uncertain: 粘贴阶段异常: {exc}") from exc
            logger.info(
                f"UIA 全局键盘粘贴完成 elapsed={time.monotonic() - started:.2f}s"
            )

        WeChatUIA._paste_into = paste_into_without_setfocus
        def send_text_without_setfocus(self, text: str) -> bool:
            """输入并回车全程绕开 Control.SendKeys/Element.SetFocus。"""
            if not self.ensure_window():
                return False
            ctrl = self._chat_input()
            if ctrl is None:
                return False
            self._paste_into(ctrl, text, clear=True)
            time.sleep(0.2)
            if not _window_process_is_foreground(
                int(getattr(self._win, "NativeWindowHandle", 0) or 0)
            ):
                raise RuntimeError("send_uncertain: 微信在回车前失去前台")
            try:
                auto.SendKeys("{Enter}", waitTime=0.05)
            except Exception as exc:
                # 粘贴已经发生，回车结果未知；禁止外层回退重发。
                raise RuntimeError(f"send_uncertain: 回车发送异常: {exc}") from exc
            logger.info("UIA 全局键盘回车完成")
            return True

        WeChatUIA.send_text = send_text_without_setfocus
        logger.info("已启用免 Element.SetFocus 的输入方式（鼠标点击 + 全局键盘）")
    except Exception as exc:
        logger.warning(f"启用免 SetFocus 输入方式失败，保留原 UIA 输入: {exc}")

    original = WeChatUIA._wechat_hwnds

    def safe_process_modules(pid: int):
        """Yield module tuples through PSAPI when Toolhelp is restricted."""
        try:
            import win32api
            import win32con
            import win32process

            handle = win32api.OpenProcess(
                win32con.PROCESS_QUERY_LIMITED_INFORMATION
                | win32con.PROCESS_VM_READ,
                False,
                pid,
            )
        except Exception:
            return

        if not handle:
            return

        try:
            modules = win32process.EnumProcessModulesEx(handle, 0x03)
            for module in modules:
                try:
                    path = win32process.GetModuleFileNameEx(handle, module)
                    yield (
                        int(module),
                        0,
                        os.path.basename(path),
                        path,
                    )
                except Exception:
                    continue
        finally:
            try:
                win32api.CloseHandle(handle)
            except Exception:
                pass

    def safe_wechat_hwnds(self):
        try:
            handles = original(self)
        except Exception:
            handles = []
        if handles:
            return handles

        try:
            import psutil
            import win32gui
            import win32process

            weixin_pids = {
                proc.pid
                for proc in psutil.process_iter(["name"])
                if (proc.info.get("name") or "").lower() == "weixin.exe"
            }
            if not weixin_pids:
                return []

            candidates = []

            def collect(hwnd, _):
                try:
                    if not win32gui.IsWindowVisible(hwnd):
                        return True
                    title = win32gui.GetWindowText(hwnd) or ""
                    if not any(hint in title for hint in ("微信", "Weixin")):
                        return True
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    if pid not in weixin_pids:
                        return True
                    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                    area = max(0, right - left) * max(0, bottom - top)
                    candidates.append((area, hwnd))
                except Exception:
                    pass
                return True

            win32gui.EnumWindows(collect, None)
            candidates.sort(reverse=True)
            return [hwnd for _, hwnd in candidates]
        except Exception as e:
            logger.debug(f"兼容层枚举微信窗口失败: {e}")
            return []

    WeChatUIA._wechat_hwnds = safe_wechat_hwnds
    WeChatUIA._process_modules = staticmethod(safe_process_modules)
    WeChatUIA._wechatbot_safe_hwnds = True
    # The bot never performs login.  This also protects older library paths
    # that would otherwise click a login button when a login window appears.
    WeChatUIA._auto_login = lambda self: False


class ConnectionStatus(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    ERROR = "error"


@dataclass
class WeChatMessage:
    """微信消息"""
    id: str                     # 消息ID
    sender: str                 # 发送者显示名
    sender_name: str            # 发送者昵称
    room_id: str                # 群聊名称（用作唯一标识）
    room_name: str              # 群聊名称
    content: str                # 消息内容
    type: int                   # 消息类型（1=文本）
    timestamp: float            # 时间戳
    is_group: bool              # 是否群消息
    is_at_me: bool              # 是否@我
    message_type: str = "text"
    is_private: bool = False    # 是否私聊消息
    is_target_group: bool = True  # 群消息是否属于配置里要回应的群
    is_poke_me: bool = False    # 是否有人拍一拍/戳一戳机器人
    is_self: bool = False       # 是否机器人自己发出的消息
    poke_sender: str = ""       # 拍一拍发起人的显示名
    is_image_request: bool = False  # 是否要求机器人联网找图片
    voice_path: str = ""        # 已提取到本地的语音文件（供 ASR 使用）
    # lingyu 新增：已提取到本地的图片文件（供视觉模型识别）。
    image_path: str = ""
    file_token: str = ""    # 普通文件的短期按需下载凭证
    file_name: str = ""     # 普通文件名（不触发下载）
    file_size: int = 0         # 普通文件大小（仅元数据，不触发下载）
    voice_url: str = ""         # 远端语音附件地址（QQ）
    voice_mime: str = ""        # 语音附件 MIME
    voice_filename: str = ""    # 远端语音附件文件名
    # lingyu 为「引用/回复消息」检测新增：被引用者显示名，非引用消息为空。
    reply_to_name: str = ""


def _control_bounds(control) -> tuple[int, int, int, int] | None:
    """返回可见控件的屏幕矩形；控件不可见或尺寸异常时返回 None。"""
    try:
        if bool(getattr(control, "IsOffscreen", False)):
            return None
        rect = control.BoundingRectangle
        left, top = int(rect.left), int(rect.top)
        right, bottom = int(rect.right), int(rect.bottom)
    except Exception:
        return None

    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return None
    return left, top, right, bottom


def _iter_uia_controls(root, max_depth: int = 40, max_nodes: int = 5000):
    """遍历 UIA 控件树，带深度和节点数限制。"""
    if root is None:
        return

    stack = [(root, 0)]
    visited = 0
    while stack and visited < max_nodes:
        control, depth = stack.pop()
        visited += 1
        yield control
        if depth >= max_depth:
            continue
        try:
            children = control.GetChildren()
        except Exception:
            continue
        for child in reversed(children):
            stack.append((child, depth + 1))


def _find_uia_controls(root, predicate, max_depth: int = 40) -> list:
    """返回控件树中所有满足条件的控件。"""
    return [
        control
        for control in _iter_uia_controls(root, max_depth=max_depth)
        if predicate(control)
    ]


class WeChatBridge:
    """微信桥接器：通过 UI Automation 监听群消息、发送回复"""

    SEND_TIMEOUT_SECONDS = 5.0           # 单次发送最多等待 5 秒（避免频繁超时）
    SEND_MIN_INTERVAL_SECONDS = 0.5      # 两条外发消息之间的最小间隔（0.5秒足够快）
    SEND_BACKOFF_BASE_SECONDS = 0.3      # 发送异常后的短冷却（更快恢复）
    SEND_BACKOFF_MAX_SECONDS = 2.0       # 冷却最长 2 秒（减少等待）
    SEND_ITEM_TTL_SECONDS = 60.0         # 排队太久没发出去的回复直接丢弃
    # 附件发送后回查数据库确认的等待上限。微信落库是异步的，大附件更慢，
    # 但也不能无限等——超时就判定为「微信没收下」，让上层能看见失败。
    FILE_CONFIRM_TIMEOUT_SECONDS = 10.0
    #: 附件发送的最大尝试次数。**只对「微信明确拒绝」重试**——那种情况说明
    #: 附件压根没粘上去（典型是输入框定位失败），重发不会重复。若只是数据库
    #: 没确认（可能落库慢），一律不重试，避免同一附件发两遍。
    FILE_SEND_ATTEMPTS = 2
    #: 附件「已粘进输入框、但回车没被微信接受」时，补按回车的次数与间隔（秒）。
    #: 微信粘贴大文件后要先把**原始文件**拷进自己的视频目录并生成卡片，这期间
    #: 按下的回车会被丢掉。实测那条 101.6 MB 的视频：原始文件 10:26:45 就已经
    #: 进了微信的 `msg/video/2026-10/<hash>_raw.mp4`（说明**粘贴是成功的**），
    #: 但数据库里直到 12:33 人工点「发送」才出现消息行——中间那两个小时里，
    #: 附件就静静躺在输入框里（用户截图可见）。
    #: **补按回车是安全的**：草稿还在就把它发出去；输入框已空则回车什么也不做，
    #: 不会重复发送。
    FILE_SEND_ENTER_NUDGES = 2
    FILE_SEND_ENTER_NUDGE_INTERVAL = 3.0
    #: 附件体积的**告警**阈值（MB），**只写日志、不拦截发送**。
    #: 微信的单文件上限**随会话类型变化**：自聊 / 文件传输助手最宽松（高速传输
    #: 可达 10 GB），普通聊天较严（旧版 100 MB）。所以这里只提醒一句，不替微信
    #: 做决定——拦掉一个本来发得出去的文件，比白试一轮更糟。
    #: 设 0 表示不打这条告警。
    FILE_SEND_SIZE_WARN_MB = 100
    #: 视为「附件已落地」的消息类型（对应 wechatauto 的 MSG_TYPE_NAMES）。
    #: 图片=3、视频=43、文件/链接/卡片=49。视频消息正文里没有文件名，
    #: 只能像图片一样靠「类型 + 时序」判断。
    ATTACHMENT_MSG_TYPES = ("图片", "视频", "文件/链接/卡片")
    #: UIA 监听对「文件/链接/卡片」只给这个占位符（带方括号），卡片正文
    #: （含 ``<url>``）只落在数据库的 ``StrContent`` 里，收到它时要回查一次。
    CARD_CONTENT_PLACEHOLDER = "[文件/链接/卡片]"
    #: 回查原文时最多往回翻多少条（刚到的消息可能还没写进最近一批）。
    RAW_LOOKUP_LIMIT = 20
    #: 回查不到时的短暂等待（秒）：监听可能略早于落库，等一下再试一次。
    RAW_LOOKUP_RETRY_DELAY = 0.15
    MESSAGE_DEDUPE_WINDOW_SECONDS = 60.0 # 去重窗口60秒（避免重复但不过长）
    #: 启动时把各会话的监听水位顶到「库里最新一条」。
    #:
    #: 底层 ``wechatauto.db.Listener`` 只推送「水位之后」的消息，而水位会持久化到
    #: ``<db.workdir>/listener_watermark.json``。它的基线化只在会话**不在**字典里时
    #: 发生，文件里一旦写进 0 或旧值，之后每次启动都会从那个点重放：机器人停了一晚，
    #: 第二天启动就把这一晚的群聊全部当成新消息喂进来（实测一个活跃群 2 分钟灌进
    #: 10759 条，引擎照着历史里的 @ 逐条回复、还去下载几小时前的链接）。
    #: 这里在注册监听之前主动抬高，从源头掐掉重放。
    SEED_WATERMARK_ON_START = True
    #: 消息的「创建时间」比监听启动早多少秒以内仍算新消息。留出注册监听与首次
    #: 轮询之间的空档，以及本机时钟与消息时间的轻微偏差。
    STARTUP_GRACE_SECONDS = 10.0
    # 机器人昵称缓存的有效期：微信里改了昵称后不必重启程序——一旦遇到「有 @ 但
    # 没匹配上」的消息，就按这个间隔重读一次昵称（避免每条群消息都去查库）。
    IDENTITY_REFRESH_SECONDS = 60.0
    # 无名群兜底名里最多拼几个成员昵称（微信界面上也是截断显示的，拼太多反而对不上）。
    ROOM_NAME_MEMBER_LIMIT = 3
    #: 「语音转文字」鼠标回退的总时间预算（秒）。微信转写一般几秒内完成，
    #: 留余量给慢会话/慢机器；超时按失败处理，优雅退化回现状。
    VOICE_UI_FALLBACK_TIMEOUT = 45.0
    #: 点击「语音转文字」后等待转写结果回写气泡的上限（秒）。
    VOICE_UI_RESULT_TIMEOUT = 15.0
    #: 等待转写结果期间的轮询间隔（秒）。
    VOICE_UI_POLL_INTERVAL = 0.8
    #: 滚动消息列表后等待列表稳定再读取 UIA 的间隔（秒）。
    VOICE_UI_SCROLL_SETTLE = 0.5

    # 语音气泡的 UIA Name：转写前形如 ``语音4"秒未播放``；点「语音转文字」后
    # 微信 4.x 会把转写结果追加在时长后面（如 ``语音4"秒就先来一个年终总结…``）。
    _VOICE_NAME_RE = re.compile(r'^语音\s*([\d.]+)\s*["″＂]秒')
    # 消息库 <voicemsg> 里的 voicelength（毫秒），用于和 UI 气泡时长匹配。
    _VOICE_LENGTH_RE = re.compile(r'voicelength="(\d+)"')

    # 这些账号的消息不参与私聊自动回复（公众号/系统号/文件传输助手等）
    IGNORED_PRIVATE_ACCOUNTS = {
        "filehelper",
        "newsapp",
        "fmessage",
        "floatbottle",
        "medianote",
        "notifymessage",
        "qqmail",
        "tmessage",
        "weixin",
        "mphelper",
        "weixinnotify",
    }

    def __init__(
        self,
        target_groups: list[str],
        on_message: Callable[[WeChatMessage], Awaitable[None]] | None = None,
        reply_delay: float = 0.0,
        backend: str = "auto",
        listen_private: bool = True,
    ):
        self.target_groups = target_groups
        self.on_message = on_message
        self.reply_delay = reply_delay
        self.backend = backend
        self.listen_private = bool(listen_private)
        self._wx = None
        self._backend = ""
        self._status = ConnectionStatus.DISCONNECTED
        self._running = False
        self._poll_thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._room_names_by_id: dict[str, str] = {}
        self._listen_keys_by_group: dict[str, str] = {}
        self._registered_listen_keys_by_group: dict[str, str] = {}
        self._bot_names: set[str] = set()
        self._self_wxid = ""
        # 上次读取机器人昵称的时间（monotonic），用于「改昵称免重启」的刷新节流。
        self._identity_loaded_at = 0.0
        self._chat_names: dict[str, str] = {}
        # 已经就「这个群没有群名称」提醒过的群，避免每次消息都刷同一条警告。
        self._nameless_rooms_warned: set[str] = set()
        self._target_group_ids: set[str] = set()
        self._listen_all_active = False
        self._uia_available = False
        # 发送隔离：所有外发消息由单独线程串行处理，
        # 微信界面卡住时只会丢弃本次发送，不会拖垮整个机器人
        self._send_queue: queue.Queue = queue.Queue(maxsize=8)
        self._sender_thread: threading.Thread | None = None
        self._sender_busy = threading.Event()
        self._sender_busy_since = 0.0
        self._accepting_sends = True
        self._send_gate: asyncio.Lock | None = None
        self._last_send_at = 0.0
        self._send_backoff_until = 0.0
        self._send_failures = 0
        self._recent_sent: dict[tuple[str, str], float] = {}
        # 已进入 UI 操作阶段的短期出站指纹。即使发送确认超时，监听回显也应视为自己发出。
        self._recent_outbound: dict[tuple[str, str], float] = {}
        self._pending_outbound: dict[tuple[str, str], float] = {}
        self._outbound_events: dict[tuple[str, str], threading.Event] = {}
        self._outbound_lock = threading.Lock()
        self._send_inflight: dict[tuple[str, str], float] = {}
        self._send_inflight_lock = threading.Lock()
        self._seen_message_ids: dict[str, float] = {}
        self._window_process_ids: set[int] = set()
        # 「新消息」的判定基准：早于这个时刻创建的都算停机期间的历史。
        self._listen_started_at = 0.0
        # 已跳过多少条历史消息（只用于汇总日志，不参与业务判断）。
        self._history_skipped = 0
        self._file_attachments: dict[str, dict[str, object]] = {}
        self._file_attachments_lock = threading.Lock()
        self._file_attachment_ttl = 3600.0

    @property
    def status(self) -> ConnectionStatus:
        return self._status

    @property
    def is_connected(self) -> bool:
        return self._status == ConnectionStatus.CONNECTED

    async def connect(self) -> bool:
        """连接用户已经手动登录的微信窗口。"""
        try:
            self._status = ConnectionStatus.CONNECTING
            logger.info("正在通过 UI Automation 连接微信...")

            try:
                self._backend = self._resolve_backend()
            except RuntimeError as e:
                logger.error(str(e))
                self._status = ConnectionStatus.ERROR
                return False

            # WeChat() 是同步阻塞调用，在线程池中执行避免阻塞 asyncio
            loop = asyncio.get_event_loop()
            if self._backend == "wechatauto":
                _install_wechatauto_uia_compat()
                from wechatauto import WeChat

                self._wx = await loop.run_in_executor(
                    None,
                    lambda: WeChat(start_listener=False),
                )
            elif self._backend == "wxauto4":
                from wxauto4 import WeChat, WxParam

                WxParam.TELEMETRY_ENABLED = False
                self._wx = await loop.run_in_executor(
                    None,
                    lambda: WeChat(
                        ads=False,
                        resize=False,
                        start_listener=False,
                    ),
                )
            else:
                from wxauto import WeChat

                self._wx = await loop.run_in_executor(None, WeChat)

            self._load_bot_identity()
            if self._backend == "wechatauto":
                try:
                    uia_ready = await asyncio.wait_for(
                        loop.run_in_executor(
                            None,
                            self.prepare_uia,
                        ),
                        timeout=10.0,
                    )
                except asyncio.TimeoutError:
                    uia_ready = False
                    logger.warning(
                        "微信 UIA 初始化超过 10 秒，切换到 OCR 兼容模式"
                    )
                if not uia_ready and not self.has_usable_gui():
                    logger.error(
                        "微信聊天主窗口不可用，"
                        "请确认已手动登录微信且窗口可见"
                    )
                    self._status = ConnectionStatus.ERROR
                    return False
                if not uia_ready:
                    logger.warning(
                        "微信 UIA 树不可用，已启用 OCR 兼容模式；"
                        "仍会监听并回复消息"
                    )
            self._window_process_ids = _visible_window_process_ids(
                self._window_executable_names()
            )
            self._accepting_sends = True
            self._status = ConnectionStatus.CONNECTED
            logger.info(f"微信连接成功（{self._backend}）")
            return True

        except Exception as e:
            error_msg = str(e)
            if "SetWindowPos" in error_msg or "窗口" in error_msg or "1400" in error_msg:
                logger.error(
                    "微信连接失败: 找不到可用聊天窗口。"
                    "请由用户手动登录微信并保持窗口可见"
                )
            else:
                logger.error(f"微信连接失败: {e}")
            self._status = ConnectionStatus.ERROR
            return False

    def _window_executable_names(self) -> set[str]:
        if self._backend in {"wechatauto", "wxauto4"}:
            return {"weixin.exe"}
        return {"wechat.exe"}

    def has_usable_uia(self) -> bool:
        """Return True when the chat window exposes a usable UIA tree."""
        if not self._uia_available:
            return False
        gui = getattr(self._wx, "_gui", None)
        if gui is None:
            return False
        try:
            uia = gui._get_uia()
            return bool(uia is not None and uia.is_materialized())
        except Exception as e:
            logger.debug(f"检测微信 UIA 可用性失败: {e}")
            return False

    def has_usable_gui(self) -> bool:
        """Return True when the GUI bridge has a live, visible window."""
        gui = getattr(self._wx, "_gui", None)
        if gui is None:
            return False
        try:
            hwnd = int(
                getattr(gui, "main_hwnd", 0)
                or getattr(gui, "_hwnd", 0)
                or getattr(gui, "render_hwnd", 0)
                or 0
            )
            if not hwnd:
                return False
            user32 = ctypes.windll.user32
            if not user32.IsWindow(hwnd):
                return False
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                time.sleep(0.4)
            if not user32.IsWindowVisible(hwnd):
                user32.ShowWindow(hwnd, 5)  # SW_SHOW
                time.sleep(0.2)
            return bool(
                user32.IsWindowVisible(hwnd)
                and not user32.IsIconic(hwnd)
            )
        except Exception as e:
            logger.debug(f"检测微信 GUI 可用性失败: {e}")
            return False

    def prepare_uia(self) -> bool:
        """Initialize the UIA tree of a window that the user already logged in."""
        self._uia_available = False
        gui = getattr(self._wx, "_gui", None)
        if gui is None:
            return False
        try:
            uia = gui._get_uia(refresh=True)
            if uia is None:
                return False
            if not uia._wechat_hwnds():
                return False
            if not uia.is_materialized():
                uia.ensure_materialized(
                    timeout=8,
                    force=True,
                )
            main = uia._find_main()
            if main is None:
                return False
            uia._win = main
            uia._activate(main)
            self._uia_available = True
            return True
        except Exception as e:
            logger.debug(f"预初始化微信 UIA 失败: {e}")
            return False

    def window_process_changed(self) -> bool:
        """Detect a WeChat client restart while the bot still holds old UIA objects."""
        if self._status != ConnectionStatus.CONNECTED:
            return False

        current = _visible_window_process_ids(self._window_executable_names())
        if not current:
            return False

        if self._window_process_ids and not (
            current & self._window_process_ids
        ):
            logger.warning(
                "检测到微信主窗口进程已变化: "
                f"{sorted(self._window_process_ids)} -> {sorted(current)}"
            )
            return True

        if not self._window_process_ids:
            self._window_process_ids = current
        return False

    def is_sender_stuck(self, timeout: float = 20.0) -> bool:
        """Return True when a UIA send has not returned for too long."""
        if not self._sender_busy.is_set() or self._sender_busy_since <= 0:
            return False
        return time.monotonic() - self._sender_busy_since >= timeout

    def abandon_stuck_sender(self) -> bool:
        """Detach the current sender thread and reset its global UIA lock.

        A blocked UIA call cannot be cancelled in-process.  Giving the new
        connection a fresh queue/event/lock lets the bot recover instead of
        waiting forever behind the old WeChat window.
        """
        if not self._sender_busy.is_set():
            return False

        old_sender = self._sender_thread
        self._send_queue = queue.Queue(maxsize=8)
        self._sender_thread = None
        self._sender_busy = threading.Event()
        self._sender_busy_since = 0.0
        with self._send_inflight_lock:
            self._send_inflight.clear()

        try:
            from wechatauto.utils.lock import LockManager

            # The old sender may still hold this object forever.  New UIA
            # work must not wait behind that stale lock.
            LockManager.process_lock = multiprocessing.Lock()
            LockManager.thread_lock = threading.RLock()
        except Exception as e:
            logger.debug(f"重置微信自动化锁失败: {e}")

        logger.warning(
            "已隔离卡死的微信发送线程"
            + (f" ({old_sender.name})" if old_sender else "")
        )
        return True

    async def recover_connection(self) -> bool:
        """Reconnect after WeChat restarts or a UIA send thread gets stuck."""
        self.abandon_stuck_sender()

        try:
            await asyncio.wait_for(self.disconnect(), timeout=18)
        except asyncio.TimeoutError:
            logger.warning("自动恢复时断开旧微信连接超时，继续尝试重连")
        except Exception as e:
            logger.warning(f"自动恢复时断开旧微信连接失败: {e}")

        if not await self.connect():
            return False

        self._send_failures = 0
        self._send_backoff_until = 0.0
        self.start_listening(asyncio.get_running_loop())
        return (
            self._status == ConnectionStatus.CONNECTED
            and self._running
        )

    def _resolve_backend(self) -> str:
        """根据微信进程和显式配置选择自动化后端。"""
        requested = self.backend.lower().strip()
        aliases = {
            "wechatauto": "wechatauto",
            "wechatauto-replica": "wechatauto",
            "weixin4": "wechatauto",
            "wxauto4": "wxauto4",
            "weixin": "wechatauto",
            "4": "wechatauto",
            "wxauto": "wxauto",
            "wechat": "wxauto",
            "3.9": "wxauto",
        }

        processes = _running_process_names()

        if requested != "auto":
            backend = aliases.get(requested, requested)
            if backend not in {"wxauto", "wxauto4", "wechatauto"}:
                raise RuntimeError(f"不支持的微信后端: {self.backend}")
        elif "weixin.exe" in processes:
            backend = (
                "wechatauto"
                if importlib.util.find_spec("wechatauto") is not None
                else "wxauto4"
            )
        elif "wechat.exe" in processes:
            backend = "wxauto"
        else:
            raise RuntimeError(
                "未检测到微信进程，请由用户先打开并登录微信桌面客户端"
            )

        module_name = backend
        if importlib.util.find_spec(module_name) is None:
            packages = {
                "wechatauto": "wechatauto-replica",
                "wxauto4": "wxauto4",
                "wxauto": "wxauto",
            }
            package = packages[backend]
            raise RuntimeError(f"{package} 未安装，请重新运行本地部署安装命令")

        logger.info(f"自动选择微信自动化后端: {backend}")
        return backend

    def _load_bot_identity(self) -> None:
        """记录当前微信昵称，用于识别群消息中的 @机器人。

        读不到任何名字时**保留上一次的结果**：宁可继续用旧昵称，也好过把 @ 识别
        整个清空（清空后群里 @ 机器人就永远不会触发了）。
        """
        names: set[str] = set()
        wx = getattr(self, "_wx", None)
        nickname = getattr(wx, "nickname", None)
        if nickname:
            names.add(str(nickname).strip())

        try:
            info = wx._db.get_self_info()
            self_wxid = str(info.get("username") or "").strip()
            if self_wxid:
                self._self_wxid = self_wxid
            for key in ("nick_name", "remark", "username"):
                value = info.get(key)
                if value:
                    names.add(str(value).strip())
        except Exception:
            pass

        # 群里 @ 人显示的是成员在该群的名字，不一定等于账号昵称：昵称改过之后，
        # 别人（和群里成员列表）仍可能用老名字——也就是账号的微信号（contact.alias）
        # 来 @。只认昵称会漏掉这类 @，表现就是「别人艾特不回应」。
        alias = self._read_self_alias(wx, self._self_wxid)
        if alias:
            names.add(alias)

        self._identity_loaded_at = time.monotonic()
        collected = {name for name in names if name}
        if not collected:
            return
        if collected != self._bot_names:
            logger.info(f"已识别机器人微信昵称: {', '.join(sorted(collected))}")
        self._bot_names = collected

    def _read_self_alias(self, wx, self_wxid: str) -> str:
        """读取本账号的微信号（``contact.alias``）。

        群里 @ 人用的是成员在该群的显示名；账号改过昵称后，群里仍可能按老名字
        （= 微信号）@ 机器人。``get_self_info`` 不返回 alias，这里直接读联系人库；
        读不到就返回空串，不影响原有昵称判定。
        """
        if not self_wxid:
            return ""
        db = getattr(wx, "_db", None)
        opener = getattr(db, "_contact_conn", None)
        if opener is None:
            return ""
        conn = None
        try:
            conn = opener()
            if conn is None:
                return ""
            row = conn.execute(
                "SELECT alias FROM contact WHERE username=? LIMIT 1",
                (self_wxid,),
            ).fetchone()
            return str(row[0] or "").strip() if row else ""
        except Exception:
            return ""
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _refresh_bot_identity(self) -> bool:
        """按冷却时间重读机器人昵称；昵称发生变化时返回 ``True``。

        微信昵称只在连接时读过一次，用户改了昵称就得重启程序才能生效——这里让它在
        需要时自动跟上：``_is_at_me`` 遇到「消息里有 @ 但没匹配上任何已知昵称」时
        调用一次，改名后最慢在下一条 @ 消息上生效。
        """
        now = time.monotonic()
        if now - self._identity_loaded_at < self.IDENTITY_REFRESH_SECONDS:
            return False
        before = set(self._bot_names)
        try:
            self._load_bot_identity()
        except Exception as exc:  # 刷新失败不应影响原本的判定结果
            self._identity_loaded_at = now
            logger.debug(f"刷新机器人昵称失败: {exc}")
            return False
        return self._bot_names != before

    def start_listening(self, loop: asyncio.AbstractEventLoop) -> None:
        """启动消息监听（轮询模式）"""
        if not self._wx or self._status != ConnectionStatus.CONNECTED:
            logger.error("微信未连接，无法启动监听")
            return

        self._running = True
        self._loop = loop
        # 「新消息」从这一刻开始算：更早产生的都是停机期间的历史，不该被回复。
        self._listen_started_at = time.time()
        self._history_skipped = 0
        # 必须赶在注册监听之前抬高水位，否则底层一启动就会把积压整批推上来。
        self._seed_listener_watermark()
        self._room_names_by_id.clear()
        self._listen_keys_by_group.clear()
        self._registered_listen_keys_by_group.clear()
        self._chat_names.clear()
        self._target_group_ids.clear()
        self._listen_all_active = False

        # 先把配置里的群名解析成群 wxid，用于后续过滤非目标群消息
        resolved_groups: list[tuple[str, str]] = []
        for group in self.target_groups:
            group_id = group
            if self._backend == "wechatauto":
                group_id = self._resolve_wechatauto_group_id(group) or ""
                if not group_id:
                    logger.error(
                        f"未在微信数据库中群聊 [{group}]，已跳过注册，"
                        "避免误监听同名联系人"
                    )
                    continue
            self._room_names_by_id[group_id] = group
            self._listen_keys_by_group[group] = group_id
            self._target_group_ids.add(group_id)
            resolved_groups.append((group, group_id))

        self._registered_listen_keys_by_group.update(
            self._listen_keys_by_group
        )

        # wechatauto 支持全局监听：一次监听所有会话（含私聊与新群），
        # 因此私聊消息也能进入处理管线，不再只监听配置里的群。
        if self._backend == "wechatauto" and self.listen_private:
            try:
                self._wx.AddListenAll(
                    callback=self._handle_callback_message,
                )
                self._listen_all_active = True
                self._wx.StartListening()
                logger.info(
                    "消息监听已启动（全局监听：私聊 + 全部会话，"
                    f"仅对配置群聊回应 @/关键词）: "
                    f"{', '.join(group for group, _ in resolved_groups) or '无'}"
                )
                return
            except Exception as e:
                logger.error(f"启动全局消息监听失败，回退为按群监听: {e}")
                self._listen_all_active = False

        # 按群注册监听（非 wechatauto 后端，或全局监听不可用时）
        for group, listen_key in resolved_groups:
            try:
                if self._backend in {"wxauto4", "wechatauto"}:
                    self._wx.AddListenChat(
                        listen_key,
                        callback=self._handle_callback_message,
                    )
                else:
                    self._wx.AddListenChat(who=group)
                if listen_key == group:
                    logger.info(f"已注册监听群聊: {group}")
                else:
                    logger.info(f"已注册监听群聊: {group} ({listen_key})")
            except Exception as e:
                logger.warning(f"注册监听群聊失败 [{group}]: {e}")

        if self._backend in {"wxauto4", "wechatauto"}:
            try:
                self._wx.StartListening()
            except Exception as e:
                logger.error(f"启动 {self._backend} 消息监听失败: {e}")
                self._running = False
                return
            logger.info(f"消息监听已启动（{self._backend} 回调模式）")
            return

        # 启动轮询线程
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            daemon=True,
            name="wechat-poller",
        )
        self._poll_thread.start()
        logger.info("消息监听已启动（轮询模式）")

    # ------------------------------------------------------------ 历史消息隔离
    def _listener_watermark_path(self) -> str:
        """底层监听水位文件的路径（与 ``wechatauto.db.Listener`` 的约定一致）。"""
        db = getattr(self._wx, "_db", None)
        workdir = str(getattr(db, "workdir", "") or "")
        if not workdir:
            return ""
        return os.path.join(workdir, "listener_watermark.json")

    def _seed_listener_watermark(self) -> int:
        """把每个会话的监听水位抬到库里最新一条，返回被抬高的会话数。

        为什么不用「当前时间戳」当水位：``sort_seq`` 在 4.x 里恰好是毫秒时间戳，
        但那是实现细节，别的版本可能是自增序号——写成时间戳会**把之后所有消息
        全挡掉**。所以只取数据库里真实存在的 ``sort_seq``，且只在它比现有水位大
        时才抬高，任何情况下都不会让水位跑到库的前面去。

        调用时机很关键：必须在 ``AddListenAll`` / ``AddListenChat`` 之前。底层
        的 ``Listener.__init__`` 会读这个文件，注册监听时只在「会话不在水位字典
        里」才做基线化——文件里是 0 或旧值时它不会纠正，于是每次启动都重放。
        """
        if not self.SEED_WATERMARK_ON_START:
            return 0
        path = self._listener_watermark_path()
        db = getattr(self._wx, "_db", None)
        if not path or db is None:
            return 0

        stored: dict[str, int] = {}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                try:
                    stored[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue

        try:
            sessions = db.get_sessions(limit=500) or []
        except Exception as exc:
            logger.debug(f"读取会话列表失败，跳过监听水位初始化: {exc}")
            return 0

        raised = 0
        for session in sessions:
            username = str(session.get("username") or "")
            if not username:
                continue
            try:
                rows = db.get_messages(username, limit=1)
            except Exception:
                # 单个会话读不出来（分片缺失/正在同步）就跳过，别拖住整个启动。
                continue
            if not rows:
                continue
            try:
                newest = int(rows[0].get("sort_seq") or 0)
            except (TypeError, ValueError):
                continue
            if newest > stored.get(username, 0):
                stored[username] = newest
                raised += 1

        if not raised:
            return 0

        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(stored, handle, ensure_ascii=False, indent=0)
            os.replace(tmp, path)
        except OSError as exc:
            logger.debug(f"写入监听水位失败: {exc}")
            return 0

        # 断线重连时 Listener 已存在，文件要等下次构造才生效，这里同步到内存。
        listener = getattr(self._wx, "_listener", None)
        watermark = getattr(listener, "_watermark", None)
        if isinstance(watermark, dict):
            try:
                for key, value in stored.items():
                    if value > watermark.get(key, 0):
                        watermark[key] = value
                listener.save_watermark(force=True)
            except Exception:
                pass

        logger.info(
            f"已把 {raised} 个会话的监听水位顶到最新："
            "启动前收到的历史消息不会被当成新消息处理"
        )
        return raised

    def _is_pre_start_history(self, msg) -> bool:
        """这条消息是否产生于本次监听启动之前（= 停机期间的历史）。

        只有 DB 回调这条路带 ``create_time``（wechatauto）；UI 轮询后端没有这个
        字段，无法判断，一律按新消息处理——宁可多回一条，也不能把真消息吞掉。
        """
        started = self._listen_started_at
        created = getattr(msg, "create_time", None)
        if not started or not created:
            return False
        try:
            created = float(created)
        except (TypeError, ValueError):
            return False
        if created >= started - self.STARTUP_GRACE_SECONDS:
            return False
        self._history_skipped += 1
        if self._history_skipped == 1 or self._history_skipped % 1000 == 0:
            logger.info(
                f"已跳过 {self._history_skipped} 条启动前的历史消息"
                f"（最近一条产生于 {int(started - created)} 秒前）"
            )
        return True

    def _resolve_wechatauto_group_id(self, group: str) -> str | None:
        """将群名解析为群聊 wxid，避免同名联系人优先匹配。"""
        if group.endswith("@chatroom"):
            return group

        try:
            group_id = self._wx._db.group_name_to_id(group)
            if group_id:
                return group_id
        except Exception:
            pass

        try:
            for contact in self._wx._db.search_contact(group):
                username = contact.get("username", "")
                if username.endswith("@chatroom"):
                    return username
        except Exception:
            pass
        return None

    def _normalize_target_groups(self, target_groups: list[str]) -> list[str]:
        """去重并整理群聊名称，保持用户配置顺序。"""
        result: list[str] = []
        for group in target_groups or []:
            name = str(group or "").strip()
            if name and name not in result:
                result.append(name)
        return result

    async def set_target_groups(self, target_groups: list[str]) -> dict:
        """热更新需要监控的群聊列表，不重启微信连接。"""
        groups = self._normalize_target_groups(target_groups)
        self.target_groups = groups

        if (
            not self._wx
            or not self._running
            or self._status != ConnectionStatus.CONNECTED
        ):
            self._target_group_ids.clear()
            self._room_names_by_id.clear()
            self._listen_keys_by_group.clear()
            logger.info(
                f"监控群聊配置已更新（等待启动）: "
                f"{', '.join(groups) or '无'}"
            )
            return {
                "success": True,
                "live": False,
                "groups": groups,
                "registered": [],
                "unresolved": [],
                "message": "配置已保存，机器人启动后生效",
            }

        try:
            return await asyncio.to_thread(
                self._refresh_target_group_registration,
                groups,
            )
        except Exception as exc:
            logger.error(f"热更新监控群聊失败: {exc}")
            return {
                "success": False,
                "live": False,
                "groups": groups,
                "registered": [],
                "unresolved": [],
                "message": f"运行时更新失败，重启后生效: {exc}",
            }

    def _refresh_target_group_registration(
        self,
        groups: list[str],
    ) -> dict:
        """同步刷新群 wxid 映射，并在按群监听模式下补注册新群。"""
        previous_keys = set(self._listen_keys_by_group.values())
        resolved: list[tuple[str, str]] = []
        unresolved: list[str] = []

        for group in groups:
            group_id = group
            if self._backend == "wechatauto":
                group_id = self._resolve_wechatauto_group_id(group) or ""
                if not group_id:
                    unresolved.append(group)
                    logger.warning(
                        f"未在微信数据库中群聊 [{group}]，"
                        "本次暂未注册，启动或重连后会继续尝试"
                    )
                    continue
            resolved.append((group, group_id))

        self._room_names_by_id = {
            group_id: group for group, group_id in resolved
        }
        self._listen_keys_by_group = {
            group: group_id for group, group_id in resolved
        }
        self._target_group_ids = {
            group_id for _, group_id in resolved
        }

        if not self._listen_all_active:
            for group, listen_key in resolved:
                if listen_key in previous_keys:
                    continue
                try:
                    if self._backend in {"wxauto4", "wechatauto"}:
                        self._wx.AddListenChat(
                            listen_key,
                            callback=self._handle_callback_message,
                        )
                    else:
                        self._wx.AddListenChat(who=group)
                    self._registered_listen_keys_by_group[
                        group
                    ] = listen_key
                    logger.info(f"已新增监听群聊: {group} ({listen_key})")
                except Exception as exc:
                    logger.warning(f"新增监听群聊失败 [{group}]: {exc}")

        registered = [group for group, _ in resolved]
        logger.info(
            "监控群聊已热更新: "
            f"{', '.join(registered) or '无'}"
            + (
                f"；未找到: {', '.join(unresolved)}"
                if unresolved
                else ""
            )
        )
        return {
            "success": True,
            "live": True,
            "groups": groups,
            "registered": registered,
            "unresolved": unresolved,
            "message": (
                f"已实时更新 {len(registered)} 个群聊"
                + (
                    f"，{len(unresolved)} 个群名暂未找到"
                    if unresolved
                    else ""
                )
            ),
        }

    def _handle_callback_message(self, msg, chat) -> None:
        """接收 4.x 自动化库的回调消息。"""
        chat_id = (
            getattr(chat, "_wxid", None)
            or getattr(chat, "who", None)
            or str(chat)
        )
        chat_name = self._room_names_by_id.get(str(chat_id))
        if not chat_name:
            chat_name = self._chat_display_name(str(chat_id))
        self._handle_message(str(chat_id), msg, room_name=chat_name)

    def _poll_loop(self) -> None:
        """消息轮询循环（运行在独立线程）"""
        while self._running and self._wx:
            try:
                msgs = self._wx.GetListenMessage()
                if msgs:
                    for chat, messages in msgs.items():
                        chat_name = getattr(chat, "name", str(chat))
                        for msg in messages:
                            if msg.type == "friend":
                                self._handle_message(chat_name, msg)
            except Exception as e:
                if self._running:
                    logger.error(f"消息轮询异常: {e}")
                    time.sleep(2)
            time.sleep(1)

    def _handle_message(
        self,
        chat_id: str,
        msg,
        room_name: str | None = None,
    ) -> None:
        """处理单条消息"""
        try:
            chat_id = str(chat_id)
            is_group = chat_id.endswith("@chatroom")
            lower_id = chat_id.lower()
            if not is_group and (
                lower_id in self.IGNORED_PRIVATE_ACCOUNTS
                or lower_id.startswith("gh_")
            ):
                logger.debug(f"已忽略公众号/系统账号消息: {chat_id}")
                return

            room_name = room_name or self._chat_display_name(chat_id)
            raw_content = getattr(msg, "content", "") or ""
            if not isinstance(raw_content, str):
                raw_content = str(raw_content)
            sender = str(getattr(msg, "sender", "") or "").strip()
            if sender.startswith("wxid_"):
                # 把群成员/好友 wxid 换成昵称，日志和上下文更好读
                sender = self._chat_display_name(sender)
            elif not sender or (not is_group and sender == chat_id):
                sender = room_name
            content = self.normalize_message_content(
                raw_content,
                sender=sender,
            )
            # 链接/文件/卡片消息在监听里只有类型占位符，正文（含 <url>）只在
            # 数据库里。不回查的话，分享到微信的链接卡片会被当成「没有链接」，
            # 引擎抽不出 URL，链接解析与下载都不会触发。
            if content == self.CARD_CONTENT_PLACEHOLDER:
                xml = self._lookup_raw_content(
                    chat_id, getattr(msg, "local_id", None)
                )
                if xml:
                    raw_content = xml
                    content = self.normalize_message_content(xml, sender=sender)
            is_self = self._is_self_message(
                msg,
                chat_id=chat_id,
                room_name=room_name,
                sender=sender,
                content=content,
            )
            if is_self and content and room_name:
                key = self._sent_key(room_name, content)
                with self._outbound_lock:
                    started = self._pending_outbound.get(key)
                    if started and time.monotonic() >= started:
                        self._recent_sent[key] = time.monotonic()
                        self._pending_outbound.pop(key, None)
                        event = self._outbound_events.get(key)
                        if event:
                            event.set()
                        logger.info(
                            f"出站回流确认发送成功 [{room_name}] "
                            f"age={time.monotonic() - started:.2f}s"
                        )
            # 停机期间产生的历史消息一律丢弃：否则一开机就把昨晚群聊里的 @
            # 全部当成新消息回一遍，链接也会照着几小时前的分享重新下载。
            # 放在回流确认之后：数据库 create_time 可能滞后系统时钟约 90 秒，
            # 先过滤会把刚发出消息的回流误判成"停机历史"吞掉，回流确认就
            # 永远等不到（表现为发送成功却报"结果未确认"）。
            if self._is_pre_start_history(msg):
                return
            if is_self:
                logger.debug(
                    f"已忽略机器人自己发出的消息 [{room_name}]: "
                    f"{content[:50]}"
                )
                return

            is_poke_me = False
            poke_sender = ""
            is_poke_me, poke_sender = self._detect_poke(raw_content)
            if is_poke_me:
                if not content:
                    content = f"{poke_sender or '有人'} 拍了拍本鲸鱼娘"
                # 拍一拍消息的原始发送者是群号/会话号，改成发起人，
                # 否则会被误判成机器人自己发的消息而丢弃
                if poke_sender:
                    sender = poke_sender
            local_id = getattr(msg, "local_id", None)
            sort_seq = getattr(msg, "sort_seq", None)
            raw_id = getattr(msg, "id", None)
            message_id = ":".join(
                str(part)
                for part in (chat_id, local_id or raw_id, sort_seq or "")
                if part
            )
            message_type = str(getattr(msg, "type", "text") or "text")
            voice_path = ""
            if message_type == "voice":
                voice_path = self._extract_voice_file(msg, chat_id)
                if not voice_path:
                    # 微信把语音 BLOB 异步写进媒体库，未落库时不等回库重试：
                    # 直接用鼠标点微信的「语音转文字」读转写结果（2026-12-23
                    # 六竹决定）。失败时优雅退化：content 维持卡片占位符。
                    transcript = self._voice_transcript_via_ui(
                        room_name, self._voice_length_seconds(raw_content)
                    )
                    if transcript:
                        content = f"[语音转文字] {transcript}"
            # lingyu 新增：图片消息提取到本地，供视觉模型识别。
            image_path = ""
            if message_type == "image":
                image_path = self._extract_image_file(msg, chat_id)
            file_token = ""
            file_name = ""
            if message_type in {"file", "49", "attachment"} or content == self.CARD_CONTENT_PLACEHOLDER:
                file_token, file_name, file_size = self._register_file_attachment(msg, chat_id, raw_content)
            else:
                file_size = 0

            # lingyu 新增：解析引用/回复的目标显示名。
            reply_to_name = self._extract_reply_target(raw_content)

            # 同一实例/多实例重复投递的消息只处理一次
            if message_id and self._is_duplicate_delivery(message_id):
                logger.debug(f"重复投递的消息已忽略: {message_id}")
                return

            message = WeChatMessage(
                id=message_id or str(time.time()),
                sender=sender,
                sender_name=sender,
                room_id=chat_id,
                room_name=room_name,
                content=content,
                type=3 if message_type == "image" else 1,
                timestamp=time.time(),
                is_group=is_group,
                is_at_me=self._is_at_me(msg, content),
                message_type=message_type,
                is_private=not is_group,
                is_target_group=(chat_id in self._target_group_ids)
                if is_group
                else True,
                is_poke_me=is_poke_me,
                is_self=is_self,
                poke_sender=poke_sender,
                voice_path=voice_path,
                image_path=image_path,
                file_token=file_token,
                file_name=file_name,
                file_size=file_size,
                reply_to_name=reply_to_name,
            )

            scope = "群聊" if is_group else "私聊"
            flag = "（拍一拍）" if is_poke_me else ""
            logger.info(
                f"[{scope}][{room_name}] {message.sender}: "
                f"{content[:50]}...{flag}"
            )

            if self.on_message and self._loop:
                asyncio.run_coroutine_threadsafe(
                    self.on_message(message), self._loop
                )

        except Exception as e:
            logger.error(f"消息处理异常: {e}")

    def _resolve_media_context(self, msg, chat_id: str):
        """解析媒体提取所需的 ``(local_id, db, user)``；上下文不全返回 None。

        ``user`` 必须是**会话** wxid：media 库按会话（``chat_name_id`` /
        ``msg/attach/<md5(会话)>``）分组。关键点：全局监听（``AddListenAll``）下
        ``msg.parent.root`` 是只有 ``.who``/``._wxid``、**没有 ``_db``** 的
        ``_AllMessageChat`` 占位，所以 db 必须回退到桥接层自身的句柄
        ``self._wx._db``，否则媒体提取会静默失败。
        """
        local_id = getattr(msg, "local_id", None)
        parent = getattr(msg, "parent", None)
        chat = getattr(parent, "root", None) or parent
        db = (
            getattr(chat, "_db", None)
            or getattr(parent, "_db", None)
            or getattr(self._wx, "_db", None)
        )
        if local_id is None or db is None:
            return None
        user = str(
            getattr(chat, "_wxid", "")
            or getattr(parent, "_wxid", "")
            or chat_id
        ).strip()
        if not user:
            return None
        try:
            return int(local_id), db, user
        except (TypeError, ValueError):
            return None

    def _extract_voice_file(self, msg, chat_id: str) -> str:
        """Extract a wechatauto voice message from the local media database."""
        if self._backend != "wechatauto":
            logger.debug(f"[微信] {self._backend} 后端暂不提取语音文件")
            return ""

        ctx = self._resolve_media_context(msg, chat_id)
        if ctx is None:
            logger.debug(f"[微信] 语音消息缺少媒体上下文: {chat_id}")
            return ""
        local_id, db, user = ctx

        # 写到系统临时目录：冻结打包后包内路径不可靠，临时目录一定可写。
        save_dir = os.path.join(tempfile.gettempdir(), "lingyu", "voice")
        try:
            from wechatauto.media import MediaDownloader

            path = MediaDownloader(db, save_dir=save_dir).download_voice(
                user,
                local_id,
                save_dir=save_dir,
            )
            if path:
                logger.info(f"[微信] 已提取语音文件: {path}")
                return str(path)
            logger.warning(
                f"[微信] 本地媒体库未找到语音文件: {chat_id}/{local_id}"
            )
        except Exception as exc:
            logger.warning(f"[微信] 提取语音文件失败: {exc}")
        return ""

    def _voice_length_seconds(self, raw_content: str) -> int | None:
        """解析语音消息 XML 里的语音时长（秒），用于匹配微信气泡。"""
        match = self._VOICE_LENGTH_RE.search(str(raw_content or ""))
        if not match:
            return None
        try:
            return max(1, round(int(match.group(1)) / 1000))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _voice_transcript_suffix(cls, item_name: str) -> str:
        """剥掉语音气泡 UIA Name 的 ``语音N″秒`` 前缀，返回转写部分。

        「未转写」（``未播放`` 或前缀后无内容）时返回空串。
        """
        text = str(item_name or "").strip()
        match = cls._VOICE_NAME_RE.match(text)
        if match:
            text = text[match.end():].strip()
        if not text or text == "未播放":
            return ""
        return text

    @classmethod
    def _voice_name_seconds(cls, item_name: str) -> int | None:
        """解析语音气泡 Name 上标注的时长（秒）；解析不出返回 None。"""
        match = cls._VOICE_NAME_RE.match(str(item_name or "").strip())
        if not match:
            return None
        try:
            return max(1, round(float(match.group(1))))
        except (TypeError, ValueError):
            return None

    def _voice_transcript_via_ui(
        self, room_name: str, expect_seconds: int | None = None
    ) -> str:
        """媒体库找不到语音时的回退：用鼠标点微信「语音转文字」读转写。

        微信电脑版把语音 BLOB 异步写进 ``media_*.db``，延迟不固定；未落库时
        ``_extract_voice_file`` 只能返回空。此时不等回库重试，直接操作微信
        窗口：右键目标会话最近一条语音气泡 → 菜单点「语音转文字」→ 从该消息
        项的 UIA Name 读转写结果（UIA 拿不到文本时降级为气泡区域 OCR）。
        只在快路径为空时触发；任一步失败或整体超时返回空串，优雅退化回现状，
        不打断消息处理。
        """
        if self._backend != "wechatauto":
            return ""
        name = str(room_name or "").strip()
        gui = getattr(self._wx, "_gui", None) if self._wx is not None else None
        if not name or gui is None:
            return ""
        deadline = time.monotonic() + self.VOICE_UI_FALLBACK_TIMEOUT
        try:
            if not _ensure_wechat_foreground(gui):
                logger.warning(
                    f"[微信] 语音转文字回退：微信窗口未置前，跳过 [{name}]"
                )
                return ""
            uia = gui._get_uia()
            if uia is None:
                logger.warning(
                    f"[微信] 语音转文字回退：UIA 对象不可用，跳过 [{name}]"
                )
                return ""
            # 与发送路径串行（SendMsg 同一把 UI 锁），避免鼠标抢窗口；
            # 拿不到锁按本轮失败处理。
            from wechatauto.utils.lock import LockManager

            remaining = deadline - time.monotonic()
            if not LockManager.process_lock.acquire(
                timeout=max(1.0, min(10.0, remaining))
            ):
                logger.warning(
                    f"[微信] 语音转文字回退：等待 UI 锁超时，跳过 [{name}]"
                )
                return ""
            LockManager.process_lock.release()
            with LockManager.acquire():
                if time.monotonic() >= deadline:
                    return ""
                return self._voice_transcript_via_ui_locked(
                    uia, name, expect_seconds, deadline
                )
        except Exception as exc:
            logger.warning(f"[微信] 语音转文字回退失败: {exc}")
            return ""

    def _voice_transcript_via_ui_locked(
        self, uia, room_name: str, expect_seconds: int | None, deadline: float
    ) -> str:
        """持有 UI 锁后的回退主体：开会话 → 定位语音气泡 → 转写 → 读取。"""
        if not self._uia_chat_is_current(uia.current_chat() or "", room_name):
            logger.info(
                f"[微信] 语音转文字回退：打开目标会话 [{room_name}]"
            )
            if not uia.open_chat(room_name):
                logger.warning(
                    f"[微信] 语音转文字回退：打开目标会话失败 [{room_name}]"
                )
                return ""
            time.sleep(0.6)
        item = self._ensure_voice_item_visible(uia, expect_seconds, deadline)
        if item is None:
            logger.warning(
                f"[微信] 语音转文字回退：未找到语音气泡 [{room_name}]"
            )
            return ""
        suffix = self._voice_transcript_suffix(item[1])
        if suffix:
            # 已经转写过（例如用户之前在微信里点过）：直接复用。
            logger.info(
                f"[微信] 语音转文字回退：复用已有转写 [{room_name}]"
            )
            return suffix[:500]
        suffix = self._transcribe_voice_bubble(
            uia, room_name, expect_seconds, item[2], deadline
        )
        return suffix[:500] if suffix else ""

    def _latest_voice_item(self, uia, expect_seconds: int | None):
        """返回当前会话消息列表里最近一条语音气泡 ``(ctrl, name, rect)``。

        ``expect_seconds`` 给出时优先取时长匹配的气泡（多条语音连续到达时
        避免读错别人的）；都不匹配时取最底部一条。
        """
        lst = uia._message_list()
        if lst is None:
            return None
        try:
            children = lst.GetChildren()
        except Exception:
            return None
        items = []
        for ch in children:
            try:
                if "Voice" not in (ch.ClassName or ""):
                    continue
                item_name = str(ch.Name or "")
                rect = ch.BoundingRectangle
                box = (
                    int(rect.left), int(rect.top),
                    int(rect.right), int(rect.bottom),
                )
            except Exception:
                continue
            items.append((ch, item_name, box))
        if not items:
            return None
        matched = [
            item for item in items
            if expect_seconds is not None
            and self._voice_name_seconds(item[1]) == expect_seconds
        ]
        pool = matched or items
        return max(pool, key=lambda item: item[2][3])

    def _ensure_voice_item_visible(
        self, uia, expect_seconds: int | None, deadline: float
    ):
        """必要时滚动消息列表，让目标语音气泡完整落在可视区内。"""

        def _scroll(delta: int) -> None:
            lst = uia._message_list()
            if lst is None:
                return
            try:
                bounds = lst.BoundingRectangle
                uia._set_cursor(
                    (bounds.left + bounds.right) // 2,
                    (int(bounds.top) + int(bounds.bottom)) // 2,
                )
                time.sleep(0.15)
                uia._mouse_wheel(delta)
                time.sleep(self.VOICE_UI_SCROLL_SETTLE)
            except Exception:
                pass

        item = self._latest_voice_item(uia, expect_seconds)
        if item is None:
            # 语音不在当前虚拟视窗里：先往最新方向找（刚到的语音通常在
            # 底部，会话可能被人滚到上面），再往历史方向找，均有界。
            for delta in (-120, 120):
                for _ in range(3):
                    if time.monotonic() >= deadline:
                        return None
                    _scroll(delta)
                    item = self._latest_voice_item(uia, expect_seconds)
                    if item is not None:
                        break
                if item is not None:
                    break
        for _ in range(6):
            if item is None:
                return None
            lst = uia._message_list()
            if lst is None:
                return None
            bounds = lst.BoundingRectangle
            top, bottom = int(bounds.top), int(bounds.bottom)
            rect = item[2]
            if rect[1] >= top and rect[3] <= bottom:
                return item
            if time.monotonic() >= deadline:
                break
            # 气泡被裁在可视区上方：往历史方向滚把它带进来；
            # 裁在下方：往最新方向滚。
            _scroll(120 if rect[1] < top else -120)
            item = self._latest_voice_item(uia, expect_seconds)
        if item is None:
            return None
        lst = uia._message_list()
        if lst is None:
            return item
        bounds = lst.BoundingRectangle
        rect = item[2]
        # 没完全可见但仍有部分在可视区内时也可右键（点击点会夹进可视区）。
        if rect[3] <= int(bounds.top) or rect[1] >= int(bounds.bottom):
            return None
        return item

    def _right_click_voice_bubble(self, uia, rect, view=None) -> bool:
        """右键语音气泡：取行内墨迹水平重心，避开空白区与控件。

        ``view`` 为消息列表可视区；气泡被裁剪时点击点夹进可视区。
        重心计算复用 ``_row_ink_centroid_x``（纯 Pillow，不引 numpy）。
        """
        if view is not None:
            rect = (
                max(rect[0], view[0]), max(rect[1], view[1]),
                min(rect[2], view[2]), min(rect[3], view[3]),
            )
            if rect[2] - rect[0] <= 4 or rect[3] - rect[1] <= 4:
                return False
        try:

            class _Box:
                left, top, right, bottom = rect

            cx = self._row_ink_centroid_x(_Box)
            if cx is None:
                cx = (rect[0] + rect[2]) // 2
            cy = (rect[1] + rect[3]) // 2
            uia._set_cursor(cx, cy)
            time.sleep(0.25)
            uia._right_click()
            time.sleep(0.8)
            return True
        except Exception as exc:
            logger.debug(
                f"[微信] 语音转文字回退：右键语音气泡失败: {exc}"
            )
            return False

    @staticmethod
    def _wait_menu_item(uia, name_sub: str, timeout: float):
        """轮询等待右键菜单项在 UIA 树里物化。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            item = uia._uia_find_menu_item(name_sub)
            if item is not None:
                return item
            time.sleep(0.3)
        return None

    @staticmethod
    def _ocr_find_text(needle: str):
        """全屏 OCR 找文字，返回中心点或 None（菜单未物化到 UIA 时的兜底）。"""
        try:
            from PIL import ImageGrab

            from wechatauto.guia import ScreenOCR

            for text, x, y, w, h in ScreenOCR.recognize(ImageGrab.grab()):
                if needle in str(text or "").replace(" ", ""):
                    return (x + w // 2, y + h // 2)
        except Exception:
            pass
        return None

    def _transcribe_voice_bubble(
        self,
        uia,
        room_name: str,
        expect_seconds: int | None,
        rect,
        deadline: float,
    ) -> str:
        """右键 → 「语音转文字」→ 等转写回写气泡 Name；超时降级 OCR。"""
        view = None
        lst = uia._message_list()
        if lst is not None:
            try:
                bounds = lst.BoundingRectangle
                view = (
                    int(bounds.left), int(bounds.top),
                    int(bounds.right), int(bounds.bottom),
                )
            except Exception:
                view = None
        if not self._right_click_voice_bubble(uia, rect, view):
            logger.warning(
                f"[微信] 语音转文字回退：右键语音气泡失败 [{room_name}]"
            )
            return ""
        menu = None
        for attempt in range(2):
            menu = self._wait_menu_item(uia, "语音转文字", 2.5)
            if menu is not None or attempt == 1:
                break
            self._right_click_voice_bubble(uia, rect, view)
        if menu is None:
            pos = self._ocr_find_text("语音转文字")
            if pos is None:
                logger.warning(
                    f"[微信] 语音转文字回退：未找到「转文字」菜单项 [{room_name}]"
                )
                return ""
            uia._set_cursor(pos[0], pos[1])
            time.sleep(0.2)
            uia._left_click()
            time.sleep(0.4)
        elif not uia._uia_click_menu_item(menu):
            logger.warning(
                f"[微信] 语音转文字回退：点击「转文字」失败 [{room_name}]"
            )
            return ""
        # 等微信转写完成、结果回写气泡 UIA Name。
        poll_deadline = min(
            deadline, time.monotonic() + self.VOICE_UI_RESULT_TIMEOUT
        )
        while time.monotonic() < poll_deadline:
            time.sleep(self.VOICE_UI_POLL_INTERVAL)
            item = self._latest_voice_item(uia, expect_seconds)
            if item is None:
                break
            suffix = self._voice_transcript_suffix(item[1])
            if suffix:
                logger.info(
                    f"[微信] 语音转文字回退成功 [{room_name}]: {suffix[:40]}"
                )
                return suffix
        # UIA 拿不到文本：只读气泡区域（向下扩一点盖住转写区），避全屏噪声。
        item = self._latest_voice_item(uia, expect_seconds)
        box = item[2] if item is not None else rect
        text = self._ocr_voice_transcript(box)
        if text:
            logger.info(
                f"[微信] 语音转文字回退（OCR）成功 [{room_name}]: {text[:40]}"
            )
        else:
            logger.warning(
                f"[微信] 语音转文字回退：转写结果读取失败 [{room_name}]"
            )
        return text

    def _ocr_voice_transcript(self, rect) -> str:
        """只 OCR 语音气泡区域（向下扩一点盖住转写区），避免全窗噪声。"""
        try:
            from PIL import ImageGrab

            from wechatauto.guia import ScreenOCR

            lines = ScreenOCR.recognize(
                ImageGrab.grab(bbox=(rect[0], rect[1], rect[2], rect[3] + 80))
            )
        except Exception as exc:
            logger.debug(f"[微信] 语音转文字回退：OCR 读取失败: {exc}")
            return ""
        keep = []
        for text, _x, _y, _w, _h in lines:
            line = str(text or "").strip()
            if not line or line == "未播放" or self._VOICE_NAME_RE.match(line):
                continue
            keep.append(line)
        return "\n".join(keep)[:500]

    def _extract_image_file(self, msg, chat_id: str) -> str:
        """Extract a wechatauto image message from the local media database.

        lingyu 新增：镜像 ``_extract_voice_file``，把图片解密落盘，
        供上层交给视觉模型识别。群聊图片默认只有缩略图，原图需在微信中
        点开过才会下载，故这里通常拿到的是缩略图。
        """
        if self._backend != "wechatauto":
            logger.debug(f"[微信] {self._backend} 后端暂不提取图片文件")
            return ""

        ctx = self._resolve_media_context(msg, chat_id)
        if ctx is None:
            logger.debug(f"[微信] 图片消息缺少媒体上下文: {chat_id}")
            return ""
        local_id, db, user = ctx

        # 写到系统临时目录：冻结打包后包内路径不可靠，临时目录一定可写。
        save_dir = os.path.join(tempfile.gettempdir(), "lingyu", "images")
        try:
            from wechatauto.media import MediaDownloader

            path = MediaDownloader(db, save_dir=save_dir).download_image(
                user,
                local_id,
                save_dir=save_dir,
            )
            if path:
                logger.info(f"[微信] 已提取图片文件: {path}")
                return str(path)
            logger.debug(f"[微信] 本地媒体库未找到图片: {chat_id}/{local_id}")
        except Exception as exc:
            logger.warning(f"[微信] 提取图片文件失败: {exc}")
        return ""

    def _register_file_attachment(self, msg, chat_id: str, raw_content: str) -> tuple[str, str, int]:
        """登记普通文件元数据；只有消费 token 时才从微信数据库复制文件。"""
        if self._backend != "wechatauto":
            return "", "", 0
        ctx = self._resolve_media_context(msg, chat_id)
        if ctx is None:
            return "", "", 0
        local_id, db, user = ctx
        file_name = ""
        try:
            from wechatauto.media import MediaDownloader

            row = db.get_message_row(user, local_id, local_type=49)
            if row:
                file_name = str(MediaDownloader(db)._file_name(row) or "")
        except Exception as exc:
            logger.debug(f"[微信] 文件元数据读取失败: {exc}")
        if not file_name:
            match = re.search(r"<title>([^<]+)</title>", raw_content or "", re.I)
            file_name = match.group(1).strip() if match else ""
        file_size = self._file_size(db, file_name) if file_name else 0
        token = secrets.token_urlsafe(24)
        now = time.time()
        with self._file_attachments_lock:
            cutoff = now - self._file_attachment_ttl
            self._file_attachments = {
                key: value for key, value in self._file_attachments.items()
                if float(value.get("created_at", 0)) >= cutoff
            }
            self._file_attachments[token] = {
                "db": db, "user": user, "local_id": local_id,
                "file_name": file_name, "created_at": now,
                "file_size": file_size,
            }
        return token, file_name, file_size

    @staticmethod
    def _file_size(db, file_name: str) -> int:
        """读取微信文件现有落盘大小；不复制文件，也不触发下载。"""
        if not file_name:
            return 0
        try:
            base = os.path.join(str(db.account_dir), "msg", "file")
            for root, _, files in os.walk(base):
                if file_name in files:
                    try:
                        return max(0, int(os.path.getsize(os.path.join(root, file_name))))
                    except OSError:
                        return 0
        except (OSError, TypeError, ValueError):
            return 0
        return 0

    def download_file_attachment(self, token: str) -> str:
        """按 token 下载一个已登记的普通文件，返回本地路径。"""
        token = str(token or "").strip()
        with self._file_attachments_lock:
            item = self._file_attachments.get(token)
        if not item or time.time() - float(item.get("created_at", 0)) > self._file_attachment_ttl:
            return ""
        if self._backend != "wechatauto":
            return ""
        from wechatauto.media import MediaDownloader

        save_dir = os.path.join(tempfile.gettempdir(), "lingyu", "files")
        return str(MediaDownloader(item["db"], save_dir=save_dir).download_file(
            str(item["user"]), int(item["local_id"]), save_dir=save_dir
        ) or "")

    @staticmethod
    def _identity_key(value: str) -> str:
        """归一化微信显示名，便于稳定比较机器人身份。"""
        text = html.unescape(str(value or "")).strip().casefold()
        return re.sub(r"[\s\u2000-\u200f\u2028-\u202f\u205f\u3000]+", "", text)

    def _self_identity_keys(self) -> set[str]:
        values = set(self._bot_names)
        if self._self_wxid:
            values.add(self._self_wxid)
        return {
            key
            for value in values
            if (key := self._identity_key(value))
        }

    def _is_self_message(
        self,
        msg,
        *,
        chat_id: str = "",
        room_name: str = "",
        sender: str = "",
        content: str = "",
    ) -> bool:
        """多路判断机器人自己的消息，避免回复回显形成自娱自乐循环。"""
        if bool(getattr(msg, "is_self", False)):
            return True
        try:
            if int(getattr(msg, "wxid", 0) or 0) == 2:
                return True
        except (TypeError, ValueError):
            pass
        raw_wxid = str(getattr(msg, "wxid", "") or "").strip()
        if (
            raw_wxid
            and self._self_wxid
            and raw_wxid == str(self._self_wxid).strip()
        ):
            return True
        if str(getattr(msg, "attr", "") or "").casefold() == "self":
            return True

        sender_key = self._identity_key(sender)
        if sender_key and sender_key in self._self_identity_keys():
            return True

        self_wxid = self._identity_key(self._self_wxid)
        if self_wxid and self._identity_key(chat_id) == self_wxid:
            return True

        # 微信 4.x 的监听回调偶尔丢失 attr/is_self，机器人刚发出的内容
        # 很快又会作为新消息回调回来。短时间内容指纹是最可靠兜底。
        return bool(content and room_name and self._was_recently_sent(room_name, content, max_age=15.0)) or bool(
            content and room_name and self._was_recent_outbound(room_name, content, max_age=120.0)
        )

    def _is_duplicate_delivery(self, message_id: str) -> bool:
        """同一消息被重复投递（多监听/多实例）时只处理一次。"""
        now = time.monotonic()
        if len(self._seen_message_ids) > 2000:
            self._seen_message_ids = {
                key: stamp
                for key, stamp in self._seen_message_ids.items()
                if now - stamp < self.MESSAGE_DEDUPE_WINDOW_SECONDS
            }
        if message_id in self._seen_message_ids:
            return True
        self._seen_message_ids[message_id] = now
        return False

    def _chat_display_name(self, chat_id: str) -> str:
        """把会话 wxid 解析成可搜索的显示名（群名/联系人昵称）。

        群聊如果**没有设置群名称**，contact.db 里的 nick_name / remark 都是空的，
        而微信搜索框只认名字、不认 ``xxx@chatroom`` 这种 ID——发送时就定位不到会话，
        表现为「群里 @ 了机器人却收不到回复」。这里按微信自己的显示习惯兜底：
        无名群在界面上就是「成员昵称、成员昵称…」，用它当可搜索名。
        拼不出两个以上名字时保持 ID 不变，并提醒用户去设置群名称。
        """
        cached = self._room_names_by_id.get(chat_id) or self._chat_names.get(chat_id)
        if cached:
            return cached

        name = chat_id
        try:
            nickname = self._wx._db.get_nickname(chat_id)
            if nickname:
                name = str(nickname).strip() or chat_id
        except Exception:
            pass
        if name == chat_id and chat_id.endswith("@chatroom"):
            fallback = self._room_name_from_members(chat_id)
            if fallback:
                name = fallback
                logger.info(
                    f"群 {chat_id} 没有群名称，已按成员昵称拼出可搜索名「{fallback}」"
                )
            elif chat_id not in self._nameless_rooms_warned:
                self._nameless_rooms_warned.add(chat_id)
                logger.warning(
                    f"群 {chat_id} 没有群名称，微信搜索框无法定位它，"
                    "该群里的回复发不出去；请在微信里给这个群设置一个群名称。"
                )
        if chat_id == "filehelper":
            name = "文件传输助手"
        self._chat_names[chat_id] = name
        return name

    def _room_name_from_members(self, chat_id: str) -> str:
        """无名群兜底：用成员昵称拼出微信界面上显示的那个名字。

        **至少要有两个非空昵称才返回**：只有一个名字时，微信搜索会先命中同名的
        联系人，可能把群消息发进私聊，宁可不猜（返回空串，交给上层给出可操作的
        错误提示）。成员顺序按 username 排序，与微信的展示顺序不保证一致，
        所以这属于尽力而为——拼出来的名字能命中会话就发，命不中仍然会拒绝发送。
        """
        try:
            members = self._wx._db.get_group_members(chat_id) or []
        except Exception:
            return ""
        names: list[str] = []
        for member in members:
            try:
                label = str(
                    member.get("remark") or member.get("nick_name") or ""
                ).strip()
            except AttributeError:
                continue
            if label and label not in names:
                names.append(label)
            if len(names) >= self.ROOM_NAME_MEMBER_LIMIT:
                break
        if len(names) < 2:
            return ""
        return "、".join(names)

    def _detect_poke(self, raw_content: str) -> tuple[bool, str]:
        """识别拍一拍消息，返回 (是否拍了机器人, 发起人显示名)。

        微信 4.x 的拍一拍是 appmsg(type=62)，字段在 ``<patinfo>`` 里：
        ``pattedusername`` 是被拍的人，``fromusername`` 是发起人。
        """
        text = raw_content or ""
        if "<patinfo>" not in text:
            return False, ""

        patinfo = text[text.index("<patinfo>"):]
        patted = re.search(
            r"<pattedusername>(.*?)</pattedusername>",
            patinfo,
            flags=re.DOTALL,
        )
        patted_username = patted.group(1).strip() if patted else ""
        if self._self_wxid and patted_username:
            if patted_username != self._self_wxid:
                return False, ""
        elif not patted_username:
            title = re.search(r"<title>(.*?)</title>", text, flags=re.DOTALL)
            title_text = title.group(1) if title else ""
            if not self._poke_targets_me(title_text):
                return False, ""

        poker = ""
        source = re.search(
            r"<fromusername>(.*?)</fromusername>",
            patinfo,
            flags=re.DOTALL,
        )
        if source:
            poker_wxid = source.group(1).strip()
            if poker_wxid:
                poker = self._chat_display_name(poker_wxid)
        if not poker:
            title = re.search(r"<title>(.*?)</title>", text, flags=re.DOTALL)
            if title:
                matched = re.match(
                    r'\s*"?([^"<>]{1,40}?)"?\s*(?:拍了拍|戳了戳|碰了碰|敲了敲)',
                    title.group(1),
                )
                if matched:
                    poker = matched.group(1).strip()
        return True, poker

    def _poke_targets_me(self, title_text: str) -> bool:
        """在缺少 pattedusername 时，用标题里的被拍名称兜底判断。"""
        if not title_text:
            return False
        names = set(self._bot_names)
        names.add("鲸鱼娘")
        for name in names:
            if not name:
                continue
            pattern = (
                rf"(?:拍了拍|戳了戳|碰了碰|敲了敲)\s*[\"“]?{re.escape(name)}"
            )
            if re.search(pattern, title_text):
                return True
        return False

    @staticmethod
    def normalize_message_content(content: str, sender: str = "") -> str:
        """把微信卡片、引用和表情压缩成适合上下文使用的短文本。"""
        text = html.unescape(content or "").strip()
        if not text:
            return ""

        if sender:
            prefix = f"{sender.strip()}:"
            if text.startswith(prefix):
                text = text[len(prefix):].lstrip()
        text = re.sub(r"^wxid_[A-Za-z0-9_-]{4,}\s*:\s*", "", text)

        # 微信图片/表情/卡片消息常带 XML 声明（<?xml version="1.0"?>）。
        # 不先剥掉声明，"<msg" 判断会失配，导致整段原始 XML 漏进上下文。
        if text.startswith("<?xml"):
            decl_end = text.find("?>")
            if decl_end != -1:
                text = text[decl_end + 2:].lstrip()

        if text.startswith("<msg"):
            if "<emoji" in text:
                return "[表情]"
            if "<img" in text:
                return "[图片]"

            # 链接/分享卡片：原实现只保留标题、丢掉 <url>，下游拿不到链接，
            # 无法做链接解析。lingyu 修改：保留标题的同时附上链接 URL。
            link_url = ""
            url_match = re.search(
                r"<url\b[^>]*>(.*?)</url>",
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if url_match:
                link_url = re.sub(
                    r"<!\[CDATA\[(.*?)\]\]>",
                    r"\1",
                    url_match.group(1),
                    flags=re.DOTALL,
                )
                link_url = re.sub(r"\s+", "", link_url).strip()

            title_match = re.search(
                r"<title\b[^>]*>(.*?)</title>",
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if title_match:
                title = re.sub(
                    r"<!\[CDATA\[(.*?)\]\]>",
                    r"\1",
                    title_match.group(1),
                    flags=re.DOTALL,
                ).strip()
                title = re.sub(r"\s+", " ", title)
                if title:
                    # 小程序卡片（type=33 等）：<url> 只是 waerrpage 降级地址，
                    # 真正能定位页面的是 <weappinfo><pagepath>。lingyu 新增：
                    # 有 pagepath 时优先保留它，并附上 appid。
                    pagepath = WeChatBridge._extract_weapp_field(text, "pagepath")
                    if pagepath:
                        weapp_appid = WeChatBridge._extract_weapp_field(text, "appid")
                        suffix = f" (appid={weapp_appid})" if weapp_appid else ""
                        return f"{title[:300]}\n{pagepath}{suffix}"
                    return (
                        f"{title[:300]}\n{link_url}" if link_url else title[:300]
                    )

            desc_match = re.search(
                r"<des\b[^>]*>(.*?)</des>",
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if desc_match:
                desc = re.sub(r"\s+", " ", desc_match.group(1)).strip()
                if desc:
                    return (
                        f"{desc[:300]}\n{link_url}" if link_url else desc[:300]
                    )
            return link_url or "[卡片消息]"

        return text.strip()

    @staticmethod
    def _extract_weapp_field(text: str, field: str) -> str:
        """从 <weappinfo> 块里取字段（小程序卡片的 pagepath / appid 等）。

        lingyu 新增：只读，不改变其它类型卡片的归一化结果。
        """
        block = re.search(
            r"<weappinfo\b[^>]*>(.*?)</weappinfo>",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not block:
            return ""
        match = re.search(
            rf"<{field}\b[^>]*>(.*?)</{field}>",
            block.group(1),
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return ""
        value = re.sub(
            r"<!\[CDATA\[(.*?)\]\]>",
            r"\1",
            match.group(1),
            flags=re.DOTALL,
        )
        return re.sub(r"\s+", " ", value).strip()

    @staticmethod
    def _extract_reply_target(raw_content: str) -> str:
        """引用/回复消息：返回被引用者的显示名；非引用或解析不到时返回空串。

        lingyu 新增。微信引用消息（appmsg）原始内容里含 ``<refermsg>``，
        其 ``<displayname>`` 为被引用者显示名，用于判断是否在回复本机器人。
        本方法只读取，不改变任何原有逻辑。
        """
        if not raw_content or "<refermsg>" not in raw_content:
            return ""
        match = re.search(
            r"<refermsg>.*?<displayname>\s*(.*?)\s*</displayname>",
            raw_content,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if not match:
            return ""
        return html.unescape(match.group(1)).strip()[:100]

    def _matches_bot_name(self, content: str) -> bool:
        """消息文本里是否出现了 ``@<机器人昵称>``。"""
        if not content:
            return False
        for name in self._bot_names:
            pattern = (
                rf"@{re.escape(name)}"
                r"(?=$|[\s\u2000-\u200f\u2028-\u202f\u205f\u3000，,。.!！？:：])"
            )
            if re.search(pattern, content):
                return True
        return False

    def _is_at_me(self, msg, content: str) -> bool:
        """判断消息是否明确 @ 当前机器人。"""
        if bool(getattr(msg, "is_at", False)):
            return True
        if bool(getattr(msg, "is_at_me", False)):
            return True
        if self._matches_bot_name(content):
            return True
        # 文本里有 @ 却没匹配上：可能是用户刚在微信里改了昵称（昵称只在连接时读过
        # 一次）。这里按冷却时间重读一次再判，省得「改个昵称必须重启程序」。
        if "@" in (content or "") and self._refresh_bot_identity():
            return self._matches_bot_name(content)
        return False

    async def send_text(self, room_name: str, content: str) -> bool:
        """发送文本消息（带节流、冷却与单线程隔离，避免微信界面卡死拖垮机器人）"""
        if not self._wx or self._status != ConnectionStatus.CONNECTED:
            logger.error("微信未连接，无法发送消息")
            return False

        if self._was_recently_sent(room_name, content):
            logger.info(f"消息已在超时重试前成功发出，跳过重复发送: [{room_name}]")
            return True

        if self._send_is_inflight(room_name, content):
            logger.warning(
                "相同内容仍有发送任务在处理，等待结果以避免重复: "
                f"[{room_name}]"
            )
            deadline = time.monotonic() + self.SEND_BACKOFF_MAX_SECONDS
            while time.monotonic() < deadline:
                if self._was_recently_sent(room_name, content):
                    return True
                if not self._send_is_inflight(room_name, content):
                    break
                await asyncio.sleep(0.2)
            if self._was_recently_sent(room_name, content):
                return True
            if self._send_is_inflight(room_name, content):
                logger.warning(
                    "发送结果尚未确认，为避免重复已跳过同内容再次发送: "
                    f"[{room_name}]"
                )
                return True

        now = time.monotonic()
        if now < self._send_backoff_until:
            wait = min(
                self.SEND_BACKOFF_MAX_SECONDS,
                max(0.0, self._send_backoff_until - now),
            )
            logger.warning(
                f"发送短冷却中（还剩约 {wait:.1f} 秒），"
                f"等待恢复后重试: [{room_name}]"
            )
            await asyncio.sleep(wait)

        if self._sender_busy.is_set():
            logger.warning(
                "上一次发送仍未返回，先等待发送线程恢复，再尝试本次发送: "
                f"[{room_name}]"
            )
            idle = await self._wait_sender_idle(
                timeout=self.SEND_BACKOFF_MAX_SECONDS,
            )
            if not idle:
                self._note_send_failure("发送线程持续未返回")
                return False

        try:
            async with self._get_send_gate():
                wait = (
                    self._last_send_at
                    + self.SEND_MIN_INTERVAL_SECONDS
                    - time.monotonic()
                )
                if wait > 0:
                    await asyncio.sleep(wait + random.uniform(0.0, 0.4))
                if self.reply_delay > 0:
                    await asyncio.sleep(self.reply_delay)

                sent = await asyncio.wait_for(
                    self._enqueue_send(room_name, content),
                    timeout=self.SEND_TIMEOUT_SECONDS,
                )
                if not sent:
                    return False
                try:
                    # Wait on the event loop so incoming WeChat callbacks can set
                    # the echo event. The sender thread must keep that event alive
                    # until this window ends. The window must be generous: the
                    # outgoing message reaches the local DB with variable delay,
                    # and a too-short window misreports delivered messages as
                    # uncertain (observed: 3s missed a ~4s DB write).
                    if await self._wait_outbound_echo_async(
                        room_name, content, timeout=8.0
                    ):
                        self._last_send_at = time.monotonic()
                        self._send_failures = 0
                        self._send_backoff_until = 0.0
                        self._remember_sent(room_name, content)
                        logger.info(f"发送后收到自身消息回流，确认成功 [{room_name}]")
                        return True
                    logger.warning(
                        f"已调用发送但 8 秒内未收到自身消息回流，按结果不确定处理，不重发 [{room_name}]"
                    )
                    return False
                finally:
                    self._end_outbound(room_name, content)
        except asyncio.TimeoutError:
            logger.error(
                f"发送消息超时（超过 {self.SEND_TIMEOUT_SECONDS:.1f} 秒），"
                f"底层仍在执行，暂停后续发送以避免冲突: [{room_name}]"
            )
            sender = self._sender_thread
            frame = sys._current_frames().get(sender.ident) if sender and sender.ident else None
            if frame is not None:
                logger.error("发送线程调用栈:\n" + "".join(traceback.format_stack(frame)))
            self._note_send_failure("发送超时")
            return False
        except Exception as e:
            logger.error(f"发送消息失败: {e}")
            self._note_send_failure(str(e))
            return False

    async def _wait_sender_idle(self, timeout: float) -> bool:
        """短暂等待串行发送线程恢复，避免一次超时永久挡住后续消息。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while self._sender_busy.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        return not self._sender_busy.is_set()

    async def _wait_outbound_echo_async(
        self, room_name: str, content: str, timeout: float
    ) -> bool:
        key = self._sent_key(room_name, content)
        with self._outbound_lock:
            event = self._outbound_events.get(key)
        if event is None:
            return False
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if event.is_set():
                return True
            await asyncio.sleep(0.05)
        return event.is_set()

    def _sent_key(self, room_name: str, content: str) -> tuple[str, str]:
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return room_name, digest

    def _remember_sent(self, room_name: str, content: str) -> None:
        now = time.monotonic()
        self._recent_sent[self._sent_key(room_name, content)] = now
        if len(self._recent_sent) > 500:
            cutoff = now - 60.0
            self._recent_sent = {
                key: stamp
                for key, stamp in self._recent_sent.items()
                if stamp >= cutoff
            }

    def _remember_outbound(self, room_name: str, content: str) -> None:
        now = time.monotonic()
        self._recent_outbound[self._sent_key(room_name, content)] = now
        if len(self._recent_outbound) > 500:
            cutoff = now - 120.0
            self._recent_outbound = {
                key: stamp for key, stamp in self._recent_outbound.items()
                if stamp >= cutoff
            }

    def _begin_outbound(self, room_name: str, content: str) -> None:
        key = self._sent_key(room_name, content)
        with self._outbound_lock:
            self._pending_outbound[key] = time.monotonic()
            self._outbound_events[key] = threading.Event()

    def _prepare_outbound_attempt(self, room_name: str, content: str) -> None:
        """Reset echo confirmation immediately before each physical send attempt."""
        key = self._sent_key(room_name, content)
        with self._outbound_lock:
            self._pending_outbound[key] = time.monotonic()
            event = self._outbound_events.get(key)
            if event:
                event.clear()

    def _wait_outbound_echo(self, room_name: str, content: str, timeout: float) -> bool:
        key = self._sent_key(room_name, content)
        with self._outbound_lock:
            event = self._outbound_events.get(key)
        return bool(event and event.wait(timeout))

    def _end_outbound(self, room_name: str, content: str) -> None:
        key = self._sent_key(room_name, content)
        with self._outbound_lock:
            self._pending_outbound.pop(key, None)
            self._outbound_events.pop(key, None)

    def _outbound_confirmed(self, room_name: str, content: str) -> bool:
        return self._was_recently_sent(room_name, content, max_age=120.0)

    def _was_recent_outbound(
        self, room_name: str, content: str, max_age: float = 120.0
    ) -> bool:
        stamp = self._recent_outbound.get(self._sent_key(room_name, content), 0.0)
        return bool(stamp and time.monotonic() - stamp <= max_age)

    def _mark_send_inflight(self, room_name: str, content: str) -> bool:
        """标记内容正在发送，阻止超时后的同内容重复投递。"""
        key = self._sent_key(room_name, content)
        now = time.monotonic()
        with self._send_inflight_lock:
            if len(self._send_inflight) > 200:
                cutoff = now - self.SEND_ITEM_TTL_SECONDS
                self._send_inflight = {
                    item_key: stamp
                    for item_key, stamp in self._send_inflight.items()
                    if stamp >= cutoff
                }
            if key in self._send_inflight:
                return False
            self._send_inflight[key] = now
            return True

    def _clear_send_inflight(self, room_name: str, content: str) -> None:
        with self._send_inflight_lock:
            self._send_inflight.pop(
                self._sent_key(room_name, content),
                None,
            )

    def _send_is_inflight(self, room_name: str, content: str) -> bool:
        key = self._sent_key(room_name, content)
        with self._send_inflight_lock:
            stamp = self._send_inflight.get(key, 0.0)
            if not stamp:
                return False
            return (
                time.monotonic() - stamp
                <= self.SEND_ITEM_TTL_SECONDS
            )

    def _was_recently_sent(
        self,
        room_name: str,
        content: str,
        max_age: float = 30.0,
    ) -> bool:
        stamp = self._recent_sent.get(self._sent_key(room_name, content), 0.0)
        return bool(
            stamp
            and time.monotonic() - stamp <= max(0.0, float(max_age))
        )

    def _get_send_gate(self) -> asyncio.Lock:
        """惰性创建发送串行锁（避免在无事件循环时构造）。"""
        if self._send_gate is None:
            self._send_gate = asyncio.Lock()
        return self._send_gate

    async def _enqueue_send(self, room_name: str, content: str) -> bool:
        """把发送任务交给专用发送线程，并等待结果。"""
        if not self._accepting_sends:
            logger.debug(f"机器人正在停止，忽略发送任务: [{room_name}]")
            return False
        self._remember_outbound(room_name, content)
        if not self._mark_send_inflight(room_name, content):
            logger.debug(f"同内容发送已在处理中，忽略重复入队: [{room_name}]")
            return True
        # Create the confirmation event before the sender thread can perform the
        # physical send. The async caller waits on this event after the sender
        # reports that the UI action completed.
        self._begin_outbound(room_name, content)
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        item = (
            room_name,
            content,
            time.monotonic() + self.SEND_ITEM_TTL_SECONDS,
            loop,
            future,
        )
        try:
            self._send_queue.put_nowait(item)
        except queue.Full:
            self._end_outbound(room_name, content)
            self._clear_send_inflight(room_name, content)
            logger.warning(f"发送队列已满，丢弃本次发送: [{room_name}]")
            return False
        self._ensure_sender_thread()
        return await future

    def _ensure_sender_thread(self) -> None:
        if self._sender_thread and self._sender_thread.is_alive():
            return
        self._sender_thread = threading.Thread(
            target=self._sender_loop,
            args=(self._send_queue, self._sender_busy),
            daemon=True,
            name="wechat-sender",
        )
        self._sender_thread.start()

    def _sender_loop(
        self,
        send_queue: queue.Queue,
        busy_event: threading.Event,
    ) -> None:
        """专用发送线程：串行执行 UIA 发送，卡住时只影响后续发送。"""
        while True:
            item = send_queue.get()
            if item is None:
                return
            room_name, content, deadline, loop, future = item
            if time.monotonic() > deadline:
                self._end_outbound(room_name, content)
                self._clear_send_inflight(room_name, content)
                logger.warning(f"发送任务已过期，丢弃: [{room_name}]")
                self._set_send_result(loop, future, False)
                continue

            busy_event.set()
            if busy_event is self._sender_busy:
                self._sender_busy_since = time.monotonic()
            ok = False
            try:
                for attempt in (1, 2):
                    self._prepare_outbound_attempt(room_name, content)
                    try:
                        sent = self._send_text_sync(room_name, content)
                    except Exception as e:
                        logger.error(f"发送调用异常 attempt={attempt}: {e}")
                        sent = False
                    # Only retry when the UI path explicitly reports that no send
                    # action was attempted. A completed or uncertain send is final.
                    if sent:
                        logger.info(f"底层发送动作已完成 [{room_name}] attempt={attempt}")
                        ok = True
                        break
                    if attempt == 1:
                        logger.warning(
                            f"发送后 3 秒未观察到自身消息回流，重试一次 [{room_name}]"
                        )
            finally:
                # A successful physical send still needs its event while the
                # async caller waits for outbound echo confirmation. Failed
                # attempts have no caller-side confirmation wait, so clean them
                # up here.
                if not ok:
                    self._end_outbound(room_name, content)
                busy_event.clear()
                if busy_event is self._sender_busy:
                    self._sender_busy_since = 0.0
            if ok:
                self._remember_sent(room_name, content)
            self._clear_send_inflight(room_name, content)
            self._set_send_result(loop, future, ok)

    @staticmethod
    def _set_send_result(loop, future, ok: bool) -> None:
        def _finish() -> None:
            if future.done():
                return
            future.set_result(ok)

        try:
            loop.call_soon_threadsafe(_finish)
        except Exception:
            pass

    def _note_send_failure(self, reason: str) -> None:
        """发送异常后进入短冷却，下一次回复会重新尝试。"""
        self._send_failures += 1
        backoff = min(
            self.SEND_BACKOFF_BASE_SECONDS * (2 ** (self._send_failures - 1)),
            self.SEND_BACKOFF_MAX_SECONDS,
        )
        self._send_backoff_until = time.monotonic() + backoff
        logger.warning(f"微信发送异常（{reason}），冷却 {backoff:.0f} 秒")

    def _send_text_sync(self, room_name: str, content: str) -> bool:
        """在线程中执行同步发送，避免阻塞 asyncio 事件循环。"""
        self._prepare_outbound_attempt(room_name, content)
        logger.info(f"发送阶段开始 [{room_name}] thread={threading.get_ident()} backend={self._backend}")
        if self._backend == "wechatauto":
            try:
                from wechatauto.utils.lock import LockManager

                process_available = LockManager.process_lock.acquire(timeout=0.1)
                if process_available:
                    LockManager.process_lock.release()
                thread_available = LockManager.thread_lock.acquire(timeout=0.1)
                if thread_available:
                    LockManager.thread_lock.release()
                logger.info(
                    f"发送锁探测 [{room_name}] process_available={process_available} "
                    f"thread_available={thread_available}"
                )
                with LockManager.acquire():
                    logger.debug(f"发送已获取 UI 锁 [{room_name}]")
                    gui = getattr(self._wx, "_gui", None)
                    if gui is None or not _ensure_wechat_foreground(gui):
                        return False
                    uia_result = self._send_text_with_uia(room_name, content)
                    if uia_result is True:
                        logger.info(f"UIA 发送成功 [{room_name}]")
                        return True
                    if uia_result is None:
                        logger.error(f"微信前台状态丢失，拒绝继续回退发送 [{room_name}]")
                        return False
                    if getattr(self, "_uia_target_mismatch", False):
                        # 目标会话校验失败：回退路径走同一套搜索，很可能再次落进
                        # 错误会话，这里直接判失败，交给上层重试。
                        logger.error(f"目标会话校验失败，跳过回退发送 [{room_name}]")
                        return False
                    if self._uia_available:
                        # UIA 已可用但未确认成功时，禁止回退到 wechatauto.SendMsg。
                        # SendMsg 内部有三次输入框重试；远程桌面下可能已实际发出，
                        # 只是清空检测失败，回退会造成同一正文重复发送。
                        gui = getattr(self._wx, "_gui", None)
                        uia = gui._get_uia() if gui else None
                        if uia is None:
                            logger.error(f"UIA 快路径不可用：未取得 UIA 对象 [{room_name}]")
                            return False
                        logger.info(f"UIA 快路径未发送，开始一次单次调用回退 [{room_name}]")
                    logger.debug(f"UIA 快路径未成功，回退 SendMsg [{room_name}]")
                    if not self.has_usable_uia():
                        logger.debug(
                            "微信 UIA 不可用，使用 OCR 兼容发送路径"
                        )
                    result = self._wx.SendMsg(
                        content,
                        who=room_name,
                        exact=True,
                    )
                    if not result:
                        if self._outbound_confirmed(room_name, content):
                            logger.warning(
                                f"SendMsg 返回失败但已收到时效内出站回流，按成功处理 [{room_name}]"
                            )
                            return True
                        logger.error(f"发送消息失败: {result}")
                        return False
                    return True
            except Exception as e:
                logger.error(f"发送消息失败: {e}")
                return False

        if self._backend == "wxauto4":
            result = self._wx.SendMsg(content, who=room_name, exact=True)
            if not result:
                logger.error(f"发送消息失败: {result}")
                return False
            return True

        self._wx.SendMsg(content, who=room_name)
        return True

    def _send_text_with_uia(self, room_name: str, content: str) -> bool | None:
        """优先走纯 UIA 输入发送，绕开截图检测导致的偶发卡死。"""
        if not self._uia_available:
            return False
        gui = getattr(self._wx, "_gui", None)
        if gui is None:
            return False

        uia = gui._get_uia()
        if uia is None:
            return False

        try:
            if not _ensure_wechat_foreground(gui):
                return None
            current_chat = uia.current_chat() or ""
            logger.debug(
                f"UIA 发送上下文 [{room_name}] current_chat={current_chat!r} "
                f"thread={threading.get_ident()}"
            )
            self._uia_target_mismatch = False
            if not self._uia_chat_is_current(current_chat, room_name):
                logger.info(
                    f"UIA 当前会话不匹配 [{room_name}] current={current_chat!r}，尝试打开目标会话"
                )
                if not uia.open_chat(room_name):
                    logger.error(f"UIA 打开目标会话失败 [{room_name}]")
                    return False
                current_chat = uia.current_chat() or ""
                logger.info(
                    f"UIA 打开目标会话完成 [{room_name}] current={current_chat!r}"
                )
                if not self._uia_chat_is_current(current_chat, room_name):
                    # 搜索可能落到同前缀的别的会话（如机器人自我会话「X的小助手」）：
                    # 重开一次再校验，仍不符就放弃本次 UIA 发送，避免发进错误会话。
                    logger.warning(
                        f"UIA 打开的会话仍不匹配 [{room_name}] current={current_chat!r}，重试打开"
                    )
                    if not uia.open_chat(room_name):
                        logger.error(f"UIA 重开目标会话失败 [{room_name}]")
                        self._uia_target_mismatch = True
                        return False
                    current_chat = uia.current_chat() or ""
                    if not self._uia_chat_is_current(current_chat, room_name):
                        logger.error(
                            f"UIA 重开后仍不匹配 [{room_name}] current={current_chat!r}，放弃发送"
                        )
                        self._uia_target_mismatch = True
                        return False
            if hasattr(uia, "ensure_window") and not uia.ensure_window():
                logger.warning(f"UIA 窗口激活失败 [{room_name}]")
                return False
            if not _ensure_wechat_foreground(gui):
                return None
            logger.debug(f"UIA 窗口已激活，开始输入发送 [{room_name}]")
            sent = bool(uia.send_text(content))
            if sent:
                logger.debug(f"已通过 UIA 快路径发送到 [{room_name}]")
            return sent
        except RuntimeError as e:
            if "不在前台" in str(e) or "前台" in str(e) or "send_uncertain" in str(e):
                logger.error(f"UIA 输入聚焦校验失败 [{room_name}]: {e}")
                return None
            logger.debug(f"UIA 快路径发送失败，将回退完整发送流程: {e}")
            return False
        except Exception as e:
            logger.debug(f"UIA 快路径发送失败，将回退完整发送流程: {e}")
            return False

    @staticmethod
    def _uia_chat_is_current(current_chat: str, room_name: str) -> bool:
        """识别带语音输入提示后缀的当前会话名。"""
        current_chat = current_chat or ""
        return (
            current_chat == room_name
            or current_chat.startswith(f"{room_name} ")
            or current_chat.startswith(f"{room_name}\u3000")
        )

    async def send_image(
        self,
        room_name: str,
        image_path: str | os.PathLike,
        timeout: float = 15.0,
    ) -> bool | None:
        """发送本地图片，复用发送串行锁，避免与文本发送抢占微信窗口。"""
        path = os.path.abspath(os.fspath(image_path))
        if not os.path.isfile(path):
            logger.error(f"图片文件不存在，无法发送: {path}")
            return False
        if not self._wx or self._status != ConnectionStatus.CONNECTED:
            logger.error("微信未连接，无法发送图片")
            return False

        send_gate = self._get_send_gate()
        gate_held = False
        send_task: asyncio.Task | None = None
        try:
            await send_gate.acquire()
            gate_held = True
            wait = (
                self._last_send_at
                + self.SEND_MIN_INTERVAL_SECONDS
                - time.monotonic()
            )
            if wait > 0:
                await asyncio.sleep(wait)
            send_task = asyncio.create_task(
                asyncio.to_thread(
                    self._send_image_sync,
                    room_name,
                    path,
                )
            )
            success = await asyncio.wait_for(
                asyncio.shield(send_task),
                timeout=max(5.0, float(timeout)),
            )
        except asyncio.TimeoutError:
            if send_task is not None:
                asyncio.create_task(
                    self._observe_image_send(
                        send_task,
                        room_name,
                        path,
                        send_gate,
                    )
                )
                # The observer owns the gate until the underlying sync send
                # finishes, so later text cannot race the image paste/send.
                gate_held = False
            logger.warning(
                "发送图片结果暂未确认，已跳过失败兜底，"
                f"后台继续等待: [{room_name}] {path}"
            )
            return None
        except Exception as exc:
            logger.error(f"发送图片失败: [{room_name}] {exc}")
            return False
        finally:
            if gate_held:
                send_gate.release()

        if not success:
            logger.error(f"发送图片失败: [{room_name}] {path}")
            return False
        self._last_send_at = time.monotonic()
        logger.info(f"图片已发送到 [{room_name}]: {path}")
        return True

    async def _observe_image_send(
        self,
        task: asyncio.Task,
        room_name: str,
        image_path: str,
        send_gate: asyncio.Lock | None = None,
    ) -> None:
        """确认超时图片的最终结果，避免后台成功后又补发失败文案。"""
        success = False
        try:
            success = bool(await task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                f"后台图片发送确认失败: [{room_name}] {image_path}: {exc}"
            )
            return
        finally:
            if send_gate is not None and send_gate.locked():
                send_gate.release()
            if success:
                self._last_send_at = time.monotonic()
                logger.info(
                    "图片已在后台确认发送成功，"
                    f"跳过失败文案: [{room_name}] {image_path}"
                )
            else:
                logger.error(
                    f"图片后台确认发送失败: [{room_name}] {image_path}"
                )

    def _send_image_sync(self, room_name: str, image_path: str) -> bool:
        """Send through clipboard paste first, then fall back to SendFiles()."""
        if self._backend == "wechatauto":
            try:
                from wechatauto.utils.lock import LockManager

                with LockManager.acquire():
                    gui = getattr(self._wx, "_gui", None)
                    if gui is not None and not _ensure_wechat_visible(gui):
                        logger.error(
                            "微信主窗不可见且无法恢复显示，本次图片发送放弃: "
                            f"[{room_name}] {image_path}"
                        )
                        return False
                    send_image = getattr(gui, "send_image", None)
                    if callable(send_image):
                        try:
                            result = send_image(
                                image_path,
                                who=room_name,
                                verify=False,
                            )
                            if result is None or bool(result):
                                logger.info(
                                    "图片已通过剪贴板粘贴发送: "
                                    f"[{room_name}] {image_path}"
                                )
                                return True
                            logger.warning(
                                "剪贴板粘贴发送图片失败，回退 SendFiles: "
                                f"[{room_name}] {result}"
                            )
                        except Exception as exc:
                            logger.warning(
                                "剪贴板粘贴发送图片异常，回退 SendFiles: "
                                f"[{room_name}] {exc}"
                            )

                    result = self._wx.SendFiles(
                        image_path,
                        who=room_name,
                        exact=True,
                    )
                    return result is None or bool(result)
            except Exception as exc:
                logger.error(f"发送图片失败: {exc}")
                return False

        if self._backend == "wxauto4":
            result = self._wx.SendFiles(image_path, who=room_name)
            return result is None or bool(result)

        result = self._wx.SendFiles(image_path, who=room_name)
        return result is None or bool(result)

    async def send_file(
        self,
        room_name: str,
        file_path: str | os.PathLike,
        timeout: float = 45.0,
    ) -> bool:
        """发送本地文件（语音 / 歌曲等），复用发送串行锁避免与文本抢窗口。

        与 ``send_image`` 一样用 ``asyncio.shield`` 托住底层同步发送：超时后
        那个线程并不会被取消（``asyncio.to_thread`` 不可取消），此时若立刻放开
        发送闸门，后面的文本/附件会和它还留在输入框里的粘贴动作抢同一个窗口。
        所以超时后把收尾交给后台观察者，闸门等底层真正结束再放。
        """
        path = os.path.abspath(os.fspath(file_path))
        if not os.path.isfile(path):
            logger.error(f"文件不存在，无法发送: {path}")
            return False
        if not self._wx or self._status != ConnectionStatus.CONNECTED:
            logger.error("微信未连接，无法发送文件")
            return False

        try:
            size_mb = os.path.getsize(path) / 1024 / 1024
        except OSError:
            size_mb = 0.0
        # 大附件在微信侧要落盘/转码，固定 45 秒会误判为超时；
        # 按体积放宽，但设上限避免长期占着发送闸门。
        effective_timeout = min(max(float(timeout), 30.0 + size_mb), 180.0)
        logger.info(
            f"开始发送文件: [{room_name}] {os.path.basename(path)} "
            f"({size_mb:.1f} MB，超时 {effective_timeout:.0f}s)"
        )

        send_gate = self._get_send_gate()
        gate_held = False
        send_task: asyncio.Task | None = None
        try:
            await send_gate.acquire()
            gate_held = True
            wait = (
                self._last_send_at
                + self.SEND_MIN_INTERVAL_SECONDS
                - time.monotonic()
            )
            if wait > 0:
                await asyncio.sleep(wait)
            send_task = asyncio.create_task(
                asyncio.to_thread(self._send_file_sync, room_name, path)
            )
            success = await asyncio.wait_for(
                asyncio.shield(send_task),
                timeout=max(5.0, effective_timeout),
            )
        except asyncio.TimeoutError:
            if send_task is not None:
                asyncio.create_task(
                    self._observe_file_send(send_task, room_name, path, send_gate)
                )
                # 观察者接管闸门，直到底层同步发送真正结束。
                gate_held = False
            logger.warning(
                f"发送文件超时（{effective_timeout:.0f}s），后台继续等待结果: "
                f"[{room_name}] {path}"
            )
            return False
        except Exception as exc:
            logger.error(f"发送文件失败: [{room_name}] {exc}")
            return False
        finally:
            if gate_held:
                send_gate.release()

        if not success:
            logger.error(f"发送文件未成功: [{room_name}] {path}")
            return False
        self._last_send_at = time.monotonic()
        logger.info(f"文件已发送到 [{room_name}]: {path}")
        return True

    async def recall_last_message(
        self,
        room_name: str,
        timeout: float = 30.0,
    ) -> bool:
        """撤回该会话里**机器人最新发出的一条**消息。

        底层微信只提供「撤回自己发的、2 分钟内的最新一条消息」：右键最新消息行，
        点菜单里的「撤回」（UIA 优先，OCR 兜底，见 ``uia_driver.recall_last_message``）。
        这里与发送共用一把闸门——撤回同样是「操作微信窗口」，和发送并行会互相
        抢焦点、把右键菜单点飞。
        """
        if not self._wx or self._status != ConnectionStatus.CONNECTED:
            logger.error("微信未连接，无法撤回消息")
            return False
        if self._backend != "wechatauto":
            logger.error(f"当前后端 {self._backend} 不支持撤回消息")
            return False

        logger.info(f"开始撤回最近一条消息: [{room_name}]")
        send_gate = self._get_send_gate()
        gate_held = False
        try:
            await send_gate.acquire()
            gate_held = True
            wait = (
                self._last_send_at
                + self.SEND_MIN_INTERVAL_SECONDS
                - time.monotonic()
            )
            if wait > 0:
                await asyncio.sleep(wait)
            ok = bool(
                await asyncio.wait_for(
                    asyncio.to_thread(self._recall_sync, room_name),
                    timeout=max(5.0, float(timeout)),
                )
            )
        except asyncio.TimeoutError:
            logger.error(f"撤回超时（{timeout:.0f}s）: [{room_name}]")
            return False
        except Exception as exc:
            logger.error(f"撤回异常: [{room_name}] {exc}")
            return False
        finally:
            if gate_held:
                send_gate.release()

        if ok:
            self._last_send_at = time.monotonic()
            logger.info(f"已撤回 [{room_name}] 最近一条消息")
        else:
            logger.error(f"撤回未成功: [{room_name}]")
        return ok

    def _recall_sync(self, room_name: str) -> bool:
        """在线程里执行撤回（UIA 要操作窗口，不能占事件循环）。

        优先用 ``WeChat.RecallLastMessage``（自带后端选择）；该版本没有这个方法
        时退回 UIA 驱动的 ``recall_last_message``。
        """
        try:
            from wechatauto.utils.lock import LockManager
        except Exception:  # 没有 LockManager 时不必强求，UIA 自己会等窗口
            LockManager = None  # type: ignore[assignment]
        try:
            if LockManager is not None:
                with LockManager.acquire():
                    return self._recall_once(room_name)
            return self._recall_once(room_name)
        except Exception as exc:
            logger.error(f"撤回失败: {exc}")
            return False

    def _recall_once(self, room_name: str) -> bool:
        uia = self._uia_driver()
        if uia is not None and self._recall_via_uia(uia, room_name):
            return True
        recall = getattr(self._wx, "RecallLastMessage", None)
        if callable(recall):
            result = recall(who=room_name)
            ok = bool(getattr(result, "is_success", result))
            if not ok:
                logger.warning(f"撤回未成功: {result}")
            return ok
        if uia is not None and hasattr(uia, "recall_last_message"):
            return bool(uia.recall_last_message(room_name))
        logger.error("当前微信版本不支持撤回（未找到 UIA 驱动）")
        return False

    def _uia_driver(self):
        """取底层 UIA 驱动实例；拿不到返回 None。"""
        gui = getattr(self._wx, "_gui", None)
        getter = getattr(gui, "_get_uia", None)
        try:
            return getter() if callable(getter) else None
        except Exception:
            return None

    def _recall_via_uia(self, uia, room_name: str) -> bool:
        """右键**机器人自己最新的一条消息**，再点菜单里的「撤回」。

        底层 ``RecallLastMessage`` 右键的是「可视区最底部那条」消息，不管是
        谁发的；群里有人紧跟着回话时就会右键到别人的消息上，菜单里没有
        「撤回」，撤回随之失败——而这正是「刚发出违规视频、群里已经有人
        说话」的典型场景。这里改成先认出「自己发的行」（内容重心靠右），
        再右键它，命中率更高。
        """
        try:
            ensure = getattr(uia, "ensure_window", None)
            if callable(ensure) and not ensure():
                return False
            current = getattr(uia, "current_chat", None)
            if room_name and callable(current):
                name = current() or ""
                if not (name == room_name or name.startswith(f"{room_name} ")):
                    opener = getattr(uia, "open_chat", None)
                    if not callable(opener) or not opener(room_name):
                        return False
            lister = getattr(uia, "_message_list", None)
            if not callable(lister):
                return False
            message_list = lister()
            if message_list is None:
                return False
            target = self._latest_self_row(message_list)
            if target is None:
                return False
            control, centroid_x = target
            rect = control.BoundingRectangle
            center_y = (rect.top + rect.bottom) // 2
            setter = getattr(uia, "_set_cursor", None)
            right_click = getattr(uia, "_right_click", None)
            find_item = getattr(uia, "_uia_find_menu_item", None)
            click_item = getattr(uia, "_uia_click_menu_item", None)
            if not all(
                callable(item)
                for item in (setter, right_click, find_item, click_item)
            ):
                return False
            setter(centroid_x, center_y)
            time.sleep(0.2)
            right_click()
            time.sleep(1.0)
            item = find_item("撤回")
            if item is None:
                logger.warning("右键菜单里没有「撤回」（可能已超过 2 分钟）")
                return False
            return bool(click_item(item))
        except Exception as exc:
            logger.debug(f"UIA 撤回失败: {exc}")
            return False

    def _latest_self_row(self, message_list):
        """可视区内最新的一条「自己发的」消息行，返回 ``(控件, 内容重心 x)``。"""
        rows: list[tuple[object, object]] = []
        try:
            children = list(message_list.GetChildren())
        except Exception:
            return None
        for child in children:
            try:
                class_name = child.ClassName or ""
                if not class_name.startswith("mmui::Chat"):
                    continue
                # 时间分隔行不是消息
                if class_name in (
                    "mmui::ChatItemView",
                    "mmui::ChatSystemInfoItemView",
                ):
                    continue
                rect = child.BoundingRectangle
                if rect.bottom - rect.top < 40:
                    continue
                rows.append((child, rect))
            except Exception:
                continue
        for child, rect in sorted(
            rows, key=lambda item: item[1].bottom, reverse=True
        ):
            centroid_x = self._row_ink_centroid_x(rect)
            if centroid_x is None:
                continue
            if centroid_x > (rect.left + rect.right) / 2:
                return child, centroid_x
        return None

    @staticmethod
    def _row_ink_centroid_x(rect) -> int | None:
        """一行里「有内容」像素的水平重心（绝对坐标）。

        自己发的消息气泡靠右、对方的靠左，据此判断某一行是不是机器人发的。
        没有 numpy 也能算：把二值化后的截图按列压成 1 像素高，再读每列均值。
        """
        try:
            from PIL import Image, ImageGrab
        except Exception:  # 没有 Pillow 就放弃自判，交给上层兜底
            return None
        try:
            image = ImageGrab.grab(
                bbox=(rect.left, rect.top, rect.right, rect.bottom)
            )
            mask = image.convert("L").point(
                lambda value: 255 if value < 235 else 0
            )
            width = mask.width
            if width <= 0:
                return None
            # 按列求均值（BOX 重采样）：得到长度 = 宽度的「每列墨量」。
            values = list(mask.resize((width, 1), Image.BOX).getdata())
        except Exception:
            return None
        total = sum(values)
        if total <= 0:
            return None
        centroid = sum(index * value for index, value in enumerate(values)) / total
        return int(rect.left + centroid)

    async def _observe_file_send(
        self,
        task: asyncio.Task,
        room_name: str,
        file_path: str,
        send_gate: asyncio.Lock | None = None,
    ) -> None:
        """收尾超时的文件发送：等底层同步发送真正结束，再放开发送闸门。"""
        success = False
        try:
            success = bool(await task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                f"后台文件发送确认失败: [{room_name}] {file_path}: {exc}"
            )
            return
        finally:
            if send_gate is not None and send_gate.locked():
                send_gate.release()
            if success:
                self._last_send_at = time.monotonic()
                logger.info(
                    f"文件已在后台确认发送成功: [{room_name}] {file_path}"
                )
            else:
                logger.error(f"文件后台确认发送失败: [{room_name}] {file_path}")

    def _oversize_hint(self, file_path: str) -> str:
        """附件较大时返回一句提示（**只用于告警，绝不拦截发送**），否则返回空串。

        微信的单文件上限**随会话类型变化**：自聊 / 文件传输助手最宽松（高速传输
        可达 10 GB），普通聊天较严（旧版 100 MB）。所以这里只给提示、不替微信
        做决定——拦掉一个本来发得出去的文件，比白试一轮更糟；而发送失败本身
        已经由 :meth:`_confirm_file_sent` 明确报出来了。

        ``FILE_SEND_SIZE_WARN_MB`` <= 0 表示不打这条告警。
        """
        limit = int(getattr(self, "FILE_SEND_SIZE_WARN_MB", 0) or 0)
        if limit <= 0:
            return ""
        try:
            size = os.path.getsize(file_path)
        except OSError:
            return ""
        if size <= limit * 1024 * 1024:
            return ""
        return (
            f"附件 {size / 1048576:.1f} MB 较大（超过常见的 {limit} MB 参考值）；"
            "微信的单文件上限随会话类型变化（自聊/文件传输助手最宽松），"
            "若发送失败多半是微信拒收了大文件"
        )

    def _send_file_sync(self, room_name: str, file_path: str) -> bool:
        """同步发送文件：走 wxauto 的 SendFiles，并在发送后回查数据库确认。

        为什么必须回查：剪贴板粘贴路线（``guia._paste_attachment_and_send``）
        对**非图片**附件是无条件返回成功的——它不检测草稿是否出现，按完回车就
        ``return True``。微信若因体积超限、输入框未就绪等原因没有真的把附件放
        上去，这里既不会抛异常也不会返回失败，只表现为「聊天里什么都没多出来」。
        0.8.7 实测就踩到了：群里 101.6 MB 的视频被静默吞掉，日志却记成功。

        **重试策略**：只有「微信明确拒绝」时才重试——那种情况下附件根本没粘上
        去（典型是输入框定位失败，见 :func:`_install_wechatauto_input_box_guard`），
        重发是安全的。反过来，如果操作执行了、只是**数据库没确认**，那可能只是
        落库慢，重试有重复发送的风险，所以直接判失败、不再重试。

        **体积提示**：附件较大（超过 ``FILE_SEND_SIZE_WARN_MB``）时**只写一条
        告警**，不拦截——微信的上限随会话类型变化，自聊/文件传输助手能收很大的
        文件，拦掉反而会误伤。
        """
        try:
            hint = self._oversize_hint(file_path)
            if hint:
                logger.warning(f"{hint}: [{room_name}] {os.path.basename(file_path)}")
            if self._backend == "wechatauto":
                from wechatauto.utils.lock import LockManager

                gui = getattr(self._wx, "_gui", None)
                if gui is not None and not _ensure_wechat_visible(gui):
                    logger.error(
                        "微信主窗不可见且无法恢复显示，本次附件发送放弃: "
                        f"[{room_name}] {os.path.basename(file_path)}"
                    )
                    return False

                with LockManager.acquire():
                    return self._send_file_via_clipboard(room_name, file_path)
            result = self._wx.SendFiles(file_path, who=room_name)
            return result is None or bool(result)
        except Exception as exc:
            logger.error(f"发送文件异常: {exc}")
            return False

    def _send_file_via_clipboard(self, room_name: str, file_path: str) -> bool:
        """剪贴板粘贴路线（0.8.9 及以前的行为）：``SendFiles`` + 数据库回查确认。

        **调用方必须已经持有** ``LockManager`` 与发送闸门。

        重试策略：只有「微信明确拒绝」时才重试——那种情况下附件根本没粘上去
        （典型是输入框定位失败，见 :func:`_install_wechatauto_input_box_guard`），
        重发是安全的。反过来，如果操作执行了、只是**数据库没确认**，那可能只是
        落库慢，重试有重复发送的风险，所以直接判失败、不再重试。
        """
        reason = ""
        for attempt in range(1, self.FILE_SEND_ATTEMPTS + 1):
            self._reset_layout_recalibration()
            before_seq = self._target_seq(room_name)
            result = self._wx.SendFiles(
                file_path,
                who=room_name,
                exact=True,
            )
            if not (result is None or bool(result)):
                # 明确被拒：没有粘贴成功，重试安全。
                reason = f"微信拒绝了本次发送：{result}"
                logger.warning(
                    f"发送文件被拒绝（第 {attempt}/"
                    f"{self.FILE_SEND_ATTEMPTS} 次）: [{room_name}] "
                    f"{os.path.basename(file_path)}: {result}"
                )
                continue
            if self._confirm_file_sent(room_name, before_seq):
                if attempt > 1:
                    logger.info(
                        f"第 {attempt} 次尝试后发送成功: "
                        f"[{room_name}] {os.path.basename(file_path)}"
                    )
                return True
            # 没确认：最可能是「附件已经粘进输入框，但回车被微信吞了」
            # （大文件粘贴后微信要先拷原始文件、生成卡片，这期间的回车
            # 会被丢掉，草稿会一直留在输入框里）。
            # 补按回车是安全的：草稿还在就发出去，输入框已空则回车
            # 什么也不做，所以**不会重复发送**——这也是这里不像
            # 「明确被拒」那样整条重来的原因。
            if self._nudge_enter_until_confirmed(room_name, before_seq):
                logger.info(
                    f"补按回车后发送成功: [{room_name}] "
                    f"{os.path.basename(file_path)}"
                )
                return True
            logger.error(
                "发送文件未在数据库中得到确认，微信很可能没有真正收下"
                f"这个附件（输入框未就绪 / 微信拒收）: [{room_name}] "
                f"{os.path.basename(file_path)}"
            )
            return False
        logger.error(
            f"发送文件失败（已尝试 {self.FILE_SEND_ATTEMPTS} 次）"
            f"[{room_name}] {os.path.basename(file_path)}：{reason}"
        )
        return False

    def _nudge_enter_until_confirmed(self, room_name: str, before_seq: int) -> bool:
        """补按回车，直到数据库确认附件落地（最多 ``FILE_SEND_ENTER_NUDGES`` 次）。

        为什么要补：微信粘贴大文件后要先把**原始文件**拷进自己的视频目录并生成
        卡片，这期间按下的回车会被丢掉——附件会一直留在输入框里（实测那条
        101.6 MB 的视频在输入框里躺了两个小时，直到人工点「发送」才发出去）。
        粘贴本身是成功的，缺的只是「再按一次回车」。

        安全性：只按回车、**不重新粘贴**。草稿还在就把附件发出去；输入框已经
        空了（说明上一次其实已经发出去）回车什么也不做，所以不存在重复发送。
        定位不到输入框时**不按**——回车会落到当前拥有焦点的窗口上，那更危险。
        """
        gui = getattr(self._wx, "_gui", None)
        if gui is None:
            return False
        for nudge in range(1, self.FILE_SEND_ENTER_NUDGES + 1):
            time.sleep(self.FILE_SEND_ENTER_NUDGE_INTERVAL)
            if not self._press_enter(gui):
                return False
            logger.warning(
                f"发送未确认，已补按回车（第 {nudge}/"
                f"{self.FILE_SEND_ENTER_NUDGES} 次）: [{room_name}]"
            )
            if self._confirm_file_sent(room_name, before_seq):
                return True
        return False

    @staticmethod
    def _press_enter(gui) -> bool:
        """把焦点放回输入框再按一次回车；定位不到输入框就不按。"""
        try:
            from wechatauto.guia import VK_RETURN

            box = gui.get_input_box()
            if not box:
                logger.warning("补按回车前定位不到输入框，跳过（不盲按回车）")
                return False
            if not gui.focus_input(box):
                logger.warning("补按回车前无法聚焦输入框，跳过")
                return False
            gui._input.key(VK_RETURN)
            return True
        except Exception as exc:  # noqa: BLE001 - 尽力而为，不因此判失败
            logger.debug(f"补按回车失败（忽略）: {exc}")
            return False

    def _reset_layout_recalibration(self) -> None:
        """让 wechatauto 在输入框探测再次失败时重新校准布局。

        ``guia.get_input_box()`` 探测连续失败时会自动 ``calibrate_layout()``，
        但该动作被 ``_auto_recalibrated`` 限制成「**每会话只触发一次**」。实测
        0.8.7：08:23 第一次失败靠它救回来了（校准后粘贴成功），08:27 第二次失败
        时标志已置位，于是直接回退到按 ``render_h`` 比例算出来的**猜测坐标**，
        粘贴就可能落空——而那条路不报错，只表现为「聊天里什么都没多出来」。

        发送附件前把这个标志复位，等于每次附件发送都重新保留
        「探测失败 → 重新校准」这条兜底路径。探测正常时不会触发校准，
        所以不增加额外开销。第三方内部属性，取不到就安静跳过。
        """
        gui = getattr(self._wx, "_gui", None)
        if gui is None or not getattr(gui, "_auto_recalibrated", False):
            return
        try:
            gui._auto_recalibrated = False
        except Exception as exc:  # pragma: no cover - 属性只读时忽略
            logger.debug(f"复位布局重校准标志失败: {exc}")

    def _lookup_raw_content(self, chat_id: str, local_id) -> str:
        """按 ``local_id`` 回查数据库里的消息原文（卡片 XML 就在这里）。

        UIA 监听对 type=49（文件/链接/卡片）只给类型占位符，正文——包括
        ``<url>``——只落在数据库的 ``StrContent`` 里。不回查的话，用户在微信里
        分享的链接卡片永远解析不出来，表现就是「发了链接没反应」。

        数据库不可用、消息还没落库、或对不上 ``local_id`` 时返回空串，
        调用方沿用原占位符，不影响主流程。
        """
        db = getattr(self._wx, "_db", None)
        if db is None or local_id is None:
            return ""
        target = str(local_id)
        for attempt in range(2):
            try:
                rows = db.get_messages(str(chat_id), limit=self.RAW_LOOKUP_LIMIT)
            except Exception as exc:
                logger.debug(f"回查消息原文失败: [{chat_id}] {exc}")
                return ""
            for row in rows:
                if str(row.get("local_id")) != target:
                    continue
                content = row.get("content")
                return content if isinstance(content, str) else ""
            # 监听可能略早于落库：等一下再翻一次，别把卡片消息白白丢掉。
            if attempt == 0:
                time.sleep(self.RAW_LOOKUP_RETRY_DELAY)
        logger.debug(f"未在数据库中找到消息原文: [{chat_id}] local_id={target}")
        return ""

    def _resolve_db_user(self, room_name: str) -> str:
        """显示名 → 数据库里的会话 username；查不到就按原名试。"""
        db = getattr(self._wx, "_db", None)
        if db is None:
            return room_name
        try:
            hits = db.search_contact(room_name)
        except Exception as exc:
            logger.debug(f"按显示名反查会话失败: [{room_name}] {exc}")
            return room_name
        if hits:
            return hits[0].get("username") or room_name
        return room_name

    def _target_seq(self, room_name: str) -> int:
        """取目标会话当前最大 sort_seq，作为发送后确认的基线。

        取不到时返回 ``-1``（区别于「会话为空」的 0），调用方据此跳过确认，
        避免在拿不到水位时把历史附件误判成本次发送的结果。
        """
        db = getattr(self._wx, "_db", None)
        if db is None:
            return -1
        try:
            rows = db.get_messages(self._resolve_db_user(room_name), limit=1)
        except Exception as exc:
            logger.debug(f"读取会话水位失败: [{room_name}] {exc}")
            return -1
        return rows[0].get("sort_seq", 0) if rows else 0

    def _confirm_file_sent(
        self,
        room_name: str,
        before_seq: int,
        timeout: float | None = None,
    ) -> bool:
        """轮询数据库，确认这次发送真的产生了一条附件消息。

        视频消息的正文里**没有文件名**（只有 ``<videomsg>`` 的 aeskey/md5），
        无法像文件那样按名字匹配，所以只能像图片一样靠「新出现的、自己发出的
        附件类消息」判断。发送闸门保证了同一时刻只有一条附件在发，不会误判。

        返回 False 表示「明确没发出去」；数据库不可用或水位拿不到时返回 True
        （无法确认 ≠ 发送失败，不能因此阻断发送）。
        """
        db = getattr(self._wx, "_db", None)
        if db is None or before_seq < 0:
            return True
        user = self._resolve_db_user(room_name)
        if timeout is None:
            timeout = self.FILE_CONFIRM_TIMEOUT_SECONDS
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                rows = db.get_new_messages(user, since_seq=before_seq, limit=8)
            except Exception as exc:
                logger.debug(f"确认附件落库失败: [{room_name}] {exc}")
                return True
            for row in rows:
                if row.get("sender_id") != 2:
                    continue
                if row.get("type") in self.ATTACHMENT_MSG_TYPES:
                    logger.debug(
                        f"已确认附件落库: [{room_name}] {row.get('type')}"
                    )
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)

    async def send_random_favorite_sticker(
        self,
        room_name: str,
        preferred_only: bool = False,
        limit: int = 3,
        is_group: bool = False,
    ) -> bool:
        """从微信收藏表情中随机点击一个表情，发到「当前打开的会话」。

        不做跨窗口切换：目标不是当前聊天窗口时直接返回 False。
        is_group 仅为 API 兼容保留，不影响发送逻辑。
        """
        if not self._wx or self._status != ConnectionStatus.CONNECTED:
            logger.error("微信未连接，无法发送收藏表情")
            return False
        if self._backend != "wechatauto":
            logger.warning("当前后端不支持收藏表情 UIA 发送，仅 wechatauto 可用")
            return False
        if not self._uia_available:
            logger.debug("当前微信窗口为 OCR 兼容模式，暂无 UIA 收藏表情入口")
            return False
        if not getattr(self._wx, "_gui", None):
            logger.warning("微信 GUI 对象不可用，无法发送收藏表情")
            return False

        return await asyncio.to_thread(
            self._send_random_favorite_sticker_sync,
            room_name,
            preferred_only,
            limit,
            is_group,
        )

    def _send_random_favorite_sticker_sync(
        self,
        room_name: str,
        preferred_only: bool = False,
        limit: int = 3,
        is_group: bool = False,
    ) -> bool:
        """在线程中执行 UIA 点击，调用方负责等待。

        is_group 仅为 API 兼容保留；收藏表情只在当前打开的会话发送，
        目标不是当前窗口时跳过、不切换窗口。
        """
        try:
            from wechatauto.utils.lock import LockManager
        except Exception as e:
            logger.error(f"加载微信自动化锁失败: {e}")
            return False

        with LockManager.acquire():
            gui = self._wx._gui
            try:
                if not gui.ensure_visible():
                    logger.warning("微信窗口不可见，无法发送收藏表情")
                    return False

                uia = gui._get_uia()
                if uia is None:
                    logger.warning("微信 UIA 不可用，无法定位收藏表情")
                    return False
                if hasattr(uia, "ensure_window") and not uia.ensure_window():
                    logger.warning("微信 UIA 窗口未就绪，无法发送收藏表情")
                    return False
                # 收藏表情只在「当前已打开的聊天窗口」发送，不通过 open_chat
                # 跳转到其他窗口（微信风控会把跨窗口跳转识别为风险行为而拒绝）。
                # 目标不是当前会话就直接跳过，绝不切窗口。
                current_chat = uia.current_chat() or ""
                if not self._uia_chat_is_current(current_chat, room_name):
                    logger.debug(
                        f"目标会话 [{room_name}] 不是当前打开的窗口，"
                        f"跳过发送收藏表情（不切换窗口）"
                    )
                    return False

                window = getattr(uia, "_win", None)
                if window is None:
                    logger.warning("UIA 窗口句柄不存在，无法发送收藏表情")
                    return False

                launcher = self._find_sticker_launcher(window)
                if launcher is None:
                    logger.warning("未找到微信输入框的表情按钮")
                    return False
                panel = self._find_sticker_panel(window)
                if panel is None:
                    if not self._click_uia_control(uia, launcher):
                        logger.warning("点击微信表情按钮失败")
                        return False

                    time.sleep(0.8)
                    panel = self._find_sticker_panel(window)
                    if panel is None:
                        logger.warning("表情面板未打开或未被 UIA 暴露")
                        return False

                items = self._find_favorite_items(
                    panel,
                    include_generic=False,
                )
                clicked_favorite_tab = False
                if not items:
                    favorite_tab = self._find_favorite_tab(panel)
                    if favorite_tab is not None:
                        clicked_favorite_tab = self._click_uia_control(
                            uia,
                            favorite_tab,
                        )
                        if clicked_favorite_tab:
                            time.sleep(0.8)
                            panel = self._find_sticker_panel(window) or panel
                            items = self._find_favorite_items(
                                panel,
                                include_generic=True,
                            )
                if not items:
                    logger.warning("收藏表情面板中没有可点击的可见表情")
                    return False

                items.sort(key=_control_bounds)
                if preferred_only:
                    items = items[:max(1, int(limit))]
                chosen = random.choice(items)
                if not self._click_uia_control(uia, chosen):
                    logger.warning("点击收藏表情失败")
                    return False

                time.sleep(0.5)
                logger.info(f"已从收藏表情中随机发送一个表情到 [{room_name}]")
                return True
            except Exception as e:
                logger.error(f"发送收藏表情失败: {e}")
                return False

    @staticmethod
    def _find_sticker_launcher(window):
        """在聊天输入工具栏中定位表情入口按钮。"""
        blocked_classes = (
            "emoticonpanel",
            "emoticongridview",
            "emoticoncontentview",
            "favemoticonitemview",
            "expressioncollectitem",
            "emoticontoolbaritem",
        )
        toolbar_classes = (
            "chatinputtoolbarleftview",
            "chatinputtoolbarrightview",
            "chatinputview",
        )

        def is_launcher(control, allow_class_match: bool = True) -> bool:
            control_class = (getattr(control, "ClassName", "") or "").lower()
            automation_id = (getattr(control, "AutomationId", "") or "").lower()
            name = (getattr(control, "Name", "") or "").strip()
            if any(token in control_class for token in blocked_classes):
                return False
            if _control_bounds(control) is None:
                return False

            haystack = f"{control_class} {automation_id} {name}".lower()
            if "发送表情" in name or name in {"表情", "表情包"}:
                return True
            if "chat_text_emoticon_view" in haystack:
                return True
            return allow_class_match and control_class == "mmui::emoticonview"

        roots = _find_uia_controls(
            window,
            lambda control: any(
                token in (getattr(control, "ClassName", "") or "").lower()
                for token in toolbar_classes
            ),
            max_depth=30,
        )
        roots.append(window)

        for root in roots:
            matches = _find_uia_controls(root, is_launcher, max_depth=16)
            if matches:
                matches.sort(key=lambda control: _control_bounds(control))
                return matches[0]

        exact_matches = _find_uia_controls(
            window,
            lambda control: is_launcher(control, allow_class_match=False),
            max_depth=30,
        )
        if exact_matches:
            exact_matches.sort(key=lambda control: _control_bounds(control))
            return exact_matches[0]
        return None

    @staticmethod
    def _find_sticker_panel(window):
        """定位当前展开的微信表情面板或弹窗。"""
        matches = _find_uia_controls(
            window,
            lambda control: (
                (getattr(control, "ClassName", "") or "").lower()
                in {"mmui::emoticonpanel", "mmui::emoticonpopover"}
                or "emoticon_panel" in (
                    getattr(control, "AutomationId", "") or ""
                ).lower()
            )
            and _control_bounds(control) is not None,
            max_depth=30,
        )
        if matches:
            return matches[0]

        try:
            import uiautomation as auto

            for popup in auto.GetRootControl().GetChildren():
                class_name = (getattr(popup, "ClassName", "") or "").lower()
                if class_name in {
                    "mmui::emoticonpopover",
                    "mmui::emoticonpanel",
                }:
                    return popup
        except Exception:
            pass
        return None

    @staticmethod
    def _find_favorite_tab(panel):
        """定位表情面板中的收藏标签。"""
        def is_favorite_tab(control) -> bool:
            control_class = (getattr(control, "ClassName", "") or "").lower()
            if control_class != "mmui::emoticontoolbaritem":
                return False
            if _control_bounds(control) is None:
                return False
            haystack = (
                f"{getattr(control, 'Name', '') or ''} "
                f"{getattr(control, 'AutomationId', '') or ''}"
            ).lower()
            return (
                "收藏" in haystack
                or "自定义表情" in haystack
                or "fav" in haystack
                or "favorite" in haystack
            )

        matches = _find_uia_controls(panel, is_favorite_tab, max_depth=12)
        return matches[0] if matches else None

    @staticmethod
    def _find_favorite_items(panel, include_generic: bool = False) -> list:
        """收集收藏表情面板内可见、尺寸正常的表情项。"""
        def is_favorite_item(control) -> bool:
            control_class = (getattr(control, "ClassName", "") or "").lower()
            automation_id = (getattr(control, "AutomationId", "") or "").lower()
            if not (
                control_class == "mmui::favemoticonitemview"
                or "favemoticon" in automation_id
                or (
                    include_generic
                    and control_class in {"mmui::emoticonitemview", "mmui::commonemoticonview"}
                )
            ):
                return False

            bounds = _control_bounds(control)
            if bounds is None:
                return False
            _, _, right, bottom = bounds
            left, top, _, _ = bounds
            width, height = right - left, bottom - top
            return 18 <= width <= 220 and 18 <= height <= 220

        return _find_uia_controls(panel, is_favorite_item, max_depth=24)

    @staticmethod
    def _click_uia_control(uia, control) -> bool:
        """优先使用 wechatauto 的真实鼠标点击，失败才调用控件默认点击。"""
        try:
            if hasattr(uia, "_click_ctrl"):
                return bool(uia._click_ctrl(control))
        except Exception:
            pass
        try:
            control.Click()
            return True
        except Exception:
            return False

    async def disconnect(self) -> None:
        """断开微信连接（带超时，避免停止机器人时卡死）"""
        self._running = False
        self._accepting_sends = False
        self._drain_send_queue()
        if self._sender_busy.is_set():
            if not await self._wait_sender_idle(timeout=4.0):
                self.abandon_stuck_sender()
        wx = self._wx
        if wx:
            def _teardown() -> None:
                if self._listen_all_active:
                    try:
                        wx.RemoveListenAll()
                    except Exception:
                        pass
                if self._backend in {"wxauto4", "wechatauto"}:
                    try:
                        wx.StopListening(remove=False)
                    except Exception:
                        pass
                registered_groups = (
                    self._registered_listen_keys_by_group
                    or self._listen_keys_by_group
                )
                for group, listen_key in registered_groups.items():
                    try:
                        if self._backend in {"wxauto4", "wechatauto"}:
                            wx.RemoveListenChat(
                                listen_key,
                                close_window=False,
                            )
                        else:
                            wx.RemoveListenChat(who=group)
                    except Exception:
                        pass
                self._registered_listen_keys_by_group.clear()

            try:
                await asyncio.wait_for(
                    asyncio.to_thread(_teardown),
                    timeout=12.0,
                )
            except asyncio.TimeoutError:
                logger.warning("断开微信监听超时，已放弃等待（不影响重新启动）")
            except Exception as e:
                logger.warning(f"断开微信监听异常: {e}")
        self._listen_all_active = False
        self._status = ConnectionStatus.DISCONNECTED
        logger.info("微信连接已断开")

    def _drain_send_queue(self) -> None:
        """Resolve queued sends as cancelled while the bot is stopping."""
        while True:
            try:
                item = self._send_queue.get_nowait()
            except queue.Empty:
                return
            if item is None:
                continue
            try:
                _, room_name, _, loop, future = item
                self._set_send_result(loop, future, False)
                logger.debug(f"停止时取消排队消息: [{room_name}]")
            except Exception:
                continue

    @property
    def status_info(self) -> dict:
        return {
            "status": self._status.value,
            "target_groups": self.target_groups,
            "listen_private": self.listen_private,
        }
