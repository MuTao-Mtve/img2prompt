# -*- coding: utf-8 -*-
"""找模型：扫本机服务、扫环境变量、认模型文件。

用户不用知道"地址该填什么、模型叫什么"，这里替他想。

安全边界（对应安全审计报告 H-5 / M-2 / M-11 / L-13）：
* 环境变量扫描只报告"哪个变量有值"，绝不把密钥放进返回值；
* 导入配置只读工作区/用户目录/临时目录里的 .json/.txt，不发网络请求；
* 认模型文件/导入 GGUF 时拒绝 UNC、设备路径和 reparse point（目录联接）；
* 扫描模型文件跳过 junction/符号链接，并限制时间与条目数；
* 交给 Ollama 的子进程只继承必要环境变量，不携带任何云密钥。
"""

import http.client
import json
import os
import re
import shutil
import stat
import struct
import tempfile
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

# 本机模型服务常见的端口
COMMON_PORTS = [11434, 1234, 8000, 8080, 5000, 11435, 3000, 7860]

# 常见云端服务商的环境变量名 → (名字, 地址, 推荐模型)
ENV_KEYS = {
    "DASHSCOPE_API_KEY": ("通义千问", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-vl-max"),
    "SILICONFLOW_API_KEY": ("硅基流动", "https://api.siliconflow.cn/v1", "Qwen/Qwen2.5-VL-72B-Instruct"),
    "ZHIPUAI_API_KEY": ("智谱 GLM", "https://open.bigmodel.cn/api/paas/v4", "glm-4v-plus"),
    "ZHIPU_API_KEY": ("智谱 GLM", "https://open.bigmodel.cn/api/paas/v4", "glm-4v-plus"),
    "OPENAI_API_KEY": ("OpenAI", "https://api.openai.com/v1", "gpt-4o"),
    "ANTHROPIC_API_KEY": ("Anthropic", "https://api.anthropic.com/v1", "claude-sonnet-4-5"),
    "DEEPSEEK_API_KEY": ("DeepSeek", "https://api.deepseek.com/v1", "deepseek-flash"),
    "MOONSHOT_API_KEY": ("月之暗面", "https://api.moonshot.cn/v1", "kimi-k3"),
    "ARK_API_KEY": ("火山方舟", "https://ark.cn-beijing.volces.com/api/v3", "doubao-seed-2-0-mini-260428"),
    "OPENROUTER_API_KEY": ("OpenRouter", "https://openrouter.ai/api/v1", "openai/gpt-4o"),
}

# 视觉模型名字里常见的字样（用来优先挑能看图的）
VISION_HINTS = re.compile(
    r"(vl|vision|llava|minicpm-?v|internvl|pixtral|mllama|glm-?4v|gpt-4o|gemini|claude)", re.I)

# 模型文件常放的目录
MODEL_DIRS = [
    r"D:\LLM_Models",
    os.path.expanduser(r"~\.ollama\models"),
    os.path.expanduser(r"~\.cache\lm-studio\models"),
    os.path.expanduser(r"~\.lmstudio\models"),
    os.path.expanduser(r"~\Documents\LM Studio\Models"),
]

# 导入配置：只读这些位置、这些后缀，且不超过 1 MiB。
MAX_IMPORT_BYTES = 1024 * 1024
_IMPORT_SUFFIXES = (".json", ".txt")
_BASE_KEYS = ("base_url", "baseUrl", "api_base", "endpoint", "url")
_MODEL_KEYS = ("model", "model_name", "modelName", "name")
_KEY_KEYS = ("api_key", "apiKey", "key", "token")

# 模型文件扫描：最多 5 秒、最多 5000 个条目，避免被慢盘/超大目录拖住。
_SCAN_DEADLINE = 5.0
_SCAN_ENTRY_LIMIT = 5000

# Ollama 模型名的合法形式（含可选的 :tag）。
_OLLAMA_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}(?::[a-z0-9._-]{1,32})?$")

# 交给 Ollama 子进程的环境变量白名单：绝不继承 *_API_KEY 等云密钥。
_OLLAMA_ENV_KEEP = ("PATH", "SystemRoot", "TEMP", "TMP", "USERPROFILE",
                    "LOCALAPPDATA", "APPDATA", "ComSpec", "PATHEXT",
                    "HOMEDRIVE", "HOMEPATH", "WINDIR")

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

