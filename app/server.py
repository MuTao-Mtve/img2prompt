# -*- coding: utf-8 -*-
"""本地小服务：给界面提供数据，只监听 127.0.0.1，外部访问不到。

安全约束（对应安全审计报告）：
* 除 GET/POST ``/api/ping`` 外的所有接口都要校验 ``X-Token``；
* 校验 ``Host``/``Origin``/``Sec-Fetch-Site``，阻断 DNS 重绑定；
* 请求体有大小上限，鉴权失败/超限/格式错误一律断开连接，避免残留 body 被
  当成下一条请求解析；
* 静态文件只提供白名单文件，路径经 ``realpath`` 校验；
* ``/api/detect`` 只有地址与已保存地址完全一致时才复用已保存密钥；
* ``/api/import_config`` 只读受控目录里的 JSON/TXT，不回传明文密钥；
* 连接数与处理线程有上限，出错不打印 traceback。
"""

import base64
import hmac
import json
import os
import posixpath
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import adapters, analyze, config, generation, llm, modelscan

UI_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui")
MAX_BODY = 64 * 1024 * 1024
MAX_STATIC = 8 * 1024 * 1024
MAX_CONNECTIONS = 16
MAX_IMPORT_PENDING = 8
IMPORT_TTL = 600
STATIC_FILES = frozenset({"index.html", "app.js", "style.css", "startup.css", "icon.svg"})
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
SIGNUP_HOSTS = frozenset(
    urllib.parse.urlsplit(p["signup"]).hostname
    for p in config.CLOUD_PRESETS.values() if p.get("signup")
)

_content_types = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
}


def _is_blank_text(value):
    """None / 非字符串 / 纯空白都视为空。"""
    return not (isinstance(value, str) and value.strip())


class _BadRequest(Exception):
    """请求格式不对（400）。"""


class _TooLarge(Exception):
    """请求体超过上限（413）。"""


class State:
    token = ""
    last_ping = 0.0
    ping_count = 0
    cfg = None
    pending = {}
    pending_lock = threading.Lock()


def _remember_import(base_url, api_key):
    """把导入配置里的密钥暂存在服务端内存，返回一次性句柄。"""
    now = time.time()
    with State.pending_lock:
        for key in [k for k, v in State.pending.items() if v["expires"] <= now]:
            State.pending.pop(key, None)
        while len(State.pending) >= MAX_IMPORT_PENDING:
            State.pending.pop(next(iter(State.pending)))
        token = os.urandom(9).hex()
        State.pending[token] = {
            "base": llm.normalize_base(base_url),
            "key": api_key,
            "expires": now + IMPORT_TTL,
        }
    return token


def _take_import(token, base_url):
    """取出一次性导入句柄；地址不匹配或已过期时返回空串。"""
    if not isinstance(token, str) or not token or len(token) > 64:
        return ""
    with State.pending_lock:
        item = State.pending.get(token)
        if not item or item["expires"] <= time.time():
            State.pending.pop(token, None)
            return ""
        if llm.normalize_base(base_url) != item["base"]:
            return ""
        State.pending.pop(token, None)
        return item["key"]


