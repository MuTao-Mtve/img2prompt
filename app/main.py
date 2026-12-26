# -*- coding: utf-8 -*-
"""后端入口。

界面的壳是 Electron（自带 Chromium，不依赖 Edge / 浏览器）。
Electron 启动时会拉起本文件，本文件负责开一个只监听 127.0.0.1 的小服务，
把端口和口令打到标准输出，Electron 读到之后就把窗口指过去。

单独调试也可以：
    python app\\main.py --serve          # 起服务，打印地址
    python app\\main.py --cli 图片路径    # 不调模型，只解析图片自带的提示词
    python app\\main.py --verify-model 模型目录 哈希清单   # 校验任意模型目录的 SHA-256
"""

import json
import os
import re
import sys
import threading
import time
import traceback

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
# 直接运行 python app\main.py 时，解释器会把 app\ 放在 sys.path[0]，
# 这会遮蔽标准库/第三方库同名模块（曾经导致 app\secrets.py 覆盖标准库
# secrets，使 transformers 无法导入 token_hex）。入口处显式移除。
while _SCRIPT_DIR in sys.path:
    sys.path.remove(_SCRIPT_DIR)

from app import config, server  # noqa: E402

LOG_PATH = os.path.join(APP_DIR, "img2prompt.log")
MAX_LOG_BYTES = 2 * 1024 * 1024

_TOKEN_IN_URL = re.compile(r"(?i)([?&]t=)[0-9a-f]{8,}")
_API_KEY = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


def _redact(text):
    """日志里不留会话 token 或 API Key。"""
    text = _TOKEN_IN_URL.sub(r"\1***", str(text))
    return _API_KEY.sub("sk-***", text)


def log(msg):
    try:
        line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), _redact(msg))
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            try:
                os.replace(LOG_PATH, LOG_PATH + ".1")
            except OSError:
                pass
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _watch_parent():
    """父进程（Electron）一退出，标准输入就会关闭，这时候自己也要退出，
    否则会留下一个孤儿进程占着端口。"""
    try:
        if os.name == 'nt' and not sys.stdin.isatty():
            # Electron supplies a Windows pipe. A blocking CRT read on stdin can stall
            # native extension initialization; probe the pipe without consuming data.
            import ctypes
            import msvcrt
            from ctypes import wintypes
            peek = ctypes.WinDLL('kernel32', use_last_error=True).PeekNamedPipe
            peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
            peek.restype = wintypes.BOOL
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            while peek(handle, None, 0, None, None, None):
                time.sleep(0.25)
        else:
            sys.stdin.read()
    except Exception:
        pass
    os._exit(0)


def serve():
    cfg = config.load()
    token = os.urandom(12).hex()
    try:
        # 直接绑定 0 端口拿到真实端口，消除"先探测再绑定"的窗口期竞态。
        httpd = server.start(0, token, cfg)
    except Exception as e:
        log("服务启动失败: %s" % e)
        print("ERROR " + str(e), flush=True)
        return 1
    port = httpd.server_address[1]

    threading.Thread(target=_watch_parent, daemon=True).start()
    # Electron 就靠这一行知道地址；前面加 READY 方便识别
    print("READY " + json.dumps({"port": port, "token": token}), flush=True)
    log("服务已启动 port=%d" % port)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    try:
        httpd.shutdown()
    except Exception:
        pass
    return 0


def run_cli(path):
    """命令行模式，排查问题用。"""
    from app import analyze
    cfg = config.load()
    data = open(path, "rb").read()
    print(json.dumps(analyze.analyze(data, cfg, force_model=False),
                     ensure_ascii=False, indent=2))


_VERIFY_USAGE = "用法：python app\\main.py --verify-model <模型目录> <哈希清单>"


def verify_model(model_dir, manifest_path):
    """按哈希清单校验任意模型目录；输出 {ok, problems}，返回 0/1。"""
    from app import model_integrity
    ok, problems = model_integrity.verify_directory(model_dir, manifest_path)
    print(json.dumps({"ok": ok, "problems": problems}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--serve":
        return serve()
    if len(sys.argv) >= 2 and sys.argv[1] == "--verify-model":
        if len(sys.argv) != 4:
            print(_VERIFY_USAGE)
            return 2
        return verify_model(sys.argv[2], sys.argv[3])
    if len(sys.argv) >= 3 and sys.argv[1] == "--cli":
        run_cli(sys.argv[2])
        return 0
    # 直接双击跑（没带参数）时也按服务模式起，方便排查
    return serve()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        msg = "程序出错了：\n\n" + traceback.format_exc()[-1500:]
        log(msg)
        print("ERROR " + msg.replace("\n", " "), flush=True)
        sys.exit(1)