# 本机探测显式禁用系统代理，避免 127.0.0.1 的请求被代理接管。
_PROXY_FREE_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------------------
# 路径安全
# ---------------------------------------------------------------------------
def _is_reparse_point(path):
    """Windows 的 junction/符号链接都带 reparse 标记；普通文件返回 False。"""
    try:
        info = os.stat(path, follow_symlinks=False)
    except (OSError, ValueError):
        return False
    if os.path.islink(path):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _unsafe_path_error(path):
    """检查路径字符串里的 UNC、设备路径、NUL 等危险形态；安全时返回空串。"""
    if not isinstance(path, str):
        return "路径格式不对。"
    if not path.strip():
        return "路径是空的。"
    if "\x00" in path:
        return "路径不合法。"
    normalized = path.strip().replace("/", "\\")
    if normalized.startswith("\\\\.\\") or normalized.startswith("\\\\?\\"):
        return "不接受设备路径。"
    if normalized.startswith("\\\\"):
        return "不接受网络共享（UNC）路径。"
    return ""


def _within(path, root):
    """按路径分隔符边界判断 path 是否在 root 目录里（大小写不敏感）。"""
    try:
        target = os.path.normcase(os.path.abspath(path))
        base = os.path.normcase(os.path.abspath(root)).rstrip("\\/")
    except (OSError, ValueError):
        return False
    if not base:
        return False
    return target == base or target.startswith(base + os.sep)


def _import_roots():
    """导入配置允许的根目录：工作区、用户主目录、AppData、临时目录。"""
    candidates = [
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),  # 工作区
        os.path.expanduser("~"),
        os.environ.get("APPDATA") or "",
        os.environ.get("LOCALAPPDATA") or "",
        tempfile.gettempdir(),
    ]
    roots = []
    for root in candidates:
        if not isinstance(root, str) or not root:
            continue
        try:
            if not os.path.isdir(root):
                continue
            roots.append(os.path.realpath(root))
        except OSError:
            continue
    return roots


def _read_import_file(path):
    """读取白名单目录里的配置文件；返回 (文本, 错误说明)。"""
    problem = _unsafe_path_error(path)
    if problem:
        return "", problem
    full = os.path.abspath(path)
    if _is_reparse_point(full):
        return "", "不接受符号链接或快捷方式文件。"
    real = os.path.realpath(full)
    if not any(_within(real, root) for root in _import_roots()):
        return "", "只能导入工作目录、用户目录或临时目录里的 .json / .txt 文件。"
    if os.path.splitext(real)[1].lower() not in _IMPORT_SUFFIXES:
        return "", "只能导入 .json 或 .txt 文件。"
    try:
        if not os.path.isfile(real):
            return "", "找不到这个文件。"
        if os.path.getsize(real) > MAX_IMPORT_BYTES:
            return "", "配置文件太大（最多 1 MB）。"
        with open(real, "rb") as f:
            raw = f.read(MAX_IMPORT_BYTES + 1)
    except OSError:
        return "", "读不到这个文件。"
    if len(raw) > MAX_IMPORT_BYTES:
        return "", "配置文件太大（最多 1 MB）。"
    try:
        return raw.decode("utf-8-sig"), ""
    except UnicodeDecodeError:
        return "", "配置文件必须保存为 UTF-8 文本。"


# ---------------------------------------------------------------------------
# 本机模型服务探测
# ---------------------------------------------------------------------------
def _http_json(url, timeout=0.8, api_key=""):
    """只连本机服务：显式禁用系统代理，响应最多读 2 MiB。"""
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, headers=headers)
    with _PROXY_FREE_OPENER.open(req, timeout=timeout) as r:
        raw = r.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("模型服务响应过大")
    return json.loads(raw.decode("utf-8", "replace"))


def _models_from(data):
    items = data.get("data") or data.get("models") or []
    out = []
    for it in items:
        if isinstance(it, dict):
            name = it.get("id") or it.get("name") or it.get("model")
            if name:
                out.append(str(name))
        elif isinstance(it, str):
            out.append(it)
    return out


