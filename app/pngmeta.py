# -*- coding: utf-8 -*-
"""从图片文件里直接读出"藏着的"生成信息。

ComfyUI 存 PNG 时会把整张工作流写进去（tEXt 块，键名 prompt / workflow），
A1111 则写一段 parameters 文本。能读到就等于拿到原作者的原始提示词，
一分钱不花、100% 准确——所以它优先级最高，读到就不用再让 AI 猜了。
"""

import json
import re
import struct
import zlib

PNG_SIG = b"\x89PNG\r\n\x1a\n"

# 不可信 PNG 的解析上限：防 IEND 后尾随块、超长块、超多块和文本解压炸弹。
MAX_CHUNKS = 20_000                  # 最多看这么多个块
MAX_CHUNK_LEN = 16 * 1024 * 1024     # 单个块体最大 16 MiB
MAX_PARSE_BYTES = 64 * 1024 * 1024   # 累计处理的块体字节上限
MAX_TEXT_BYTES = 8 * 1024 * 1024     # 解出来的文本总预算


# --------------------------------------------------------------------------
# 一、PNG 文本块解析
# --------------------------------------------------------------------------
def _decode(raw):
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("latin-1", "replace")


def _iter_chunks(data):
    if data[:8] != PNG_SIG:
        return
    i, n = 8, len(data)
    count, used = 0, 0
    while i + 8 <= n and count < MAX_CHUNKS:
        length = int.from_bytes(data[i:i + 4], "big")
        if length > MAX_CHUNK_LEN:      # 不可信的长度字段，直接停止
            return
        ctype = data[i + 4:i + 8]
        body = data[i + 8:i + 8 + length]
        if len(body) < length:
            break
        if used + length > MAX_PARSE_BYTES:   # 累计超限，安全停止
            return
        used += length
        count += 1
        yield ctype, body
        if ctype == b"IEND":
            return                      # IEND 之后的数据一律不看
        i += 12 + length


def _inflate_limited(raw, limit):
    """带输出上限的 zlib 解压；超过 limit 或数据不完整都返回 None。"""
    if limit <= 0:
        return None
    try:
        d = zlib.decompressobj()
        out = d.decompress(raw, limit + 1)
        if len(out) > limit or d.unconsumed_tail or not d.eof:
            return None
        return out
    except Exception:
        return None


def read_png_text(data):
    """取出 PNG 里所有文本块，返回 {键名: 文本}。"""
    out = {}
    budget = MAX_TEXT_BYTES

    def put(key, raw):
        nonlocal budget
        if budget <= 0:
            return
        if len(raw) > budget:           # 预算不够时只留前面一部分
            raw = raw[:budget]
        budget -= len(raw)
        out[_decode(key)] = _decode(raw)

    try:
        for ctype, body in _iter_chunks(data):
            try:
                if ctype == b"tEXt":
                    kw, _, txt = body.partition(b"\x00")
                    put(kw, txt)
                elif ctype == b"zTXt":
                    kw, _, rest = body.partition(b"\x00")
                    if len(rest) < 2 or rest[0] != 0:   # 压缩方法必须是 0
                        continue
                    if budget <= 0:
                        break
                    raw = _inflate_limited(rest[1:], budget)
                    if raw is not None:
                        put(kw, raw)
                elif ctype == b"iTXt":
                    kw, _, rest = body.partition(b"\x00")
                    if len(rest) < 3:       # 压缩标志、方法、语言/键名终符都得有
                        continue
                    compressed = rest[0] == 1
                    rest = rest[2:]          # 跳过压缩标志与方法
                    idx = rest.find(b"\x00")  # 跳过语言标记
                    if idx < 0:
                        continue
                    rest = rest[idx + 1:]
                    idx = rest.find(b"\x00")  # 跳过翻译后的键名
                    if idx < 0:
                        continue
                    rest = rest[idx + 1:]
                    if compressed:
                        if budget <= 0:
                            break
                        rest = _inflate_limited(rest, budget)
                        if rest is None:
                            continue
                    put(kw, rest)
            except Exception:
                continue
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------
# 二、ComfyUI 工作流（API 格式 JSON）里找提示词
# --------------------------------------------------------------------------
_STRING_SOURCES = {"CR Prompt Text": "prompt", "PrimitiveString": "value",
                   "PrimitiveStringMultiline": "value"}
_SAMPLERS = ("KSampler", "KSamplerAdvanced", "CFGGuider", "Guider_Basic")
_IMAGE_OUTPUTS = ("SaveImage", "PreviewImage")
_MODEL_KEYS = ("ckpt_name", "unet_name", "lora_name", "vae_name", "clip_name",
               "clip_name1", "clip_name2", "control_net_name", "model_name")


