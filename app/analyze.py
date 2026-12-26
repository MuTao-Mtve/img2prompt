# -*- coding: utf-8 -*-
"""反推主流程：读图 → 先看有没有内嵌信息 → 没有就让模型看图写 → 整理成可编辑的几块。"""

import base64
import io
import math
import time

from PIL import Image, ImageOps

from . import config, llm, pngmeta

# 单张图最多接受的像素数：超了先让用户缩小，避免 Pillow 整幅解码把内存吃光。
MAX_IMAGE_PIXELS = 40_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
_PIXELS_TOO_MANY = "图片像素太多（最多 4000 万像素），请先缩小后再试。"

# 界面上的可编辑字段：(内部键, 显示名, 占位提示)
FIELDS = [
    ("subject",     "主体",     "画面里是谁、有几个"),
    ("appearance",  "外观细节", "发型、服装、配饰"),
    ("expression",  "动作表情", "表情、姿势、视线"),
    ("scene",       "场景背景", "环境、背景、道具"),
    ("composition", "构图镜头", "景别、视角、构图"),
    ("lighting",    "光线",     "光源方向、明暗"),
    ("color",       "色彩氛围", "主色调、饱和度"),
    ("style",       "风格画风", "画风、媒介、流派"),
    ("quality",     "画质修饰", "细节与画质词"),
]

SYSTEM_PROMPT = """你是资深的 AI 绘画提示词工程师。用户给你一张图，你要反向写出能复现这张图的中文提示词。

只输出一个 JSON 对象，不要解释，不要加代码块标记。字段如下：
{
  "summary": "一句话概括画面",
  "subject": "画面主体是什么、有几个",
  "appearance": "主体的外貌、发型、服装、配饰",
  "expression": "表情、动作、姿势、视线",
  "scene": "环境、背景、道具",
  "composition": "景别、视角、构图方式",
  "lighting": "光线类型、光源方向、明暗对比",
  "color": "主色调、饱和度、整体色调",
  "style": "画风、媒介、流派",
  "quality": "画质与细节修饰词",
  "tags": "英文标签, 逗号分隔, 10 到 20 个",
  "negative": "不建议出现的元素",
  "aspect": "宽高比，例如 3:4"
}

要求：
1. 每个字段写简短词组，不超过 40 字，不要写成完整句子。
2. 只写图上确实看得见的内容；看不出来就留空字符串 ""。
3. style 只写流派或画风（例如"日系厚涂插画""电影感写实摄影"），不要出现具体画师姓名。
4. 这些提示词是给图像生成模型用的，描述要具体、可直接使用。
5. 画面里出现文字时，在 scene 里写明文字内容。
6. tags 用英文，其余字段一律用中文。"""


def prepare_image(data, max_edge=1280):
    """把原图缩到合适大小并转成 JPEG，同时返回原图尺寸。"""
    try:
        im = Image.open(io.BytesIO(data))
        orig_w, orig_h = im.size
        # 先按文件头尺寸拒绝，别等到 exif_transpose 整幅解码时才发现内存不够。
        if orig_w * orig_h > MAX_IMAGE_PIXELS:
            raise ValueError(_PIXELS_TOO_MANY)
        # JPEG 在解码阶段就按比例降采样，exif_transpose 不用解整幅原图。
        if im.format == "JPEG":
            im.draft("RGB", (max_edge, max_edge))
        im = ImageOps.exif_transpose(im)

        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        im.thumbnail((max_edge, max_edge), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88, optimize=True)
        raw = buf.getvalue()
        url = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
        return url, (orig_w, orig_h), raw
    except Image.DecompressionBombError:
        # Pillow 超过两倍上限会直接抛这个异常，统一转成友好提示。
        raise ValueError(_PIXELS_TOO_MANY)


def guess_aspect(w, h):
    """把像素尺寸归到常见宽高比上。"""
    if not w or not h:
        return ""
    r = w / h
    for name, val in (("1:1", 1.0), ("4:3", 4 / 3), ("3:4", 3 / 4),
                      ("3:2", 1.5), ("2:3", 2 / 3), ("16:9", 16 / 9), ("9:16", 9 / 16)):
        if abs(r - val) < 0.06:
            return name
    g = math.gcd(int(w), int(h))
    return "%d:%d" % (w // g, h // g)


def suggest_size(w, h, area=1024 * 1024):
    """按比例给出一个建议出图尺寸（对齐到 16 的倍数）。"""
    if not w or not h:
        return "1024 x 1024"
    r = w / h
    ow = math.sqrt(area * r)
    oh = ow / r
    ow = max(512, min(1600, int(round(ow / 16)) * 16))
    oh = max(512, min(1600, int(round(oh / 16)) * 16))
    return "%d x %d" % (ow, oh)


def _as_text(v):
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, list):
        return "，".join(str(x).strip() for x in v if str(x).strip())
    if v is None:
        return ""
    return str(v).strip()