def probe_port(port):
    """看这个端口上是不是个模型服务。"""
    base = "http://127.0.0.1:%d" % port
    try:
        data = _http_json(base + "/v1/models")
        models = _models_from(data)
        if models:
            return {"port": port, "base_url": base, "kind": "OpenAI 兼容", "models": models}
    except Exception:
        pass
    try:  # Ollama 自己的接口
        data = _http_json(base + "/api/tags")
        models = [m.get("name") for m in (data.get("models") or []) if m.get("name")]
        if models:
            return {"port": port, "base_url": base, "kind": "Ollama", "models": models}
    except Exception:
        pass
    return None


def scan_services():
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = list(pool.map(probe_port, COMMON_PORTS))
    return [f for f in found if f]


# Known image-input families. Broad substrings such as 'vl' or 'clip' also match text models.
_VISION_MODEL = re.compile(
    r"(?:^|[^a-z0-9])(?:qwen(?:2(?:[._-]?5)?|3)(?:[-_.]?vl)|qwen[-_.]vl|"
    r"llava(?:next)?|internvl\d*(?:[._]\d+)?|minicpm[-_.]?v|pixtral|mllama|"
    r"llama[-_.]?3[._]2[-_.]vision|gemma[-_.]?3(?:n)?|glm[-_.]?[45](?:[._]\d+)?v|"
    r"gpt[-_.]?4o|moondream\d*|phi[-_.]?3[._]5[-_.]vision)(?:$|[^a-z0-9])", re.I)
_COMPONENT = re.compile(r"(?:^|[^a-z0-9])(?:mmproj\w*|projector|projection|clip|siglip\d*|"
                        r"vision[-_ ]encoder|embed(?:ding|dings)?|reranker|lora|adapter|vae)"
                        r"(?:$|[^a-z0-9])", re.I)


def _known_vision(name):
    # Gemma 3 1B and 270M are text-only, although they share the family name.
    if re.search(r"gemma[-_.]?3(?:$|[^a-z0-9])", name, re.I):
        return bool(re.search(r"(?:^|[^a-z0-9])(?:4|12|27)b(?:$|[^a-z0-9])", name, re.I))
    return bool(_VISION_MODEL.search(name))


def _local_json(port, path, payload=None, method=None, timeout=1.5):
    # No proxy or redirect handling: all discovery and import traffic stays on loopback.
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        conn.request(method or ('POST' if payload is not None else 'GET'), path,
                     body=json.dumps(payload) if payload is not None else None,
                     headers={'Content-Type': 'application/json'})
        res = conn.getresponse()
        if res.status != 200:
            return {}
        raw = res.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            return {}
        obj = json.loads(raw) if raw else {}
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    finally:
        conn.close()


def _vision_metadata(item):
    """Tri-state: an explicit negative declaration must override name hints."""
    for key in ('vision', 'supports_vision', 'image', 'supports_image_input'):
        if isinstance(item.get(key), bool):
            return item[key]
    modality = item.get('modality')
    if isinstance(modality, str) and '->' in modality:
        return 'image' in modality.split('->', 1)[0].lower().split('+')
    for key in ('input_modalities', 'input', 'capabilities', 'modalities'):
        value = item.get(key)
        if isinstance(value, list):
            return any(str(x).lower() in ('vision', 'image', 'images', 'image_url') for x in value)
        if isinstance(value, dict):
            decision = _vision_metadata(value)
            if decision is not None:
                return decision
    for key in ('architecture', 'metadata'):
        if isinstance(item.get(key), dict):
            decision = _vision_metadata(item[key])
            if decision is not None:
                return decision
    return None


