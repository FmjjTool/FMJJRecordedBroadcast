"""整张海报的四向证据。缩略图只用于分析，不用于最终输出。"""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageOps

from ..scan_crop.l4_orientation import dominant, face_evidence, text_evidence


_TURNS = (0, 90, 180, 270)


def _margin_direction(image):
    """印刷校样左上角的连续 CMYK 色条，或长横幅下沿与大标题分离的小字行。"""
    rgb = np.asarray(image.convert("RGB"), np.int16)
    hints = []
    for cw in _TURNS:
        q = np.rot90(rgb, -cw // 90)
        h, w = q.shape[:2]
        if h < 160 or w < 160:
            continue
        band = q[:int(.04*h), :int(.4*w)]
        r, g, b = band.transpose(2, 0, 1)
        cyan = (g - r > 35) & (b - r > 55)
        magenta = (r - g > 38) & (b - g > -20)
        yellow = (r - b > 50) & (g - b > 40)
        black = (np.ptp(band, axis=2) < 36) & (band.mean(2) < 133)
        for step in range(max(3, w // 220), max(4, w // 80)):
            if (cyan[:, :-3*step] & magenta[:, step:-2*step] & yellow[:, 2*step:-step]
                    & black[:, 3*step:]).sum() >= max(7, step**2 // 5):
                hints.append(cw)
                break
        if w < h * 2.25:
            continue
        gray = q.mean(2)
        strokes = (abs(gray[:, 2:] - gray[:, :-2]) > 55).sum(1)
        margin = int(h * .115)
        # 行间应有明显空隙，避免整幅纹理和上下对称的装饰边产生方向票。
        footer = strokes[-margin:-3]
        if (footer.max() > w * .065 and np.count_nonzero(footer > w * .045) >= 5
                and strokes[3:margin].max() < w * .02
                and strokes[-margin-8:-margin+4].min() < footer.max() * .45):
            hints.append(cw)
    return hints[0] if len(set(hints)) == 1 else None


def choose_poster(image, detect, check):
    """全文、局部增对比和中心放大互证。文字与弱脸框冲突时要求第二份证据。"""
    texts = dict.fromkeys(_TURNS, 0.)
    scores = dict.fromkeys(_TURNS, 0.)
    hits = dict.fromkeys(_TURNS, 0)
    contrast = ImageOps.autocontrast(image.convert("L"), cutoff=2)
    small = contrast.copy()
    small.thumbnail((400, 400), resample=Image.Resampling.LANCZOS)
    w, h = image.size
    center = contrast.crop((round(w*.22), round(h*.22), round(w*.78), round(h*.78)))
    for k, (view, side) in enumerate(((image, 900), (small, max(small.size)), (image, 540),
                                       (center, max(center.size)), (contrast, 1200))):
        check()
        result = detect(view, side)
        if not result:
            break
        for cw in _TURNS:
            row = result.get(cw, {})
            text = text_evidence(row.get("text"))
            texts[cw] += text
            width, height = view.size if cw % 180 == 0 else view.size[::-1]
            scale = side / max(width, height)
            strength = face_evidence(row.get("faces"), round(width*scale), round(height*scale))
            if strength >= .001:
                hits[cw] += 1
                scores[cw] += min(.12, strength)
        if k == 1:
            margin = _margin_direction(image)
            if margin is not None and max(texts.values()) < 7:
                return margin
        if k >= 1:
            text = dominant(texts, 8., 1.45, 3.)
            if text is not None:
                return text
            face = dominant(scores, .0025, 1.65, .002)
            if face is not None and hits[face] >= 2 and max(texts.values()) <= max(4., texts[face]):
                return face
    face = dominant(scores, .006, 2., .004)
    if face is not None and (hits[face] >= 2 or max(texts.values()) < 4.):
        return face
    return 0