def _is_link(v):
    """ComfyUI 的连接写法是 ["节点id", 输出序号]。"""
    return (isinstance(v, list) and len(v) == 2
            and isinstance(v[0], (str, int)) and isinstance(v[1], int))


def _walk(prompt, start_id, limit=400):
    """从某个节点往上广度遍历，产出 (节点id, 节点字典)。"""
    seen, queue = set(), [str(start_id)]
    while queue and len(seen) < limit:
        nid = queue.pop(0)
        if nid in seen or nid not in prompt:
            continue
        seen.add(nid)
        node = prompt[nid]
        if not isinstance(node, dict):
            continue
        yield nid, node
        ins = node.get("inputs") or {}
        if isinstance(ins, dict):
            for v in ins.values():
                if _is_link(v):
                    queue.append(str(v[0]))


def _inputs(node):
    ins = node.get("inputs")
    return ins if isinstance(ins, dict) else {}


def _linked_node(prompt, link):
    if _is_link(link) and type(link[1]) is int and link[1] == 0:
        return prompt.get(str(link[0]), {})
    return {}


def _text_from(prompt, link):
    """只解释已知编码器和字符串节点；None 表示无法确定，空串是有效文本。"""
    encoder = _linked_node(prompt, link)
    if encoder.get("class_type") != "CLIPTextEncode":
        return None
    visits = 0

    def resolve(value, path):
        nonlocal visits
        visits += 1
        if visits > 400 or len(path) > 64:
            return None
        if isinstance(value, str):
            return value
        node = _linked_node(prompt, value)
        if not node or str(value[0]) in path:
            return None
        path = path | {str(value[0])}
        cls = node.get("class_type")
        ins = _inputs(node)
        if isinstance(cls, str) and cls in _STRING_SOURCES:
            return resolve(ins.get(_STRING_SOURCES[cls]), path)
        if cls != "JoinStringMulti" or ins.get("return_list", False) is not False:
            return None
        count = ins.get("inputcount")
        delimiter = ins.get("delimiter")
        if type(count) is not int or not 1 <= count <= 400 or not isinstance(delimiter, str):
            return None
        parts = []
        for index in range(1, count + 1):
            part = resolve(ins.get(f"string_{index}"), path)
            if part is None:
                return None
            parts.append(part)
        if sum(map(len, parts)) + (count - 1) * len(delimiter) > 1_000_000:
            return None
        return delimiter.join(parts)

    return resolve(_inputs(encoder).get("text"), set())


def _collect_names(prompt, link):
    """顺着模型连接往上收集 checkpoint / lora / vae 等文件名。"""
    names = {"ckpt": [], "lora": [], "vae": [], "clip": [], "unet": []}
    if not _is_link(link):
        return names
    for _nid, node in _walk(prompt, link[0]):
        ins = _inputs(node)
        cls = str(node.get("class_type", ""))
        for k in _MODEL_KEYS:
            v = ins.get(k)
            if not isinstance(v, str) or not v:
                continue
            if k == "ckpt_name":
                bucket = "ckpt"
            elif k == "lora_name":
                bucket = "lora"
            elif k == "vae_name":
                bucket = "vae"
            elif k.startswith("clip_name"):
                bucket = "clip"
            elif k == "unet_name":
                bucket = "unet"
            else:
                bucket = "ckpt"
            if v not in names[bucket]:
                names[bucket].append(v)
    return names


def _find_sampler(prompt):
    """已知图片输出沿 images → samples 追踪；无输出的 API 片段要求唯一采样器。"""
    outputs = [n for n in prompt.values() if n.get("class_type") in _IMAGE_OUTPUTS]
    if not outputs:
        # 只接受终点确实是采样器的 API 片段；未知输出/后处理不能证明归属。
        consumed = {str(v[0]) for n in prompt.values() for v in _inputs(n).values() if _is_link(v)}
        terminals = [n for nid, n in prompt.items() if nid not in consumed]
        if len(terminals) == 1 and terminals[0].get("class_type") in _SAMPLERS:
            return terminals[0]
        return None

    candidate = None
    for output in outputs:
        decode = _linked_node(prompt, _inputs(output).get("images"))
        if decode.get("class_type") not in ("VAEDecode", "VAEDecodeTiled"):
            return None
        sampler = _linked_node(prompt, _inputs(decode).get("samples"))
        if sampler.get("class_type") == "SamplerCustomAdvanced":
            sampler = _linked_node(prompt, _inputs(sampler).get("guider"))
        if sampler.get("class_type") not in _SAMPLERS:
            return None
        if candidate is not None and candidate is not sampler:
            return None
        candidate = sampler
    return candidate