class Handler(BaseHTTPRequestHandler):
    server_version = "Img2Prompt"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # 空闲连接/慢速请求最多占用 30 秒，避免无超时线程堆积。
    timeout = 30

    def version_string(self):
        return self.server_version

    # ---------- 基础工具 ----------
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            self.close_connection = True

    def _not_found(self):
        self._send(404, "文件不存在", "text/plain; charset=utf-8")

    def _origin_ok(self):
        """只接受应用自己的 Host/Origin，阻断 DNS 重绑定和跨站请求。"""
        port = self.server.server_address[1]
        hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port, "[::1]:%d" % port}
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in hosts:
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in {"http://" + h for h in hosts}:
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site in ("cross-site", "same-site"):
            return False
        return True

    def _auth_ok(self):
        token = State.token
        if not token:
            return False
        supplied = self.headers.get("X-Token") or ""
        return hmac.compare_digest(supplied, token)

    def _reject(self, code, message):
        self.close_connection = True
        return self._send(code, {"ok": False, "error": message})

    def _read_json(self):
        """读取并解析 JSON 对象；任何异常都会让连接关闭，避免 body 残留。"""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise _BadRequest("不支持分块请求")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None or raw_length == "":
            # 无法确认请求体长度时不再复用连接，避免 body 残留影响下一条请求。
            self.close_connection = True
            return {}
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self.close_connection = True
            raise _BadRequest("请求长度不对") from None
        if length < 0:
            self.close_connection = True
            raise _BadRequest("请求长度不对")
        if length > MAX_BODY:
            self.close_connection = True
            raise _TooLarge("请求太大")
        if length == 0:
            return {}
        data = self.rfile.read(length)
        if len(data) != length:
            self.close_connection = True
            raise _BadRequest("请求不完整")
        if not data.strip():
            return {}
        try:
            body = json.loads(data.decode("utf-8"))
        except Exception:
            self.close_connection = True
            raise _BadRequest("请求格式不对") from None
        if not isinstance(body, dict):
            self.close_connection = True
            raise _BadRequest("请求格式不对")
        return body

    # ---------- 路由 ----------
    def do_GET(self):
        if not self._origin_ok():
            return self._reject(403, "来源不对")
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/"):
            return self._get_api(path)
        return self._serve_static(path)

    def do_POST(self):
        if not self._origin_ok():
            return self._reject(403, "来源不对")
        path = urllib.parse.urlparse(self.path).path
        if not path.startswith("/api/"):
            self.close_connection = True
            return self._send(404, {"ok": False, "error": "not found"})
        if path == "/api/ping":
            # ping 不需要 token，也不读取请求体；关闭连接避免 body 残留。
            self.close_connection = True
            State.last_ping = time.time()
            State.ping_count += 1
            return self._send(200, {"ok": True})
        if not self._auth_ok():
            return self._reject(403, "口令不对")
        try:
            body = self._read_json()
        except _TooLarge as exc:
            return self._send(413, {"ok": False, "error": str(exc)})
        except _BadRequest as exc:
            return self._send(400, {"ok": False, "error": str(exc)})

        try:
            if path == "/api/activate-model":
                with self.server.config_lock:
                    result = self._activate_model(body)
                return self._send(200, result)
            if path == "/api/config":
                with self.server.config_lock:
                    return self._send(200, self._save_config(body))
            if path == "/api/model-options":
                provider, base, model = (body.get(k) for k in ("provider", "base_url", "model"))
                config.profile_key(provider, base, model)
                return self._send(200, {"ok": True,
                                        "capabilities": generation.capabilities(base, model),
                                        "options": config.model_options(State.cfg, provider, base, model)})
            if path == "/api/detect":
                return self._send(200, self._detect(body))
            if path == "/api/scan_local":
                return self._send(200, self._scan_local())
            if path == "/api/adapters/register":
                return self._send(200, self._register_adapter(body))
            if path == "/api/setup_local_file":
                return self._send(200, modelscan.setup_local_file(body.get("path")))
            if path == "/api/scan":
                return self._send(200, {"ok": True, "found": modelscan.scan_all()})
            if path == "/api/inspect_model":
                return self._send(200, modelscan.inspect_file(body.get("path")))
            if path == "/api/import_config":
                result = modelscan.import_config(path=body.get("path"), text=body.get("text"))
                if result.get("ok"):
                    key = result.pop("_api_key", "")
                    if key:
                        result["import_id"] = _remember_import(result.get("base_url", ""), key)
                    result["has_key"] = bool(key)
                return self._send(200, result)
            if path == "/api/import_gguf":
                return self._send(200, modelscan.ollama_import(
                    body.get("path"), body.get("name") or ""))
            if path == "/api/analyze":
                return self._send(200, self._analyze(body))
            if path == "/api/open_url":
                return self._send(200, self._open_url(body))
            return self._send(404, {"ok": False, "error": "not found"})
        except (ValueError, llm.LLMError) as exc:
            return self._send(400, {"ok": False, "error": str(exc)})
        except Exception:
            # 不把异常类型/路径/内部信息回显给调用方。
            return self._send(500, {"ok": False, "error": "服务器内部错误"})

    def _get_api(self, path):
        if path == "/api/ping":
            State.last_ping = time.time()
            return self._send(200, {"ok": True})
        if path in ("/api/config", "/api/state"):
            if not self._auth_ok():
                return self._reject(403, "口令不对")
            cfg = State.cfg if isinstance(State.cfg, dict) else config.DEFAULTS
            if path == "/api/config":
                return self._send(200, {"ok": True, "config": config.public_view(cfg)})
            return self._send(200, {"ok": True, "config": config.public_view(cfg),
                                    "pings": State.ping_count,
                                    "fields": [{"key": k, "label": l, "hint": p}
                                               for k, l, p in analyze.FIELDS]})
        return self._send(404, {"ok": False, "error": "not found"})

    # ---------- 静态文件 ----------
    def _serve_static(self, path):
        if path in ("/", "/index.html"):
            rel = "index.html"
        elif path.startswith("/static/"):
            rel = posixpath.normpath(path[len("/static/"):])
        else:
            return self._not_found()
        # 精确白名单：不做任意路径映射，junction/兄弟目录都无法越过。
        if rel not in STATIC_FILES:
            return self._not_found()
        root = os.path.realpath(UI_DIR)
        full = os.path.realpath(os.path.join(root, rel))
        try:
            if os.path.commonpath([root, full]) != root:
                return self._not_found()
        except ValueError:
            return self._not_found()
        if not os.path.isfile(full):
            return self._not_found()
        try:
            if os.path.getsize(full) > MAX_STATIC:
                return self._send(413, "文件太大", "text/plain; charset=utf-8")
            with open(full, "rb") as f:
                data = f.read(MAX_STATIC + 1)
        except OSError:
            return self._not_found()
        if len(data) > MAX_STATIC:
            return self._send(413, "文件太大", "text/plain; charset=utf-8")
        ext = os.path.splitext(full)[1].lower()
        self._send(200, data, _content_types.get(ext, "application/octet-stream"))

    # ---------- 业务 ----------
    @staticmethod
    def _slot_dict(body, slot):
        incoming = body.get(slot)
        if incoming is None:
            return None
        if not isinstance(incoming, dict):
            raise ValueError("配置格式不对。")
        return incoming

    def _check_slot_text(self, incoming):
        for key in ("base_url", "model", "api_key", "preset"):
            value = incoming.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError("配置字段 %s 格式不对。" % key)
            if len(value) > 4096:
                raise ValueError("配置字段 %s 太长。" % key)

    def _updated_config(self, body):
        cur = json.loads(json.dumps(State.cfg or config.DEFAULTS))
        cur.pop("presets", None)
        for slot in ("local", "cloud"):
            incoming = self._slot_dict(body, slot)
            if incoming is None:
                continue
            self._check_slot_text(incoming)
            target = cur.setdefault(slot, {})
            if not isinstance(target, dict):
                target = cur[slot] = {}
            incoming_base = incoming.get("base_url")
            if isinstance(incoming_base, str) and (
                    llm.normalize_base(incoming_base) != llm.normalize_base(target.get("base_url", ""))):
                target["api_key"] = ""
            for key, value in incoming.items():
                if key == "has_key":
                    continue
                if key == "from_env":
                    if not isinstance(value, str) or value not in modelscan.ENV_KEYS:
                        raise ValueError("不支持的环境变量。")
                    env_value = os.environ.get(value) or ""
                    if not env_value:
                        raise ValueError("环境变量 %s 没有值。" % value)
                    target["api_key"] = env_value
                    continue
                if key not in ("base_url", "model", "api_key", "preset"):
                    continue
                if key == "api_key":
                    if value is None:
                        continue
                    if value.startswith("*"):   # 界面回传的打码值：沿用已保存密钥
                        continue
                target[key] = value
        if "provider" in body:
            if body["provider"] not in ("local", "cloud"):
                raise ValueError("请选择本机模型或云端模型。")
            cur["provider"] = body["provider"]
        if "startup_mode" in body:
            value = body["startup_mode"]
            if not isinstance(value, str) or value not in config.STARTUP_MODES:
                raise ValueError("启动方式必须是 %s 之一。"
                                 % "、".join(config.STARTUP_MODES))
            cur["startup_mode"] = value
        if "auto_analyze" in body:
            if not isinstance(body["auto_analyze"], bool):
                raise ValueError("自动反推设置格式不对。")
            cur["auto_analyze"] = body["auto_analyze"]
        for key, low, high in (("max_edge", 256, 4096), ("timeout", 1, 600)):
            if key in body:
                value = body[key]
                if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                    raise ValueError("%s 必须是 %d 到 %d 之间的整数。" % (key, low, high))
                cur[key] = value
        if "theme" in body:
            if body["theme"] not in ("auto", "light", "dark"):
                raise ValueError("主题设置不对。")
            cur["theme"] = body["theme"]
        if "last_dir" in body:
            if not isinstance(body["last_dir"], str) or len(body["last_dir"]) > 4096:
                raise ValueError("最近目录格式不对。")
            cur["last_dir"] = body["last_dir"]
        if "model_options" in body:
            provider = cur.get("provider")
            selected = cur.get(provider) or {}
            base, model = selected.get("base_url"), selected.get("model")
            identity = config.profile_key(provider, base, model)
            options = generation.validate_options(base, model, body["model_options"])
            profiles = cur.setdefault("model_profiles", {})
            if not isinstance(profiles, dict):
                profiles = cur["model_profiles"] = {}
            if options:
                profiles[identity] = options
            else:
                profiles.pop(identity, None)
        import_id = body.get("import_id")
        if import_id is not None:
            if not isinstance(import_id, str) or len(import_id) > 64:
                raise ValueError("导入句柄格式不对。")
            cloud = cur.get("cloud")
            if cur.get("provider") == "cloud" and isinstance(cloud, dict) and not cloud.get("api_key"):
                key = _take_import(import_id, cloud.get("base_url", ""))
                if key:
                    cloud["api_key"] = key
        return cur

    def _commit_config(self, cur):
        State.cfg = config.save(cur)
        return {"ok": True, "config": config.public_view(State.cfg)}

    def _save_config(self, body):
        return self._commit_config(self._updated_config(body))

    def _scan_local(self):
        """本机模型扫描 + 外挂适配器扫描；任一侧出错都不让整个接口 500。"""
        try:
            result = modelscan.scan_local()
        except Exception:
            # 本机扫描异常同样不应把整个接口变成 500。
            result = {"ok": True, "models": [], "files": []}
        if not isinstance(result, dict):
            result = {"ok": True, "models": [], "files": []}
        try:
            discovered = adapters.scan()
            adapter_models = discovered.get("models") if isinstance(discovered, dict) else []
            adapter_list = discovered.get("adapters") if isinstance(discovered, dict) else []
            if not isinstance(adapter_models, list):
                adapter_models = []
            if not isinstance(adapter_list, list):
                adapter_list = []
        except Exception:
            # 外挂适配器扫描失败不能拖垮原有的本机模型扫描。
            adapter_models, adapter_list = [], []
        models = result.get("models")
        if not isinstance(models, list):
            models = []
        # workspace_default 的适配器模型置顶；其它适配器模型追加在原有本机
        # 模型之后，保持原有顺序稳定。
        priority = [item for item in adapter_models
                    if isinstance(item, dict) and item.get("workspace_default")]
        rest = [item for item in adapter_models
                if not (isinstance(item, dict) and item.get("workspace_default"))]
        result["models"] = priority + models + rest
        result["adapters"] = adapter_list
        return result

    def _register_adapter(self, body):
        """添加外挂模型目录；任何失败都走 200 + {ok:false,error}，不抛 500。"""
        adapter_id = body.get("adapter_id")
        path = body.get("path")
        if not isinstance(adapter_id, str) or not isinstance(path, str):
            return {"ok": False, "error": "adapter_id 和 path 必须是文本。"}
        try:
            result = adapters.register(adapter_id, path)
        except Exception:
            result = None
        if not isinstance(result, dict):
            return {"ok": False, "error": "添加模型目录失败，请稍后再试。"}
        return result

    def _default_local_model(self):
        """为空的 local 槽位从已安装外挂适配器里选默认模型。

        优先 ``workspace_default``；否则仅在适配器模型恰好只有 1 个时选它；
        没有候选或候选不唯一时抛中文 ValueError。核心不内置任何具体模型名。
        """
        try:
            discovered = adapters.scan()
            models = discovered.get("models") if isinstance(discovered, dict) else []
        except Exception:
            models = []
        if not isinstance(models, list):
            models = []
        usable = [item for item in models
                  if isinstance(item, dict)
                  and isinstance(item.get("base_url"), str) and item.get("base_url")
                  and isinstance(item.get("model"), str) and item.get("model")]
        chosen = next((item for item in usable
                       if item.get("workspace_default") is True), None)
        if chosen is None and len(usable) == 1:
            chosen = usable[0]
        if chosen is None:
            raise ValueError("还没有可用的本机模型。请先在模型设置中选择或添加本机模型。")
        return chosen["base_url"], chosen["model"]

    def _activate_model(self, body):
        provider = body.get("provider")
        if provider not in ("local", "cloud"):
            raise ValueError("请选择本机模型或云端模型。")
        allowed = {provider, "provider", "startup_mode", "auto_analyze", "model_options", "import_id"}
        cur = self._updated_config({k: v for k, v in body.items() if k in allowed})
        selected = cur[provider]
        base, model = selected.get("base_url"), selected.get("model")
        if provider == "local" and _is_blank_text(base) and _is_blank_text(model):
            # 新安装/默认配置的 local 是空的：用适配器扫描结果自动选默认本机模型。
            # 选择结果写入待提交的 cur；加载失败不会落盘。
            try:
                base, model = self._default_local_model()
            except ValueError as exc:
                return {"ok": False, "error": "本机模型加载失败：%s" % exc}
            cur["local"]["base_url"] = base
            cur["local"]["model"] = model
            cur["local"]["api_key"] = ""
        config.profile_key(provider, base, model)
        if provider == "local":
            try:
                normalized = llm.normalize_base(base)
                if adapters.base_id(normalized):
                    # 外挂适配器：由运行时加载模型；失败时不落盘。
                    adapters.load(base, model)
                else:
                    # 外部本机服务可能仅列出已安装模型。一次最短的生成请求会等待选定模型载入。
                    llm.prepare_local_model(base, selected.get("api_key", ""), model,
                                            int(cur["timeout"]))
                    # 新模型就绪后再释放旧的外挂模型；新加载失败不会动旧的。
                    adapters.unload_all()
            except Exception as exc:
                return {"ok": False, "error": "本机模型加载失败：%s" % exc}
        else:
            try:
                llm.validate_base_url(base, cloud=True)
            except llm.LLMError as exc:
                # 先校验再落盘，避免把不可信地址保存成"已配置"。
                return {"ok": False, "error": str(exc)}
            # 云端连接校验成功后再释放本机外挂模型。
            adapters.unload_all()
        return self._commit_config(cur)

    def _detect(self, body):
        slot = body.get("slot")
        if slot not in ("local", "cloud"):
            raise ValueError("请选择本机或云端连接。")
        base = body.get("base_url")
        if not isinstance(base, str):
            raise ValueError("服务地址格式不对。")
        base = base.strip()
        key = body.get("api_key")
        if key is None:
            key = ""
        if not isinstance(key, str):
            raise ValueError("API Key 格式不对。")
        saved = State.cfg.get(slot) if isinstance(State.cfg, dict) else None
        saved = saved if isinstance(saved, dict) else {}
        use_saved = bool(body.get("use_saved_key")) or key.startswith("*")
        if use_saved:
            if not saved.get("api_key"):
                return {"ok": False, "error": "没有可复用的已保存 Key，请重新填写。", "models": []}
            if llm.normalize_base(base) != llm.normalize_base(saved.get("base_url", "")):
                return {"ok": False,
                        "error": "服务地址已更改，请重新填写 API Key 后再检测。", "models": []}
            key = saved["api_key"]
        try:
            llm.validate_base_url(base, cloud=(slot == "cloud"))
        except llm.LLMError as exc:
            return {"ok": False, "error": str(exc), "models": []}
        try:
            models = llm.list_models(base, key, timeout=10, cloud=(slot == "cloud"))
        except llm.LLMError as exc:
            return {"ok": False, "error": str(exc), "models": []}
        except Exception:
            return {"ok": False, "error": "检测失败，请检查服务地址与网络。", "models": []}
        if not models:
            return {"ok": False, "error": "连上了，但这个服务没返回任何模型名。", "models": []}
        return {"ok": True, "models": models, "base_url": llm.normalize_base(base)}

    def _open_url(self, body):
        url = body.get("url")
        if not isinstance(url, str) or len(url) > 2048:
            raise ValueError("地址格式不对。")
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme != "https" or parts.hostname not in SIGNUP_HOSTS
                or parts.username or parts.password):
            return {"ok": False, "error": "只允许打开内置服务商的官网地址。"}
        starter = getattr(os, "startfile", None)
        if starter:
            starter(url)
        return {"ok": True}

    def _analyze(self, body):
        raw = body.get("data")
        if not isinstance(raw, str) or not raw:
            return {"ok": False, "error": "没有收到图片数据。"}
        if raw.lstrip().startswith("data:"):
            if "," not in raw:
                return {"ok": False, "error": "图片数据解不开。"}
            raw = raw.split(",", 1)[1]
        try:
            data = base64.b64decode(raw, validate=True)
        except Exception:
            return {"ok": False, "error": "图片数据解不开。"}
        if len(data) < 64:
            return {"ok": False, "error": "图片数据是空的。"}
        return analyze.analyze(data, State.cfg)


class _Server(ThreadingHTTPServer):
    """带连接数上限、静默错误处理的本地服务。"""

    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, address, handler, config_lock):
        self.config_lock = config_lock
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, handler)

    def server_bind(self):
        # Windows 上 SO_REUSEADDR 语义宽松，改用独占绑定避免端口被抢占。
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # 断连/畸形请求不打印 traceback，避免 stderr 洪泛与日志膨胀。
        pass


def start(port, token, cfg):
    State.token = token
    State.cfg = cfg
    State.last_ping = 0.0      # 必须是 0：页面还没报到，不能当成"刚ping过"
    State.ping_count = 0
    httpd = _Server(("127.0.0.1", port), Handler, threading.Lock())
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd
