"""窗口外点击关闭：Windows 全局低级鼠标钩子（WH_MOUSE_LL）。

纯 Qt 拿不到落在其他窗口/桌面上的鼠标事件（模态对话框还会屏蔽父窗口），
因此弹窗打开期间装载全局钩子：鼠标按下且物理坐标落在弹窗窗口矩形外时，
延迟关闭弹窗，并吞掉本次按下（返回非零，不 CallNextHookEx 放行）：
若放行，模态对话框禁用期间的按下会落到被禁用的父窗口，Windows 会以
WM_SETCURSOR / DefWindowProc 调用 MessageBeep(MB_DEFBEEP) 播放默认提示音。
窗口内按下仍照常放行。钩子在弹窗隐藏/关闭时立即卸载。装载失败则保持
原有行为，不影响弹窗本身。
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from functools import lru_cache

from PySide6.QtWidgets import QApplication, QWidget

from src.utils.logger import logger
from src.utils.qt_timers import call_later

_WH_MOUSE_LL = 14
_HC_ACTION = 0
_WM_LBUTTONDOWN = 0x0201
_WM_MBUTTONDOWN = 0x0207
_WM_RBUTTONDOWN = 0x0204
_MOUSE_DOWN_MESSAGES = frozenset({_WM_LBUTTONDOWN, _WM_MBUTTONDOWN, _WM_RBUTTONDOWN})


def _point_outside_rect(point: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    """判断物理屏幕坐标是否落在窗口矩形（left, top, right, bottom）之外。"""
    x, y = point
    left, top, right, bottom = rect
    return x < left or x >= right or y < top or y >= bottom


@lru_cache(maxsize=1)
def _user32():
    """加载钩子与窗口矩形接口，并声明句柄和坐标的原生类型。"""
    user = ctypes.WinDLL("user32", use_last_error=True)
    signatures = (
        ("SetWindowsHookExW", [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong], wintypes.HHOOK),
        ("UnhookWindowsHookEx", [wintypes.HHOOK], wintypes.BOOL),
        ("CallNextHookEx", [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM], ctypes.c_ssize_t),
        ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
    )
    for name, arguments, result in signatures:
        function = getattr(user, name)
        function.argtypes, function.restype = arguments, result
    return user


class OutsideClickWatcher:
    """弹窗打开期间监听窗口外鼠标按下，触发宿主弹窗关闭。"""

    def __init__(self, dialog: QWidget) -> None:
        """保存宿主窗口引用，钩子回调与窗口矩形读取都以它为准。"""
        self._dialog = dialog
        self._hook = None
        self._proc = None

    @property
    def installed(self) -> bool:
        """当前是否已装载全局钩子。"""
        return self._hook is not None

    def start(self) -> bool:
        """装载全局鼠标钩子；非 Windows、已装载或装载失败时不抛异常。"""
        if self._hook is not None or sys.platform != "win32":
            return self._hook is not None
        try:
            app = QApplication.instance()
            if app is None or app.platformName() != "windows":
                return False
            if not self._dialog.winId():
                return False
            user = _user32()
            hook_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
            self._proc = hook_type(self._hook_proc)
            # thread_id=0 表示全局钩子；回调必须在装载期间保持存活。
            hook = user.SetWindowsHookExW(_WH_MOUSE_LL, self._proc, None, 0)
            if not hook:
                raise ctypes.WinError(ctypes.get_last_error())
            self._hook = hook
            return True
        except (AttributeError, OSError, RuntimeError) as error:
            self.stop()
            logger.debug("窗口外点击监听不可用: %s", error)
            return False

    def stop(self) -> None:
        """卸载钩子并释放回调引用，可重复调用。"""
        if self._hook is not None:
            try:
                _user32().UnhookWindowsHookEx(self._hook)
            except (AttributeError, OSError, RuntimeError):
                pass
            self._hook = None
        self._proc = None

    def _window_rect(self) -> tuple[int, int, int, int] | None:
        """读取宿主窗口当前物理像素矩形；无窗口句柄时返回 None。"""
        try:
            hwnd = int(self._dialog.winId() or 0)
        except (RuntimeError, TypeError, ValueError):
            return None
        if not hwnd:
            return None
        frame = wintypes.RECT()
        if not _user32().GetWindowRect(hwnd, ctypes.byref(frame)):
            return None
        return frame.left, frame.top, frame.right, frame.bottom

    def _handle_mouse_down(self, point: tuple[int, int]) -> bool:
        """窗口外按下时延迟关闭弹窗并返回 True；窗口内或无矩形时不处理。"""
        rect = self._window_rect()
        if rect is None or not _point_outside_rect(point, rect):
            return False
        # 钩子回调运行在消息分发中，延迟一帧关闭，避免在回调里重入窗口销毁。
        call_later(0, self._dialog, self._dialog.close)
        return True

    def _hook_proc(self, n_code: int, w_param: int, l_param: int) -> ctypes.c_ssize_t:
        """窗口外按下时安排关闭并吞掉该按下，其余消息放行。"""
        try:
            if n_code == _HC_ACTION and w_param in _MOUSE_DOWN_MESSAGES:
                point = ctypes.cast(l_param, ctypes.POINTER(wintypes.POINT)).contents
                if self._handle_mouse_down((point.x, point.y)):
                    # 已安排延迟关闭：吞掉本次按下（返回非零），不把点击交给被模态
                    # 禁用的父窗口，避免 Windows 默认提示音。后续抬起消息仍放行，
                    # 按钮已释放，不会再触发蜂鸣。
                    return 1
        except (AttributeError, OSError, RuntimeError, ValueError):
            pass
        return _user32().CallNextHookEx(None, n_code, w_param, l_param)


def install_outside_click_close(dialog: QWidget) -> OutsideClickWatcher | None:
    """为弹窗创建窗口外点击监听器并装载；装载失败返回 None。"""
    watcher = OutsideClickWatcher(dialog)
    if watcher.start():
        return watcher
    return None