def normalize_ir(obj):
    """把模型返回的 JSON 整理成固定字段，缺的补空。"""
    ir = {}
    for key, _label, _ph in FIELDS:
        ir[key] = _as_text((obj or {}).get(key))
    ir["summary"] = _as_text((obj or {}).get("summary"))
    ir["tags"] = _as_text((obj or {}).get("tags"))
    ir["negative"] = _as_text((obj or {}).get("negative"))
    ir["aspect"] = _as_text((obj or {}).get("aspect"))
    return ir


def assemble(ir):
    """把几块字段拼成一段可直接用的提示词。"""
    parts = []
    for key, _label, _ph in FIELDS:
        v = (ir.get(key) or "").strip().strip("，,。 ")
        if v:
            parts.append(v)
    text = "，".join(parts)
    return text + "。" if text else ""


def analyze(data, cfg, force_model=True):
    """完整流程，返回给界面的结果字典。"""
    started = time.time()
    out = {
        "ok": True,
        "meta": {"found": False, "source": "", "positive": "", "negative": "", "params": {}},
        "ir": {}, "prompt": "", "tags": "", "negative": "", "summary": "",
        "aspect": "", "size": "", "elapsed": 0, "model": "", "error": "", "raw": "", "raw_chars": 0,
    }

    # 1. 尺寸与缩放（这一步不依赖模型，先算出来）
    try:
        data_url, (w, h), _small = prepare_image(data, cfg.get("max_edge", 1280))
        out["aspect"] = guess_aspect(w, h)
        out["size"] = suggest_size(w, h)
        out["pixels"] = "%d x %d" % (w, h)
    except Exception as e:
        out["ok"] = False
        out["error"] = "这张图打不开，可能不是常见图片格式或文件损坏（%s）" % e
        return out

    # 2. 先看图片里有没有现成的提示词
    try:
        out["meta"] = pngmeta.read_metadata(data)
    except Exception:
        pass

    # 3. 让模型看图反推
    provider = cfg.get("provider", "local")
    conf = cfg.get(provider) or {}
    out["model"] = conf.get("model", "")

    if not force_model:
        out["elapsed"] = round(time.time() - started, 2)
        return out

    hint = ""
    if out["meta"].get("found") and out["meta"].get("positive"):
        pos = out["meta"].get("positive") or ""
        neg = out["meta"].get("negative") or ""
        hint = ("\n\n这张图文件里内嵌了原作者使用的提示词，请以它为主要依据做结构化整理"
                "（触发词、加权符号可以保留在 subject 或 style 里）：\n"
                "正向：%s\n负向：%s" % (pos, neg))

    user_text = "请分析这张图片，按要求的 JSON 格式输出。" + hint

    try:
        raw = llm.chat_vision(
            base_url=conf.get("base_url", ""),
            api_key=conf.get("api_key", ""),
            model=conf.get("model", ""),
            system=SYSTEM_PROMPT,
            user_text=user_text,
            image_data_url=data_url,
            timeout=int(cfg.get("timeout", 240)),
            provider=provider,
            options=config.model_options(cfg, provider, conf.get("base_url"), conf.get("model")),
        )
        out["raw_chars"] = len(raw)
        out["raw"] = raw[:1500]
        obj = llm.extract_json(raw)
        if not obj:
            raise llm.LLMError("模型没按 JSON 格式回答，可以点「重新反推」再试一次，"
                               "或换一个能力强一点的模型。")
        ir = normalize_ir(obj)
        if not ir.get("aspect"):
            ir["aspect"] = out["aspect"]
        out["ir"] = ir
        # 保险：宽高比一律以图片实际像素为准
        ir["aspect"] = out["aspect"] or ir["aspect"]
        out["prompt"] = assemble(ir)
        out["tags"] = ir["tags"]
        out["negative"] = ir["negative"]
        out["summary"] = ir["summary"]
    except llm.LLMError as e:
        out["ok"] = False
        out["error"] = str(e)

    out["elapsed"] = round(time.time() - started, 2)
    return out
