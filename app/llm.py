# -*- coding: utf-8 -*-
"""模型接入层。

本机的 Ollama / LM Studio / vLLM，和云端的通义、智谱、硅基流动、OpenAI，
都说同一套 "OpenAI 兼容" 协议，所以这里只写一个客户端，全都能接；
Anthropic（Claude）官方 Messages API 单独走一个原生路由。

安全边界（对应安全审计报告 H-2 / H-4 / M-10）：
* 地址只接受 http/https，file/ftp/data 等一律拒绝；http 仅限本机回环；
* 云端地址会先解析主机名，回环/私网/链路本地/保留地址（含云元数据）直接拒绝；
* 重定向只跟随同源、最多 3 次；跨源重定向直接失败，绝不转发 Authorization；
* 响应最多读 MAX_RESPONSE_BYTES，错误信息不回显上游响应体。
"""

import base64
import http.client
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

from . import adapters
from .generation import generation_fields, validate_options

# 单次模型响应的读取上限：正常答复最多几百 KB，更大的响应一律按异常处理。
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

# 最多跟随多少次（同源）重定向。
MAX_REDIRECTS = 3

# Anthropic 官方 Messages API 使用独立于 OpenAI 的请求格式与鉴权头。
_ANTHROPIC_HOST = "api.anthropic.com"
_ANTHROPIC_VERSION = "2023-06-01"
# 只接受分析流程实际会生成的几类图片 data URL；只把 base64 部分交给上游。
_ANTHROPIC_IMAGE_DATA_URL = re.compile(
    r"data:(image/(?:jpeg|png|gif|webp));base64,([A-Za-z0-9+/]+={0,2})")
# 请求头名称必须符合 RFC 7230 的 token 形式，避免 urllib 接受分隔符或换行。
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

# 云厂商的元数据/内部服务地址，任何模型地址都不允许指向它们。
_METADATA_IPS = frozenset({
    "169.254.169.254",   # AWS / GCP / Azure / 阿里云等通用的实例元数据地址
    "169.254.170.2",     # AWS ECS 容器凭证地址
    "100.100.100.200",   # 阿里云元数据
    "168.63.129.16",     # Azure 平台内部地址
    "fd00:ec2::254",     # AWS IPv6 元数据
})
_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.goog"})


class LLMError(Exception):
    """带人话说明的模型调用错误。"""


def normalize_base(base_url):
    """把用户填的各种地址规整成 .../v1 形式的根地址。"""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.lower().startswith("adapter://"):
        # 外挂适配器走核心内部协议，不是 HTTP 服务：只去尾部 /，绝不追加 /v1。
        return base
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    parts = urllib.parse.urlparse(base)
    if parts.path in ("", "/"):
        base += "/v1"
    return base


# ---------------------------------------------------------------------------
# 地址校验：只允许可信的 http/https 目标，防 SSRF 与云元数据访问
# ---------------------------------------------------------------------------
def _ip_literal(host):
    """把主机名按 IP 字面量解析；不是 IP 时返回 None。"""
    text = (host or "").strip("[]")
    if not text:
        return None
    try:
        return ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None


def _is_loopback_host(host):
    """主机名/IP 是否指向本机回环（含 IPv4-mapped 的 ::ffff:127.0.0.1）。"""
    name = (host or "").rstrip(".").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    addr = _ip_literal(name)
    if addr is None:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def _is_loopback_url(url):
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return _is_loopback_host(parts.hostname or "")


def _blocked_address(addr, cloud):
    """判断地址是否属于禁止访问的网段（IPv4-mapped IPv6 会拆开再看一次）。"""
    candidates = [addr]
    if addr.version == 6 and addr.ipv4_mapped is not None:
        candidates.append(addr.ipv4_mapped)
    for item in candidates:
        if str(item).lower() in _METADATA_IPS:
            return True
        if item.is_link_local or item.is_unspecified or item.is_multicast:
            return True
        if item.version == 6 and item.is_site_local:
            return True
        # 云端地址不允许连本机或内网；本机（cloud=False）服务则允许。
        if cloud:
            if item.is_loopback or item.is_private or item.is_reserved:
                return True
        elif item.is_loopback or item.is_private:
            # IPv6 的 ::1 同时带 reserved 标记，先按回环放行（本机服务允许回环）。
            continue
        elif item.is_reserved:
            return True
    return False


