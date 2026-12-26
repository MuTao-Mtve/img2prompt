# -*- coding: utf-8 -*-
"""配置读写：存在项目目录下的 config.json 里。

几条硬性约束：
* 只接受已知字段并做类型/长度校验，避免任意键写入（mass assignment）；
* API Key 落盘前用 DPAPI 按当前用户加密，界面拿到的永远是打码值；
* 写文件使用同目录随机临时名 + ``os.replace``，避免固定文件名被硬链接利用。
"""

import copy
import json
import os
import re
import tempfile
import threading

from . import keyvault
from .generation import MAX_OUTPUT_TOKENS
from .llm import normalize_base

_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(_APP_DIR, "config.json")

MAX_CONFIG_BYTES = 2 * 1024 * 1024
MAX_FIELD_CHARS = 4096
MAX_PROFILES = 256
MASK = "********"
_ADAPTER_ID_RE = re.compile(r"[a-z][a-z0-9_-]{1,31}")

# 旧地址/旧 profile 的迁移规则不在核心里写死：由已安装适配器在 manifest 的
# ``legacy`` 字段声明，经 app/adapters.py:legacy_rules() 懒加载（见 _sanitize）。
# 核心不内置任何具体模型/地址/输出预算。

_lock = threading.Lock()

# 云端服务商预设：除 Anthropic 走官方 Messages API 外，其余都是 OpenAI 兼容接口
CLOUD_PRESETS = {
    "dashscope": {
        "name": "通义千问（阿里云）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-max",
        "hint": "有免费额度，注册后在控制台创建 API-KEY",
        "signup": "https://bailian.console.aliyun.com/",
    },
    "zhipu": {
        "name": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-plus",
        "hint": "glm-4v 系列有免费模型，价格便宜",
        "signup": "https://open.bigmodel.cn/",
    },
    "siliconflow": {
        "name": "硅基流动",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-VL-72B-Instruct",
        "hint": "送免费额度，模型多，国内直连",
        "signup": "https://cloud.siliconflow.cn/",
    },
    "deepseek": {
        "name": "DeepSeek（深度求索）",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "hint": "图片反推请选择支持视觉输入的 deepseek-flash。",
        "signup": "https://platform.deepseek.com/",
    },
    "moonshot": {
        "name": "Kimi（月之暗面）",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "kimi-k3",
        "hint": "使用月之暗面开放平台的 API Key，Kimi K3 支持图片输入和思考强度调节。",
        "signup": "https://platform.moonshot.cn/",
    },
    "ark": {
        "name": "火山方舟（豆包）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-seed-2-0-mini-260428",
        "hint": "先在北京地域开通视觉模型，也可填写控制台中的推理接入点 ID（ep- 开头）。",
        "signup": "https://console.volcengine.com/ark",
    },
    "openai": {
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o",
        "hint": "需要海外网络与付费账号",
        "signup": "https://platform.openai.com/",
    },
    "anthropic": {
        "name": "Anthropic（Claude）",
        "base_url": "https://api.anthropic.com/v1",
        "model": "claude-sonnet-4-5",
        "hint": "使用 Anthropic 官方 Messages API，需支持图像输入的 Claude 模型（如 Claude Sonnet 4.5）。",
        "signup": "https://console.anthropic.com/",
    },
    "custom": {
        "name": "自定义（任何 OpenAI 兼容接口）",
        "base_url": "",
        "model": "",
        "hint": "自己填地址和模型名",
        "signup": "",
    },
}

DEFAULTS = {
    "provider": "local",  # local=本机模型  cloud=云端 API
    "startup_mode": "ask",  # ask=每次启动时选择  local=自动启动本机  cloud=自动启动云端
    "local": {
        "base_url": "",
        "model": "",
        "api_key": "",
    },
    "cloud": {
        "preset": "dashscope",
        "base_url": CLOUD_PRESETS["dashscope"]["base_url"],
        "model": CLOUD_PRESETS["dashscope"]["model"],
        "api_key": "",
    },
    "model_profiles": {},  # 以连接类型、接口根地址和模型名区分生成参数
    "auto_analyze": True,   # 选中图片后自动开始反推
    "max_edge": 1280,       # 送给模型前把长边缩到多少像素
    "timeout": 240,         # 单次请求超时（秒）
    "theme": "auto",        # auto / light / dark
    "last_dir": "",
}

_TOP_KEYS = ("provider", "startup_mode", "local", "cloud", "model_profiles", "auto_analyze",
             "max_edge", "timeout", "theme", "last_dir")
_SLOT_TEXT_KEYS = ("base_url", "model", "api_key", "preset")
_THEMES = ("auto", "light", "dark")
STARTUP_MODES = ("ask", "local", "cloud")


def _merge(defaults, data):
    """把用户配置合并到默认值上，缺的字段自动补。非 dict 输入直接忽略。"""
    out = copy.deepcopy(defaults)
    if not isinstance(data, dict):
        return out
    for k, v in data.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _text(value, limit=MAX_FIELD_CHARS):
    return value if isinstance(value, str) and len(value) <= limit else ""


