"""视觉模型生成参数。仅在已知服务和模型组合上启用专用协议字段。"""

import re
from urllib.parse import urlsplit

from . import adapters


MAX_OUTPUT_TOKENS = 32768

_LEVELS = ('low', 'medium', 'high')
_TOGGLE = ('off', 'on')
# 仅匹配 Chat Completions 支持的型号（包括带发布日期的快照）。
_OPENAI_EFFORTS = {
    'o1': _LEVELS, 'o3': _LEVELS, 'o3-mini': _LEVELS, 'o4-mini': _LEVELS,
    'gpt-5': ('minimal',) + _LEVELS, 'gpt-5-mini': ('minimal',) + _LEVELS,
    'gpt-5-nano': ('minimal',) + _LEVELS, 'gpt-5.1': ('none',) + _LEVELS,
    **{name: ('none',) + _LEVELS + ('xhigh',) for name in (
        'gpt-5.2', 'gpt-5.4', 'gpt-5.4-mini', 'gpt-5.4-nano', 'gpt-5.5')},
}


def _profile(base_url, model):
    try:
        url = urlsplit((base_url or '').strip())
        host, port = url.hostname, url.port
    except ValueError:
        host, port = None, None
    if host == 'api.anthropic.com':
        # 官方 Messages API 暂不暴露思考档位，避免猜测 extended thinking 的预算映射。
        return 'anthropic', ()
    if host == 'api.deepseek.com' and model == 'deepseek-flash':
        return 'deepseek', _TOGGLE + ('low', 'high', 'max')
    if host in ('api.moonshot.cn', 'api.moonshot.ai'):
        if model in ('kimi-k3', 'kimi-k3.1-pro', 'kimi-k3.1-pro-highspeed'):
            return 'kimi3', ('low', 'high', 'max')
        if model in ('kimi-k2.5', 'kimi-k2.6'):
            return 'kimi', _TOGGLE
    if host == 'ark.cn-beijing.volces.com' and model == 'doubao-seed-2-0-mini-260428':
        # 方舟支持开关，也可通过 reasoning_effort 直接选档。
        return 'ark', _TOGGLE + ('minimal',) + _LEVELS
    if host == 'api.openai.com':
        family = re.sub(r'-\d{4}-\d{2}-\d{2}$', '', model or '')
        if family in _OPENAI_EFFORTS:
            return 'openai', _OPENAI_EFFORTS[family]
        if family in ('o1-preview', 'o1-mini'):
            return 'openai', ()
    if host in ('localhost', '127.0.0.1', '::1') and port == 11434:
        if re.fullmatch(r'gpt-oss(?::(?:latest|20b|120b))?', model or ''):
            return 'ollama', _LEVELS
        if re.fullmatch(r'gemma4(?::(?:latest|e2b|e4b|26b|31b))?', model or ''):
            return 'ollama', _TOGGLE
    return 'generic', ()


def capabilities(base_url, model):
    """返回可直接交给界面的 JSON 数据，不探测网络、不需要 API Key。"""
    # 外挂适配器的生成能力来自 manifest capabilities（缺省值在 adapters 里 merge）。
    # 找不到适配器/不是 adapter:// 时返回 None，下面回退到内置/通用能力。
    adapter_caps = adapters.capabilities(base_url, model)
    if adapter_caps is not None:
        return adapter_caps
    kind, thinking = _profile(base_url, model)
    result = {'thinking': list(thinking), 'temperature': kind not in ('kimi', 'kimi3', 'openai'),
              'temperature_max': 1 if kind == 'anthropic' else 2,
              'max_tokens': True,
              'max_tokens_max': MAX_OUTPUT_TOKENS}
    if kind == 'deepseek':
        result['temperature_requires_off'] = True
    return result


def validate_options(base_url, model, options):
    """只保留显式提供的选项。空字典表示沿用原有生成行为。"""
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise ValueError('生成参数必须是对象。')
    cap = capabilities(base_url, model)
    clean = {}
    for key, value in options.items():
        if key == 'thinking':
            if not isinstance(value, str) or value not in cap['thinking']:
                raise ValueError('该模型不支持所选思考模式。')
        elif key == 'temperature':
            if not cap[key]:
                raise ValueError('该模型不支持调整温度。')
            if cap.get('temperature_requires_off') and options.get('thinking', 'off') != 'off':
                raise ValueError('仅在关闭思考时可以调整该模型的温度。')
            temperature_max = cap.get('temperature_max', 2)
            if type(value) not in (float, int) or not 0 <= value <= temperature_max:
                raise ValueError('温度必须是 0 至 %s 之间的数字。' % temperature_max)
            value = float(value)
        elif key == 'max_tokens':
            if not cap.get('max_tokens', True):
                raise ValueError('该模型不支持设置最大输出 token 数。')
            if type(value) is not int or value < 1:
                raise ValueError('最大输出 token 数必须是正整数。')
            max_tokens_max = cap.get('max_tokens_max', MAX_OUTPUT_TOKENS)
            if value > max_tokens_max:
                raise ValueError('最大输出 token 数不能超过 %d。' % max_tokens_max)
        else:
            raise ValueError('未知生成参数：%s' % key)
        clean[key] = value
    return clean


def generation_fields(base_url, model, options, default_max_tokens):
    """翻译为 Chat Completions 的顶层字段，包括应用原有的默认值。"""
    clean = validate_options(base_url, model, options)
    kind, _ = _profile(base_url, model)
    adapter_caps = adapters.capabilities(base_url, model)
    token_key = 'max_completion_tokens' if kind == 'openai' else 'max_tokens'
    fields = {token_key: clean.get('max_tokens', default_max_tokens)}
    if 'temperature' in clean:
        fields['temperature'] = clean['temperature']
    elif adapter_caps is not None:
        # 外挂适配器支持调温时沿用应用默认 0.4；声明 temperature=False 则不发送。
        if adapter_caps.get('temperature', True):
            fields['temperature'] = 0.4
    elif kind in ('generic', 'ollama'):
        fields['temperature'] = 0.4

    thinking = clean.get('thinking')
    if kind in ('deepseek', 'kimi', 'ark'):
        # 预设默认关闭思考；显式档位由供应商的 reasoning_effort 控制。
        if thinking in (None, 'off', 'on'):
            fields['thinking'] = {'type': 'enabled' if thinking == 'on' else 'disabled'}
        else:
            fields['reasoning_effort'] = thinking
    elif thinking is not None:
        fields['reasoning_effort'] = {'off': 'none', 'on': 'medium'}.get(thinking, thinking)
    return fields