def _local_vision_models(port):
    base = 'http://127.0.0.1:%d' % port
    tags = _local_json(port, '/api/tags').get('models')
    items = _local_json(port, '/v1/models').get('data', [])
    entries = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get('id'), str):
            entries[item['id']] = item
    # LM Studio exposes image-input capability on its native model catalog.
    if not isinstance(tags, list) and entries:
        catalog = _local_json(port, '/api/v1/models').get('models') or []
        for item in catalog if isinstance(catalog, list) else []:
            if not isinstance(item, dict):
                continue
            identifiers = [item.get('key')]
            identifiers.extend(inst.get('id') for inst in (item.get('loaded_instances') or []) if isinstance(inst, dict))
            for key in identifiers:
                if isinstance(key, str) and key in entries and _vision_metadata(item) is not None:
                    entries[key] = item
    ollama_names = _models_from({'models': tags}) if isinstance(tags, list) else []
    names = dict.fromkeys(ollama_names if isinstance(tags, list) else entries)
    result = []
    for name in names:
        if not name or _COMPONENT.search(name):
            continue
        decision = None
        if isinstance(tags, list):
            shown = _local_json(port, '/api/show', {'model': name})
            decision = _vision_metadata(shown)
        if decision is None:
            decision = _vision_metadata(entries.get(name, {}))
        if decision is True or (decision is None and _known_vision(name)):
            result.append({'model': name, 'base_url': base})
    return result


def scan_local():
    with ThreadPoolExecutor(max_workers=8) as pool:
        groups = pool.map(_local_vision_models, COMMON_PORTS)
        files = scan_model_files(accept=lambda path: inspect_file(path).get('can_see', False))
        models = [model for group in groups for model in group]
    # 工作区自带模型由外挂适配器提供：/api/scan_local 会合并 adapters.scan()
    # 的结果（workspace_default 置顶）；这里只扫描本机服务与模型文件。
    return {'ok': True, 'models': models, 'files': [dict(name=f['name'], path=f['path']) for f in files]}


def scan_env():
    """列出哪些环境变量里配了云端 Key；只报告有没有，绝不返回密钥本身。"""
    out = []
    for var, (name, base, model) in ENV_KEYS.items():
        key = os.environ.get(var)
        if key and len(key) > 8:
            out.append({"var": var, "provider": name, "base_url": base,
                        "model": model, "has_key": True})
    return out


def _which(names):
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return ""


def scan_programs():
    """看本机装没装模型运行器。"""
    out = []
    ollama = _which(["ollama"]) or "".join(
        p for p in [os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
                    os.path.expandvars(r"%ProgramFiles%\Ollama\ollama.exe")] if os.path.isfile(p))
    if ollama:
        out.append({"name": "Ollama", "path": ollama})
    for name, paths in (
        ("LM Studio", [os.path.expandvars(r"%LOCALAPPDATA%\Programs\LM Studio\LM Studio.exe")]),
        ("llama.cpp (llama-server)", [os.path.expandvars(r"%LOCALAPPDATA%\llama.cpp\llama-server.exe")]),
        ("ComfyUI", [r"D:\ComfyUI\main.py", os.path.expanduser(r"~\ComfyUI\main.py")]),
    ):
        for p in paths:
            if os.path.isfile(p):
                out.append({"name": name, "path": p})
                break
    return out


def scan_model_files(max_files=40, accept=None):
    """在常见目录里翻 .gguf（能直接拿来当模型的格式）。

    跳过 junction/符号链接目录（审计报告 M-11），并限制扫描时间与条目数，
    避免被慢盘或超大目录拖住启动。
    """
    found = []
    seen = set()
    deadline = time.monotonic() + _SCAN_DEADLINE
    remaining = _SCAN_ENTRY_LIMIT
    for d in MODEL_DIRS:
        if not os.path.isdir(d) or _is_reparse_point(d):
            continue
        depth_base = d.rstrip("\\").count("\\")
        for root, dirs, files in os.walk(d):
            if time.monotonic() > deadline or remaining <= 0:
                return found
            keep = []
            for name in dirs:
                path = os.path.join(root, name)
                if _is_reparse_point(path):
                    continue
                keep.append(name)
            dirs[:] = keep
            remaining -= 1 + len(files) + len(keep)
            if root.count("\\") - depth_base > 3:
                dirs[:] = []
                continue
            for f in files:
                if time.monotonic() > deadline or remaining <= 0:
                    return found
                remaining -= 1
                if not f.lower().endswith(".gguf"):
                    continue
                p = os.path.join(root, f)
                if p in seen:
                    continue
                seen.add(p)
                if _is_reparse_point(p):
                    continue
                if accept and not accept(p):
                    continue
                try:
                    size = os.path.getsize(p)
                except OSError:
                    continue
                found.append({"path": p, "name": f, "size_mb": round(size / 1048576, 1)})
                if len(found) >= max_files:
                    return found
    return found