def _bounded_int(value, low, high, default):
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        return default
    return min(max(number, low), high)


def _clean_options(options):
    if not isinstance(options, dict):
        return {}
    clean = {}
    if isinstance(options.get("thinking"), str) and len(options["thinking"]) <= 32:
        clean["thinking"] = options["thinking"]
    temperature = options.get("temperature")
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool) and 0 <= temperature <= 2:
        clean["temperature"] = float(temperature)
    max_tokens = options.get("max_tokens")
    if type(max_tokens) is int and max_tokens >= 1:
        clean["max_tokens"] = min(max_tokens, MAX_OUTPUT_TOKENS)
    return clean


def _clean_profile(key, options):
    """清理单个模型参数（通用清洗；具体能力由 generation/adapter capabilities 校验）。"""
    return _clean_options(options)


def _normalized_legacy_base(value):
    """旧 base_url 的比对形式：去首尾空白与尾部 /。"""
    return value.strip().rstrip("/") if isinstance(value, str) else ""


def _load_legacy_rules():
    """懒加载已安装适配器在 manifest 里声明的 legacy 迁移规则；异常按无规则处理。"""
    try:
        from . import adapters
        rules = adapters.legacy_rules()
    except Exception:
        return []
    return [rule for rule in rules if isinstance(rule, dict)] if isinstance(rules, list) else []


def _match_legacy_rule(rules, base, model=None):
    """按旧 base 匹配规则；model 命中（或规则 model 为空）优先，否则首个 base 命中。"""
    normalized = _normalized_legacy_base(base)
    if not normalized:
        return None
    model_text = model.strip() if isinstance(model, str) else ""
    fallback = None
    for rule in rules:
        bases = rule.get("base_urls")
        if not isinstance(bases, list):
            continue
        if normalized not in {_normalized_legacy_base(item) for item in bases}:
            continue
        if fallback is None:
            fallback = rule
        expected = rule.get("model") if isinstance(rule.get("model"), str) else ""
        if expected == "" or (model_text and expected == model_text):
            return rule
    return fallback


def _legacy_adapter_base(rule):
    """规则声明的目标 adapter:// 地址；adapter_id 非法时返回空串。"""
    adapter_id = rule.get("adapter_id") if isinstance(rule, dict) else None
    if not isinstance(adapter_id, str) or not _ADAPTER_ID_RE.fullmatch(adapter_id):
        return ""
    return "adapter://" + adapter_id


def _apply_legacy_local(slot, rules):
    """旧 local.base_url 命中 legacy 规则 → 迁到 adapter://<rule.adapter_id>。"""
    model = slot.get("model")
    rule = _match_legacy_rule(rules, slot.get("base_url"), model)
    if rule is None:
        return
    new_base = _legacy_adapter_base(rule)
    if not new_base:
        return
    slot["base_url"] = new_base
    expected = rule.get("model") if isinstance(rule.get("model"), str) else ""
    if (not isinstance(model, str) or not model.strip()) and expected:
        slot["model"] = expected


def _legacy_profile_target(key, rules):
    """旧 profile key → (目标 key, 命中的规则或 None, 规范化后的 model)。"""
    try:
        parsed = json.loads(key)
    except (TypeError, ValueError):
        return key, None, ""
    if not isinstance(parsed, (list, tuple)) or len(parsed) != 3:
        return key, None, ""
    provider, base, model = parsed
    if provider != "local":
        return key, None, ""
    model_text = model.strip() if isinstance(model, str) else model
    rule = _match_legacy_rule(rules, base, model_text if isinstance(model_text, str) else None)
    if rule is None:
        return key, None, ""
    new_base = _legacy_adapter_base(rule)
    if not new_base:
        return key, None, ""
    expected = rule.get("model") if isinstance(rule.get("model"), str) else ""
    if (not isinstance(model_text, str) or not model_text) and expected:
        model_text = expected
    new_key = json.dumps(["local", new_base, model_text], ensure_ascii=False)
    return new_key, rule, model_text if isinstance(model_text, str) else ""


def _clean_legacy_options(options, rule, model_text):
    """按规则清理旧 profile 参数；仅当规则 model 为空或等于该 model 时生效。"""
    clean = dict(options)
    expected = rule.get("model") if isinstance(rule.get("model"), str) else ""
    if expected != "" and expected != (model_text or ""):
        return clean
    for name in rule.get("drop_options") or []:
        clean.pop(name, None)
    max_tokens = clean.get("max_tokens")
    limit = rule.get("max_tokens_max")
    reset = rule.get("max_tokens_reset")
    if (type(max_tokens) is int and type(limit) is int and type(reset) is int
            and max_tokens > limit):
        clean["max_tokens"] = reset
    return clean