def _find_size(prompt, latent_link):
    node = _linked_node(prompt, latent_link)
    if node.get("class_type") in ("EmptyLatentImage", "EmptySD3LatentImage"):
        ins = _inputs(node)
        w, h = ins.get("width"), ins.get("height")
        if type(w) is int and type(h) is int and w > 0 and h > 0:
            return w, h
    return None


def extract_comfy(prompt_text):
    """把 ComfyUI 的 prompt JSON 解析成 {正向, 负向, 参数}。"""
    try:
        graph = json.loads(prompt_text)
    except Exception:
        return None
    if not isinstance(graph, dict):
        return None
    prompt = {str(k): v for k, v in graph.items() if isinstance(v, dict)}
    if not prompt:
        return None

    sampler = _find_sampler(prompt)
    if sampler is None:
        return None
    ins = _inputs(sampler)
    positive = _text_from(prompt, ins.get("positive"))
    if positive is None or not positive.strip():
        return None
    negative = _text_from(prompt, ins.get("negative"))

    params = {}
    for key, label in (("seed", "种子"), ("noise_seed", "种子"), ("steps", "步数"),
                       ("cfg", "引导强度"), ("sampler_name", "采样器"),
                       ("scheduler", "调度器"), ("denoise", "重绘幅度")):
        v = ins.get(key)
        if key in ("seed", "noise_seed") and _is_link(v):
            source = _linked_node(prompt, v)
            seed = _inputs(source).get("seed")
            v = seed if source.get("class_type") == "SeedNode" and type(seed) is int else None
        if isinstance(v, (int, float, str)) and v != "" and label not in params:
            params[label] = v

    names = _collect_names(prompt, ins.get("model"))
    if not names["ckpt"] and not names["unet"]:
        names2 = _collect_names(prompt, None)
        for k in names:
            if not names[k]:
                names[k] = names2[k]
    if names["ckpt"]:
        params["底模"] = ", ".join(names["ckpt"])[:120]
    if names["unet"]:
        params["扩散模型"] = ", ".join(names["unet"])[:120]
    if names["lora"]:
        params["LoRA"] = ", ".join(names["lora"])[:160]

    size = _find_size(prompt, ins.get("latent_image"))
    if size:
        params["尺寸"] = "%d x %d" % size

    result = {"positive": positive, "negative": negative or "", "params": params}
    if negative is None:
        result["warnings"] = ["无法还原负向提示词，仅提取了正向提示词。"]
    return result


# --------------------------------------------------------------------------
# 三、A1111 / SD WebUI 的 parameters 文本
# --------------------------------------------------------------------------
_A1111_KEYS = ("Steps", "Sampler", "CFG scale", "Seed", "Size", "Model",
               "Model hash", "VAE", "Clip skip", "Denoising strength")


def parse_a1111(text):
    if not text or "Steps:" not in text:
        return None
    body, _, tail = text.rpartition("Steps:")
    body = body.rstrip("\n")
    tail = "Steps:" + tail

    positive, negative = body, ""
    for marker in ("\nNegative prompt:", "\nNegative Prompt:"):
        if marker in body:
            positive, _, negative = body.partition(marker)
            break

    params = {}
    for part in re.split(r",\s*(?=[A-Z][A-Za-z ]*:)", tail):
        k, _, v = part.partition(":")
        if k.strip() in _A1111_KEYS and v.strip():
            params[k.strip()] = v.strip()

    return {"positive": positive.strip(), "negative": negative.strip(), "params": params}


# --------------------------------------------------------------------------
# 四、总入口
# --------------------------------------------------------------------------
def read_metadata(data):
    """返回 {found, source, positive, negative, params}；读不到则 found=False。"""
    result = {"found": False, "source": "", "positive": "", "negative": "", "params": {}}

    if data[:8] == PNG_SIG:
        texts = read_png_text(data)
        if "prompt" in texts:
            got = extract_comfy(texts["prompt"])
            if got:
                result.update(got)
                result["source"] = "ComfyUI"
                result["found"] = True
                return result
            result["source"] = "ComfyUI"
            result["warnings"] = ["检测到工作流，但无法唯一确定输出图像的完整正向提示词。"]
        if "parameters" in texts:
            got = parse_a1111(texts["parameters"])
            if got:
                result.update(got)
                result["source"] = "Stable Diffusion WebUI"
                result["found"] = True
                return result

    # 有些软件把 A1111 文本塞进 JPEG 的注释段
    if data[:2] == b"\xff\xd8":
        idx = data.find(b"Steps:")
        if idx > 0:
            chunk = data[max(0, idx - 4000):idx + 2000]
            chunk = chunk.split(b"UNICODE")[-1]
            try:
                got = parse_a1111(chunk.decode("utf-8", "ignore"))
            except Exception:
                got = None
            if got:
                result.update(got)
                result["source"] = "Stable Diffusion WebUI (JPEG)"
                result["found"] = True
                return result

    return result