# ---------------------------------------------------------------------------
# 认模型文件：这是"看图"的模型，还是"画图"的模型？
# ---------------------------------------------------------------------------
def _gguf_identity(f):
    """Read identity fields from GGUF v2/v3 without searching tensor or vocabulary bytes."""
    version, tensors, count = struct.unpack('<IQQ', f.read(20))
    if version not in (2, 3) or not tensors or count > 65536:
        raise ValueError('GGUF 文件头无效或版本不受支持')
    meta = {}
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    def string():
        n, = struct.unpack('<Q', f.read(8))
        if n > 65536:
            raise ValueError('GGUF 元数据字符串过大')
        data = f.read(n)
        if len(data) != n:
            raise ValueError('GGUF 元数据不完整')
        return data.decode('utf8', 'replace')
    for _ in range(count):
        key = string()
        typ, = struct.unpack('<I', f.read(4))
        if typ == 8:
            val = string()
            if key in ('general.name', 'general.architecture', 'general.type', 'general.basename', 'general.size_label'):
                meta[key] = val
        elif typ in sizes:
            f.seek(sizes[typ], 1)
        elif typ == 9:
            # Model identity precedes the large tokenizer arrays in standard GGUF writers.
            elem, length = struct.unpack('<IQ', f.read(12))
            if elem not in sizes:
                break
            f.seek(sizes[elem] * length, 1)
        else:
            raise ValueError('GGUF 元数据类型无效')
    return meta


def _inspect_gguf(path):
    with open(path, "rb") as f:
        head = f.read(4)
        if head != b"GGUF":
            return {"ok": False, "error": "不是标准的 GGUF 文件"}
        meta = _gguf_identity(f)
    arch = meta.get('general.architecture', '')
    name = ' '.join([os.path.basename(path), *meta.values()])
    vision = (bool(arch) and meta.get('general.type', 'model') == 'model'
              and not _COMPONENT.search(name) and _known_vision(name))
    size_mb = round(os.path.getsize(path) / 1048576, 1)
    if vision:
        return {"ok": True, "kind": "gguf", "can_see": True, "arch": arch, "size_mb": size_mb,
                "title": "视觉模型（能看图）",
                "detail": "GGUF 格式，看起来带视觉能力（架构 %s）。" % (arch or "未知"),
                "suggestion": "需要 Ollama 或 llama.cpp 才能加载。装了 Ollama 的话，"
                              "在命令行执行：ollama pull qwen2.5vl:3b（更省事），"
                              "或用 llama.cpp 的 llama-server 加载这个文件。"}
    return {"ok": True, "kind": "gguf", "can_see": False, "arch": arch, "size_mb": size_mb,
            "title": "普通语言模型（大概率不能看图）",
            "detail": "GGUF 格式，没找到视觉相关的标记（架构 %s）。" % (arch or "未知"),
            "suggestion": "纯文本模型只能读字，不能看图。要反推提示词需要视觉模型，"
                          "例如 qwen2.5vl:3b。"}