def _sanitize(data):
    """只保留已知配置项，修正类型与范围，丢弃其它任意键。"""
    merged = _merge(DEFAULTS, data)
    out = {}
    out["provider"] = merged.get("provider") if merged.get("provider") in ("local", "cloud") else DEFAULTS["provider"]
    startup_mode = merged.get("startup_mode")
    out["startup_mode"] = startup_mode if startup_mode in STARTUP_MODES else DEFAULTS["startup_mode"]
    for slot in ("local", "cloud"):
        source = merged.get(slot)
        if not isinstance(source, dict):
            source = {}
        clean = copy.deepcopy(DEFAULTS[slot])
        for key in _SLOT_TEXT_KEYS:
            if key in source:
                # DPAPI 密文比明文长，给 api_key 留足长度再解密。
                limit = 16 * 1024 if key == "api_key" else MAX_FIELD_CHARS
                clean[key] = _text(source.get(key), limit)
        out[slot] = clean
    profiles = merged.get("model_profiles")
    # legacy 迁移规则来自已安装适配器的 manifest；默认空 local 且无 profile 时
    # 不必触发适配器扫描（懒加载）。
    rules = []
    if out["local"].get("base_url") or (isinstance(profiles, dict) and profiles):
        rules = _load_legacy_rules()
    _apply_legacy_local(out["local"], rules)
    cleaned_profiles = {}
    if isinstance(profiles, dict):
        for key, value in list(profiles.items())[:MAX_PROFILES]:
            if isinstance(key, str) and len(key) <= 512 and isinstance(value, dict):
                target_key, rule, model_text = _legacy_profile_target(key, rules)
                options = _clean_profile(target_key, value)
                if rule is not None:
                    options = _clean_legacy_options(options, rule, model_text)
                if not options:
                    continue
                if target_key != key and target_key in cleaned_profiles:
                    # 显式的新 key 优先，旧 key 不覆盖它。
                    continue
                cleaned_profiles[target_key] = options
    out["model_profiles"] = cleaned_profiles
    out["auto_analyze"] = bool(merged.get("auto_analyze"))
    out["max_edge"] = _bounded_int(merged.get("max_edge"), 256, 4096, DEFAULTS["max_edge"])
    out["timeout"] = _bounded_int(merged.get("timeout"), 1, 600, DEFAULTS["timeout"])
    out["theme"] = merged.get("theme") if merged.get("theme") in _THEMES else DEFAULTS["theme"]
    out["last_dir"] = _text(merged.get("last_dir")) if os.path.isabs(_text(merged.get("last_dir"))) else ""
    return out


def _seal(cfg):
    sealed = copy.deepcopy(cfg)
    for slot in ("local", "cloud"):
        value = sealed[slot].get("api_key") or ""
        if value and not keyvault.is_encrypted(value):
            encrypted = keyvault.protect(value)
            if encrypted:
                sealed[slot]["api_key"] = encrypted
    return sealed


def _unseal(cfg):
    for slot in ("local", "cloud"):
        value = cfg[slot].get("api_key") or ""
        if keyvault.is_encrypted(value):
            cfg[slot]["api_key"] = keyvault.unprotect(value)
    return cfg


def load():
    with _lock:
        try:
            with open(CONFIG_PATH, "rb") as f:
                raw = f.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise ValueError("配置文件过大")
            data = json.loads(raw.decode("utf-8-sig"))
        except Exception:
            data = {}
        return _unseal(_sanitize(data))


def save(cfg):
    with _lock:
        merged = _sanitize(cfg)
        sealed = _seal(merged)
        directory = os.path.dirname(CONFIG_PATH) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(sealed, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CONFIG_PATH)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
        return merged


def profile_key(provider, base_url, model):
    if provider not in ("local", "cloud") or not isinstance(base_url, str) or not isinstance(model, str):
        raise ValueError("请选择本机或云端模型，并填写服务地址和模型名称。")
    base = normalize_base(base_url)
    if not base or not model.strip():
        raise ValueError("请先填写服务地址和模型名称。")
    return json.dumps([provider, base, model.strip()], ensure_ascii=False)


def model_options(cfg, provider, base_url, model):
    profiles = cfg.get("model_profiles") if isinstance(cfg, dict) else None
    if not isinstance(profiles, dict) or not base_url or not model:
        return {}
    options = profiles.get(profile_key(provider, base_url, model), {})
    return options if isinstance(options, dict) else {}


def public_view(cfg):
    """给界面看的配置：API Key 只返回打码值，最近目录也不回传。"""
    safe = _sanitize(cfg if isinstance(cfg, dict) else {})
    out = copy.deepcopy(safe)
    out.pop("model_profiles", None)  # 界面只按需读取当前模型的参数
    out.pop("last_dir", None)
    # 默认模型只是首次使用时的示例；已保存的本机连接在服务离线时仍可继续编辑。
    local = safe.get("local") or {}
    out["local_configured"] = bool(local.get("base_url") and local.get("model") and
                                   os.path.isfile(CONFIG_PATH) and
                                   (safe.get("provider") == "local" or local != DEFAULTS["local"]))
    for k in ("local", "cloud"):
        slot = out.get(k)
        if not isinstance(slot, dict):
            slot = out[k] = {}
        key = slot.get("api_key") or ""
        slot["has_key"] = bool(key)
        slot["api_key"] = MASK if key else ""
    out["presets"] = CLOUD_PRESETS
    return out