def _resolve_host(host, port):
    """把主机名解析成 IP 列表；解析失败按不可信地址处理（宁可拒绝）。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise LLMError("无法解析模型服务地址的主机名，请检查网络或地址是否正确。") from None
    addresses = []
    for info in infos:
        try:
            addresses.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
        except (IndexError, ValueError):
            continue
    if not addresses:
        raise LLMError("无法解析模型服务地址的主机名，请检查网络或地址是否正确。")
    return addresses


def validate_base_url(base_url, *, cloud=False):
    """校验并规整模型服务地址；不合法一律抛 LLMError。

    cloud=True 时解析主机名，拒绝回环/私网/链路本地/保留地址，
    防止借"云端地址"访问内网或云元数据（SSRF）。cloud=False 用于本机服务，
    允许回环与私网，但链路本地和元数据地址仍然拒绝。
    外挂适配器（adapter://）只允许 cloud=False 的本机槽位，且这里只校验格式
    （是否已安装留到 load 时判断）。旧地址的迁移由适配器声明的 legacy 规则处理。
    """
    if not isinstance(base_url, str):
        raise LLMError("模型服务地址必须是文本。")
    if not base_url.strip():
        raise LLMError("还没填模型服务地址。")
    for ch in base_url:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f:
            raise LLMError("模型服务地址不能包含空白或控制字符。")
    # "?" 和 "#" 会被拼在自动追加的 /models、/chat/completions 后面，
    # 从而把请求路径/查询串改成任意值（审计报告 H-4），这里直接拒绝。
    if "?" in base_url or "#" in base_url:
        raise LLMError("模型服务地址不能带查询参数或 # 片段。")
    if "\\" in base_url:
        raise LLMError("模型服务地址不能包含反斜杠。")
    base = normalize_base(base_url)
    if not base:
        raise LLMError("还没填模型服务地址。")
    if base.lower().startswith("adapter://"):
        # 外挂适配器只在本机运行，绝不能作为云端地址；这里只校验格式，
        # 是否已安装/能否加载留到真正 load 时再判断。
        if cloud:
            raise LLMError("外挂适配器只能用于本机模型，不能作为云端地址。")
        adapter_id = adapters.base_id(base)
        if adapter_id is None:
            raise LLMError("外挂适配器地址格式不对，应为 adapter://<适配器 id>"
                           "（id 由小写字母、数字、下划线和连字符组成）。")
        return "adapter://" + adapter_id
    try:
        parts = urllib.parse.urlsplit(base)
        port = parts.port
    except ValueError:
        raise LLMError("模型服务地址格式不对。") from None
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise LLMError("模型服务地址必须以 http:// 或 https:// 开头。")
    host = parts.hostname or ""
    if not host:
        raise LLMError("模型服务地址里没有主机名。")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise LLMError("模型服务地址不能包含用户名或密码。")
    if scheme == "http" and not _is_loopback_host(host):
        raise LLMError("http 地址只允许本机回环（localhost / 127.0.0.1）；"
                       "其它地址请改用 https。")
    if host.rstrip(".").lower() in _METADATA_HOSTS:
        raise LLMError("这个地址指向云厂商的元数据服务，已拒绝。")
    if cloud:
        literal = _ip_literal(host)
        addresses = [literal] if literal is not None else _resolve_host(host, port)
        for address in addresses:
            if _blocked_address(address, cloud=True):
                raise LLMError("云端模型地址不能指向本机、内网或链路本地地址。")
    else:
        literal = _ip_literal(host)
        if literal is not None and _blocked_address(literal, cloud=False):
            raise LLMError("这个地址指向链路本地或云元数据地址，已拒绝。")
    return base


# ---------------------------------------------------------------------------
# HTTP 请求：同源重定向、回环禁代理、响应大小上限
# ---------------------------------------------------------------------------
def _origin_of(url):
    """返回 (scheme, host, port) 三元组，port 缺省按协议补 80/443。"""
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """只跟随同源重定向；跨源一律失败，绝不把 Authorization 带到别处。"""

    def __init__(self, origin):
        super().__init__()
        self._origin = origin
        self._count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _origin_of(newurl)
        except ValueError:
            raise LLMError("模型服务返回了不合法的重定向地址，已停止。") from None
        if target != self._origin:
            raise LLMError("模型服务把请求重定向到了其它地址，已拒绝（不转发密钥）。")
        self._count += 1
        if self._count > MAX_REDIRECTS:
            raise LLMError("模型服务的重定向次数过多，已停止。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener(url):
    handlers = [_SameOriginRedirectHandler(_origin_of(url))]
    if _is_loopback_url(url):
        # 回环请求不能被系统代理接管，否则本机服务的密钥可能发给代理。
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _clean_extra_headers(extra_headers):
    """校验调用方附加的请求头，阻断 CR/LF 注入、非法字符与异常长度。"""
    if extra_headers is None:
        return {}
    if not isinstance(extra_headers, dict):
        raise LLMError("请求头格式不对。")
    clean = {}
    for name, value in extra_headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise LLMError("请求头名称和值必须是文本。")
        if not name or len(name) > 128 or not _HEADER_NAME.fullmatch(name):
            raise LLMError("请求头名称不合法。")
        if len(value) > 8192:
            raise LLMError("请求头内容过长。")
        if any(ord(ch) < 0x20 or ord(ch) > 0x7e for ch in value):
            raise LLMError("请求头内容不能包含控制字符或非 ASCII 字符。")
        clean[name] = value
    return clean


def _request(url, payload=None, api_key="", timeout=30, method=None,
             max_bytes=MAX_RESPONSE_BYTES, extra_headers=None):
    """发一次 HTTP 请求并解析 JSON：不跟随跨源重定向，响应体有硬上限。"""
    if not isinstance(url, str) or not url:
        raise LLMError("模型服务地址是空的。")
    for ch in url:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f:
            raise LLMError("模型服务地址不能包含空白或控制字符。")
    # 带 # 片段时，真实请求路径会与校验过的地址不一致（审计报告 H-4）。
    if "#" in url:
        raise LLMError("模型服务地址不能带 # 片段。")
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port  # 提前触发非法端口检查
    except ValueError:
        raise LLMError("模型服务地址格式不对。") from None
    if (parts.scheme or "").lower() not in ("http", "https") or not parts.hostname:
        raise LLMError("只允许 http/https 的模型服务地址。")
    if parts.username is not None or parts.password is not None:
        raise LLMError("模型服务地址不能包含用户名或密码。")
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        max_bytes = MAX_RESPONSE_BYTES

    data = None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    # 附加头（如 Anthropic 的 x-api-key）同样逐个校验，发请求前拒绝 CR/LF。
    headers.update(_clean_extra_headers(extra_headers))
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    opener = _build_opener(url)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
    except LLMError:
        raise
    except urllib.error.HTTPError as e:
        try:
            e.close()
        except Exception:
            pass
        raise LLMError(_explain_http(e.code)) from None
    except urllib.error.URLError as e:
        raise LLMError(
            "连不上模型服务（%s）。\n"
            "· 用本机模型：确认 Ollama / LM Studio 已经打开\n"
            "· 用云端：检查网络，或代理是否挡住了" % (e.reason,)
        ) from None
    except TimeoutError:
        raise LLMError("模型没在限定时间内答复。本机小模型第一次加载会比较慢，"
                       "可以到设置里把超时调大一些。") from None
    except http.client.HTTPException:
        raise LLMError("模型服务返回了不完整的内容，请稍后再试。") from None
    except (OSError, ValueError):
        raise LLMError("请求模型服务失败，请检查地址与网络。") from None
    if len(raw) > max_bytes:
        raise LLMError("模型返回内容过大，已停止读取。")
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except Exception:
        # 不回显上游响应体，避免把这里变成 SSRF 的数据外带通道。
        raise LLMError("模型返回的不是标准格式。") from None


def _explain_http(code):
    """只根据状态码给通用说明，绝不拼接上游响应体。"""
    head = "服务返回 %d。" % code
    if code == 401:
        return head + "\nAPI Key 不对或已失效，去设置里重新填。"
    if code == 403:
        return head + "\n没有权限：可能没开通这个模型，或 Key 没绑定。"
    if code == 404:
        return head + "\n地址或模型名找不到。检查设置里的「地址」和「模型名」。"
    if code == 429:
        return head + "\n调用太频繁或额度用完了。"
    if 300 <= code < 400:
        return head + "\n服务要求跳转，已按安全策略停止。"
    if code in (500, 502, 503, 504):
        return head + "\n对方服务器暂时不可用，稍后再试。"
    return head + "\n请检查地址、模型名和网络。"


# ---------------------------------------------------------------------------
# Anthropic 原生 Messages API：独立路由，不复用 OpenAI 的 response_format 重试
# ---------------------------------------------------------------------------
def _is_anthropic_base(base):
    try:
        return (urllib.parse.urlsplit(base).hostname or "").lower() == _ANTHROPIC_HOST
    except ValueError:
        return False


def _anthropic_headers(api_key):
    """Anthropic 只用 x-api-key 与版本头鉴权，绝不发送 OpenAI 风格的 Bearer。"""
    return {"x-api-key": api_key or "", "anthropic-version": _ANTHROPIC_VERSION}


def _anthropic_image_block(image_data_url):
    """校验 data:image/...;base64 并转成 Messages API 的 image 内容块。"""
    if not isinstance(image_data_url, str):
        raise LLMError("图片数据格式不对。")
    match = _ANTHROPIC_IMAGE_DATA_URL.fullmatch(image_data_url)
    if not match:
        raise LLMError("Anthropic 只接受 JPEG、PNG、GIF 或 WebP 的 base64 data URL 图片。")
    media_type, encoded = match.groups()
    try:
        base64.b64decode(encoded, validate=True)
    except Exception:
        raise LLMError("图片 base64 数据解不开。") from None
    return {"type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": encoded}}


def _anthropic_text(data):
    """只拼接 content 数组里的 text 块；无文本或格式异常时不回显上游内容。"""
    if not isinstance(data, dict):
        raise LLMError("模型返回的不是标准格式。")
    blocks = data.get("content")
    if not isinstance(blocks, list):
        raise LLMError("模型服务没有返回 content，请检查地址、模型名与 API Key。")
    parts = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    content = "".join(parts)
    if not content.strip():
        raise LLMError("模型返回了空内容。")
    return content


def _anthropic_chat(base, api_key, model, system, user_text, image_data_url,
                    timeout, max_tokens, options):
    clean = validate_options(base, model, options)
    if type(max_tokens) is not int or max_tokens < 1:
        raise LLMError("最大输出 token 数必须是正整数。")
    payload = {
        "model": model,
        "max_tokens": clean.get("max_tokens", max_tokens),
        "system": system,
        "messages": [{
            "role": "user",
            "content": [
                _anthropic_image_block(image_data_url),
                {"type": "text", "text": user_text},
            ],
        }],
    }
    if "temperature" in clean:
        payload["temperature"] = clean["temperature"]
    data = _request(base + "/messages", payload=payload, api_key="", timeout=timeout,
                    extra_headers=_anthropic_headers(api_key))
    return _anthropic_text(data)


def prepare_local_model(base_url, api_key, model, timeout):
    """让外部本机服务完成模型加载，避免把已安装误判为可推理。"""
    base = validate_base_url(base_url, cloud=False)
    if adapters.base_id(base):
        # 外挂适配器：交给运行时按需加载（失败抛 AdapterError，由调用方转成提示）。
        adapters.load(base, model)
        return
    data = _request(base + '/chat/completions',
                    {'model': model, 'messages': [{'role': 'user', 'content': 'OK'}],
                     'max_tokens': 1, 'stream': False}, api_key, timeout)
    if not isinstance(data, dict) or not data.get('choices'):
        raise LLMError('本机服务未返回模型就绪响应。')


def list_models(base_url, api_key="", timeout=8, *, cloud=True):
    """列出服务上可用的模型名，用来做"检测连接"。"""
    base = validate_base_url(base_url, cloud=cloud)
    if not base:
        return []
    if adapters.base_id(base):
        try:
            return adapters.models_for(base)
        except adapters.AdapterError as exc:
            raise LLMError("外挂适配器调用失败：%s" % exc) from exc
    if _is_anthropic_base(base):
        # Anthropic 的 /models 用 x-api-key 鉴权，不能带 Bearer。
        data = _request(base + "/models", api_key="", timeout=timeout,
                        extra_headers=_anthropic_headers(api_key))
    else:
        data = _request(base + "/models", api_key=api_key, timeout=timeout)
    items = data.get("data") or data.get("models") or []
    out = []
    for it in items:
        if isinstance(it, dict):
            name = it.get("id") or it.get("name") or it.get("model")
            if name:
                out.append(name)
        elif isinstance(it, str):
            out.append(it)
    return sorted(set(out))


def chat_vision(base_url, api_key, model, system, user_text, image_data_url,
                timeout=240, json_mode=True, max_tokens=1200, options=None, *,
                provider=None):
    """把图片 + 指令发给多模态模型，返回纯文本答复。

    provider 为 "cloud" 时按云端规则校验地址（禁止私网/回环），
    本机服务则允许回环与私网；adapter:// 外挂适配器由核心路由到适配器，
    同样不经过本模块的 HTTP 请求。
    """
    base = normalize_base(base_url)
    if not base:
        raise LLMError("还没填模型服务地址。")
    if not model:
        raise LLMError("还没填模型名。")

    if adapters.base_id(base):
        # 外挂适配器：只允许本机槽位；不构造 OpenAI payload、不发任何网络请求。
        if provider == "cloud":
            raise LLMError("外挂适配器只能用于本机模型，不能作为云端地址。")
        validate_base_url(base, cloud=False)
        fields = generation_fields(base, model, options, max_tokens)
        params = {
            "max_tokens": fields.get("max_tokens", max_tokens),
            "temperature": fields.get("temperature", 0.4),
        }
        try:
            return adapters.chat(base, model, system, user_text, image_data_url,
                                 params, timeout)
        except adapters.AdapterError as exc:
            raise LLMError("外挂适配器调用失败：%s" % exc) from exc

    # 非工作区连接才发网络请求，先按连接类型做 SSRF 校验。
    base = validate_base_url(base, cloud=(provider == "cloud"))
    if _is_anthropic_base(base):
        return _anthropic_chat(base, api_key, model, system, user_text,
                               image_data_url, timeout, max_tokens, options)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": [
            {"type": "text", "text": user_text},
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ]},
    ]
    payload = {"model": model, "messages": messages, "stream": False}
    payload.update(generation_fields(base, model, options, max_tokens))

    attempts = []
    if json_mode:
        attempts.append(dict(payload, response_format={"type": "json_object"}))
    attempts.append(payload)
    # 有些服务（尤其本地小模型）的图片字段只接受字符串，留个兜底
    flat = json.loads(json.dumps(payload))
    flat["messages"][1]["content"][1]["image_url"] = image_data_url
    attempts.append(flat)

    last = None
    for i, body in enumerate(attempts):
        try:
            data = _request(base + "/chat/completions", payload=body,
                            api_key=api_key, timeout=timeout)
            return _pick_content(data)
        except LLMError as e:
            last = e
            msg = str(e)
            # 只有"参数不被支持"这类错误才值得重试换个写法
            if not any(k in msg for k in ("400", "422", "不支持", "invalid", "unrecognized", "Unrecognized")):
                break
    raise last or LLMError("模型没有返回内容。")


def _pick_content(data):
    choices = data.get("choices") or []
    if not choices:
        # 不回显上游 JSON/错误体，避免把模型接口变成内网数据外带通道。
        raise LLMError("模型服务没有返回 choices，请检查地址、模型名与 API Key。")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):  # 少数服务把内容拆成数组
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    if not content:
        content = choices[0].get("text") or ""
    if not content:
        raise LLMError("模型返回了空内容。")
    return content


def extract_json(text):
    """从模型答复里挖出 JSON 对象——小模型经常带废话或代码块。"""
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[-1]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None
    for candidate in (s[start:end + 1],):
        try:
            return json.loads(candidate)
        except Exception:
            pass
    # 常见毛病：末尾多逗号、中文引号
    fixed = s[start:end + 1]
    fixed = fixed.replace("“", '"').replace("”", '"')
    fixed = fixed.replace("，\n", ",\n").replace(",\n}", "\n}").replace(",}", "}")
    fixed = fixed.replace(",\n]", "\n]").replace(",]", "]")
    try:
        return json.loads(fixed)
    except Exception:
        return None