def _inspect_safetensors(path):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        (n,) = struct.unpack("<Q", f.read(8))
        # 头信息是 JSON，正常只有几 KB；8 MiB 已经是非常宽松的上限。
        if n <= 0 or n > 8 * 1024 * 1024 or n > size:
            return {"ok": False, "error": "safetensors 头信息不正常"}
        header = json.loads(f.read(n).decode("utf-8", "replace"))

    keys = [k for k in header.keys() if k != "__metadata__"]
    meta = header.get("__metadata__") or {}
    joined = " ".join(keys).lower()
    mb = round(size / 1048576, 1)

    kind, sees = "", False
    if "ss_network_dim" in meta or "ss_base_model_version" in meta:
        kind = "LoRA（画图的风格补丁）"
    elif re.search(r"vision_tower|visual\.|vision_model|vision_encoder", joined):
        kind, sees = "可能带视觉模块", True
    elif re.search(r"double_blocks|single_blocks|joint_blocks|input_blocks|output_blocks"
                   r"|middle_block|model\.diffusion_model|img_in|txt_in|time_in", joined):
        kind = "画图的扩散模型（UNet / DiT）"
    elif re.search(r"lora", joined):
        kind = "LoRA（画图的风格补丁）"
    elif re.search(r"first_stage_model|decoder\.conv_in|encoder\.down_blocks|vae", joined):
        kind = "VAE（画图的解码器）"
    elif re.search(r"conditioner|text_encoders|\bte1\b|clip_l|t5xxl", joined):
        kind = "文本编码器"

    if not kind:
        # 认不出具体种类也没关系，重点是告诉用户：它没有视觉能力
        kind = "画图的模型（不是看图模型）" if len(keys) > 60 else "未知模型"

    if sees:
        return {"ok": True, "kind": "safetensors", "can_see": True, "size_mb": mb,
                "title": kind, "detail": "里面能看到视觉编码器的权重。",
                "suggestion": "这类大模型通常要配合 Python 推理框架加载，"
                              "不能直接丢给本软件。建议直接用 Ollama 拉一个现成的视觉模型。"}

    return {"ok": True, "kind": "safetensors", "can_see": False, "size_mb": mb,
            "title": kind, "detail": "这是生成图片用的模型，没有'看图'的能力。",
            "suggestion": "它能画图，但看不懂图。反推提示词需要的是视觉语言模型，"
                          "例如 Ollama 的 qwen2.5vl:3b，或云端的 qwen-vl-max。"}


def inspect_file(path):
    """识别用户选中的模型文件；空路径不拼接 CWD，免得泄露服务端目录。"""
    if not isinstance(path, str) or not path.strip():
        return {"ok": False, "error": "请选择要检查的模型文件。"}
    problem = _unsafe_path_error(path)
    if problem:
        return {"ok": False, "error": problem}
    full = os.path.abspath(path)
    if _is_reparse_point(full):
        return {"ok": False, "error": "不接受符号链接或快捷方式文件。"}
    if not os.path.isfile(full):
        return {"ok": False, "error": "找不到这个文件：%s" % path}
    ext = os.path.splitext(full)[1].lower()
    try:
        if ext == ".gguf":
            res = _inspect_gguf(full)
        elif ext == ".safetensors":
            res = _inspect_safetensors(full)
        elif ext in (".ckpt", ".bin", ".pt", ".pth"):
            res = {"ok": True, "kind": ext.lstrip("."), "can_see": False,
                   "size_mb": round(os.path.getsize(full) / 1048576, 1),
                   "title": "旧格式权重文件",
                   "detail": "这种格式读不出结构信息，但从体型看基本是画图用的。",
                   "suggestion": "反推提示词要的是视觉模型：Ollama 的 qwen2.5vl:3b，"
                                 "或云端的 qwen-vl-max。"}
        else:
            res = {"ok": False, "error": "这个格式我认不出来（%s）。能认的是 .gguf 和 .safetensors。" % ext}
    except Exception:
        return {"ok": False, "error": "读这个文件时出错，可能已损坏或没有权限。"}
    res["path"] = full
    res["name"] = os.path.basename(full)
    return res


