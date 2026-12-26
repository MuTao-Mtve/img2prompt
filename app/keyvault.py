# -*- coding: utf-8 -*-
"""按当前 Windows 用户加密 API Key（DPAPI）。

配置里不再保存明文字符串，只保存 ``dpapi:<base64>``。DPAPI 的密钥绑定当前
用户账户，其他本地账户即使读到 config.json 也无法解密。非 Windows 或调用
失败时回退为明文，保证程序仍可运行（此时由使用说明中的 ACL 加固兜底）。
"""

import base64
import ctypes
import os

PREFIX = "dpapi:"
_CONFIGURE = False


class _Blob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _blob(data):
    if not data:
        return _Blob(0, None), None
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


def _api():
    global _CONFIGURE
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not _CONFIGURE:
        blob_ptr = ctypes.POINTER(_Blob)
        crypt32.CryptProtectData.argtypes = [
            blob_ptr, ctypes.c_wchar_p, blob_ptr, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_uint32, blob_ptr,
        ]
        crypt32.CryptProtectData.restype = ctypes.c_int
        crypt32.CryptUnprotectData.argtypes = [
            blob_ptr, ctypes.POINTER(ctypes.c_wchar_p), blob_ptr, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_uint32, blob_ptr,
        ]
        crypt32.CryptUnprotectData.restype = ctypes.c_int
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        _CONFIGURE = True
    return crypt32, kernel32


def _free(kernel32, blob):
    if blob.pbData:
        kernel32.LocalFree(ctypes.cast(blob.pbData, ctypes.c_void_p))


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def protect(text):
    """返回 ``dpapi:...``；无法加密时返回空字符串，由调用方决定是否回退。"""
    if os.name != "nt" or not isinstance(text, str) or not text or is_encrypted(text):
        return ""
    try:
        crypt32, kernel32 = _api()
        source, _keep = _blob(text.encode("utf-8"))
        result = _Blob()
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result))
        if not ok:
            return ""
        try:
            raw = ctypes.string_at(result.pbData, result.cbData)
        finally:
            _free(kernel32, result)
        return PREFIX + base64.b64encode(raw).decode("ascii")
    except Exception:
        return ""


def unprotect(value):
    """解密 ``dpapi:...``；无法解密（换了用户/机器）时返回空字符串。"""
    if not is_encrypted(value):
        return value
    if os.name != "nt":
        return ""
    try:
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
        crypt32, kernel32 = _api()
        source, _keep = _blob(raw)
        result = _Blob()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result))
        if not ok:
            return ""
        try:
            data = ctypes.string_at(result.pbData, result.cbData)
        finally:
            _free(kernel32, result)
        return data.decode("utf-8")
    except Exception:
        return ""