# ---------------------------------------------------------------------------
def scan_all():
    """一次性把能发现的都找出来。"""
    result = {"services": [], "env": [], "programs": [], "gguf": [], "error": ""}
    lock = threading.Lock()

    def run(key, fn):
        try:
            val = fn()
        except Exception as e:
            val = []
            with lock:
                result["error"] = (result["error"] + " %s: %s" % (key, e)).strip()
        with lock:
            result[key] = val

    threads = [
        threading.Thread(target=run, args=("services", scan_services), daemon=True),
        threading.Thread(target=run, args=("env", scan_env), daemon=True),
        threading.Thread(target=run, args=("programs", scan_programs), daemon=True),
        threading.Thread(target=run, args=("gguf", scan_model_files), daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    for s in result["services"]:
        s["vision_models"] = [m for m in s["models"] if VISION_HINTS.search(m)]
    return result


def find_ollama():
    """找 Ollama 的命令行程序。"""
    p = _which(["ollama", "ollama.exe"])
    if p:
        return p
    for c in (os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
              os.path.expandvars(r"%ProgramFiles%\Ollama\ollama.exe"),
              os.path.expandvars(r"%ProgramFiles(x86)%\Ollama\ollama.exe")):
        if os.path.isfile(c):
            return c
    return ""


def _ollama_env():
    """只给 Ollama 子进程保留运行必需的环境变量（不含任何云密钥）。"""
    env = {}
    for name in _OLLAMA_ENV_KEEP:
        value = os.environ.get(name)
        if value:
            env[name] = value
    env["OLLAMA_HOST"] = "http://127.0.0.1:11434"
    return env


def setup_local_file(path):
    if not isinstance(path, str) or not path.lower().endswith('.gguf'):
        return {'ok': False, 'error': '请选择视觉模型的 GGUF 主文件。'}
    info = inspect_file(path)
    if not info.get('ok') or not info.get('can_see'):
        return {'ok': False, 'error': info.get('error') or '未识别出视觉语言模型，请选择 GGUF 主文件。'}
    # A private, fresh tag avoids collisions even across concurrent app processes.
    # 名称长度留够 "img2prompt-" + stem + "-" + 12 位 uuid，整体不超过 Ollama 名字上限。
    stem = re.sub(r'[^a-z0-9]+', '-', os.path.splitext(info['name'])[0].lower()).strip('-')[:40]
    name = 'img2prompt-%s-%s:latest' % (stem or 'model', uuid.uuid4().hex[:12])
    result = ollama_import(path, name)
    if not result.get('ok'):
        return {'ok': False, 'error': result.get('error') or result.get('log') or 'Ollama 导入失败。'}
    shown = _local_json(11434, '/api/show', {'model': name}, timeout=15)
    capabilities = shown.get('capabilities')
    if isinstance(capabilities, list) and 'vision' in capabilities:
        return {'ok': True, 'model': name, 'base_url': 'http://127.0.0.1:11434'}
    _local_json(11434, '/api/delete', {'model': name}, method='DELETE', timeout=10)
    return {'ok': False, 'error': 'Ollama 未确认此模型支持图片输入。请选择带完整视觉权重的模型。'}


def ollama_import(gguf_path, name=""):
    """把一个本地 .gguf 交给 Ollama 注册成模型。

    Ollama 会自己复制一份权重到它的模型目录，所以磁盘要留出双倍空间。
    子进程用参数列表执行（不经 shell），环境变量只保留白名单，
    避免云端 API Key 跟着子进程一起泄露（审计报告 L-13）。
    """
    import subprocess

    if not isinstance(gguf_path, str) or not gguf_path.strip():
        return {"ok": False, "error": "请选择视觉模型的 GGUF 主文件。"}
    problem = _unsafe_path_error(gguf_path)
    if problem:
        return {"ok": False, "error": problem}
    if '"' in gguf_path or "\n" in gguf_path or "\r" in gguf_path:
        return {"ok": False, "error": "路径里不能包含引号或换行。"}
    if not gguf_path.lower().endswith(".gguf"):
        return {"ok": False, "error": "只有 .gguf 文件能这样导入。"}
    full = os.path.abspath(gguf_path)
    if _is_reparse_point(full) or not os.path.isfile(full):
        return {"ok": False, "error": "找不到这个 .gguf 文件，或它是个符号链接。"}

    if name is None:
        name = ""
    if not isinstance(name, str):
        return {"ok": False, "error": "模型名格式不对。"}
    name = name.strip()
    if name and not _OLLAMA_NAME.fullmatch(name):
        return {"ok": False, "error": "模型名不合法：只能用小写字母、数字、点、下划线、"
                                      "短横线，可带一个 :标签。"}

    exe = find_ollama()
    if not exe:
        return {"ok": False, "error": "本机没找到 Ollama。装好 Ollama 之后再点一次（"
                                      "https://ollama.com/download ）。"}
    tags = _local_json(11434, '/api/tags', timeout=3)
    if not isinstance(tags.get('models'), list):
        return {"ok": False, "error": "Ollama 装了但服务没在运行。到开始菜单打开 Ollama，"
                                      "等小图标出现后再点一次。"}

    base = os.path.splitext(os.path.basename(full))[0]
    if name:
        model = name
    else:
        candidate = re.sub(r"[^a-z0-9._-]+", "-", base.lower()).strip("-._")[:64]
        model = candidate if _OLLAMA_NAME.fullmatch(candidate) else "my-vision-model"
    existing = {m.lower().removesuffix(':latest') for m in _models_from(tags)}
    if model.lower().removesuffix(':latest') in existing:
        return {'ok': False, 'error': 'Ollama 已有同名模型，请选择其他名称。'}
    mf = tempfile.NamedTemporaryFile("w", suffix=".Modelfile", delete=False, encoding="utf-8")
    try:
        mf.write('FROM "%s"\n' % full.replace('\\', '/'))
        mf.close()
        proc = subprocess.run([exe, "create", model, "-f", mf.name],
                              capture_output=True, timeout=900,
                              env=_ollama_env(),
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = (proc.stdout or b"").decode("utf-8", "replace")
        err = (proc.stderr or b"").decode("utf-8", "replace")
        ok = proc.returncode == 0
        return {
            "ok": ok,
            "model": model,
            "detail": "已经导入到 Ollama，模型名：%s" % model if ok
                      else "Ollama 导入失败，下面是它的原话：",
            "log": (out + "\n" + err).strip()[-1200:],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "导入超时（15 分钟）。模型太大的话，建议直接 "
                                      "ollama pull qwen2.5vl:3b。"}
    except Exception as e:
        return {"ok": False, "error": "导入时出错：%s" % e}
    finally:
        try:
            os.unlink(mf.name)
        except OSError:
            pass


# ---------------------------------------------------------------------------
def _scope_value(scope, keys):
    """在同一个配置对象里取第一个非空字符串值，绝不跨对象拼接。"""
    for key in keys:
        value = scope.get(key)
        if isinstance(value, str):
            value = value.strip()
            if value:
                return value
    return ""


def import_config(path=None, text=None):
    """导入一份配置（JSON），只解析、不联网，也不回传明文 Key。

    路径必须落在工作区/用户目录/临时目录里的 .json/.txt；解析时只在同一个
    配置对象（data 或它的 local/cloud/provider/openai）里取 base/model/key，
    避免把 A 处的密钥发到 B 处的地址（审计报告 H-5 / N-13）。
    """
    raw = ""
    if path is not None and path != "":
        if not isinstance(path, str):
            return {"ok": False, "error": "路径格式不对。"}
        raw, error = _read_import_file(path)
        if error:
            return {"ok": False, "error": error}
    elif text is not None:
        if not isinstance(text, str):
            return {"ok": False, "error": "导入内容必须是文本。"}
        try:
            encoded = text.encode("utf-8")
        except UnicodeEncodeError:
            return {"ok": False, "error": "导入内容不是合法的文本。"}
        if len(encoded) > MAX_IMPORT_BYTES:
            return {"ok": False, "error": "导入内容太大（最多 1 MB）。"}
        raw = text
    if not raw.strip():
        return {"ok": False, "error": "没有内容"}

    raw = raw.lstrip("\ufeff")
    try:
        data = json.loads(raw)
    except Exception:
        return {"ok": False, "error": "不是合法的 JSON。"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "配置文件内容不是 JSON 对象。"}
    if isinstance(data.get("config"), dict):
        data = data["config"]

    # 依次看顶层和已知的嵌套对象；只在"第一个带地址的对象"里取全部字段。
    scopes = [data]
    for key in ("local", "cloud", "provider", "openai"):
        value = data.get(key)
        if isinstance(value, dict):
            scopes.append(value)
    scope = None
    for candidate in scopes:
        if _scope_value(candidate, _BASE_KEYS):
            scope = candidate
            break
    if scope is None:
        return {"ok": False, "error": "这份配置里没找到接口地址（base_url）"}

    base_text = _scope_value(scope, _BASE_KEYS)
    model_text = _scope_value(scope, _MODEL_KEYS)
    key_text = _scope_value(scope, _KEY_KEYS)

    from . import llm  # 延迟导入，避免模块级循环依赖
    try:
        base = llm.validate_base_url(base_text, cloud=True)
    except llm.LLMError as exc:
        return {"ok": False, "error": "接口地址不可用：%s" % exc}
    return {"ok": True, "base_url": base, "model": model_text,
            "_api_key": key_text, "has_key": bool(key_text)}
