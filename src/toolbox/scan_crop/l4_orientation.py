"""L4 朝向后处理层。

handler 签名：``(context, pieces) -> LayerResult | list``。
内建 ``builtin.orientation`` 按分支执行判向、细倾角校正和残边裁切。
扩展可检查或改写 ``quarter_turn / fine_tilt / work``，须保持回放参数一致。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L4_ORIENTATION
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def text_evidence(text: str) -> float:
    """单独评价汉字和拉丁字母。几个孤立的符号、数字或乱码不能触发翻转。"""
    if not isinstance(text, str):
        return 0.0
    visible = [ch for ch in text if not ch.isspace()]
    letters = [ch for ch in visible if ch.isascii() and ch.isalpha()]
    han = sum("\u4e00" <= ch <= "\u9fff" for ch in visible)
    noise = len(visible) - len(letters) - han
    latin = 0.0
    if len(letters) >= 4:
        vowels = sum(ch.lower() in "aeiou" for ch in letters)
        latin = len(letters) * 0.5 + vowels * 0.9
    if han < 4 and not latin:
        return 0.0
    return max(0., latin + han * 0.9 - noise * 0.16)


def face_evidence(faces, width: int, height: int) -> float:
    """只计图内有效人脸；多脸互相印证，避免密集小图标靠数量压过主体。"""
    if width <= 0 or height <= 0 or not isinstance(faces, (tuple, list)):
        return 0.
    areas = []
    for box in faces:
        if (not isinstance(box, (tuple, list)) or len(box) != 4
                or not all(type(v) in (int, float) and 0 <= v <= max(width, height) for v in box)):
            continue
        x, y, w, h = box
        if (min(w, h) < 8 or x + w > width + 1 or y + h > height + 1
                or not 0.55 <= w / h <= 1.65):
            continue
        # 侧倒构图容易把同一张脸横着重复框选。宽扁框或画面底缘的小误检降低权重。
        area = w * h / (width * height)
        if w > h * 1.05:
            area *= .2
        cy = (y + .5 * h) / height
        if cy > .72:
            area *= .38
        elif cy < .42:
            area *= 1.2
        if area < .005 and min((x + .5 * w) / width, 1 - (x + .5 * w) / width) < .15:
            area *= .25
        areas.append(area)
    areas.sort(reverse=True)
    return sum(areas[:1]) + 0.5 * sum(areas[1:4])


def dominant(scores, minimum, ratio, margin):
    (angle, best), (_, second) = sorted(scores.items(), key=lambda row: -row[1])[:2]
    if best >= minimum and best >= max(second * ratio, second + margin):
        return angle
    return None


def choose_direction(observations, *, allow_single_face=False, sheet=False):
    """返回已确认的角度和文字证据标志。None 表示证据不足，与确认正向的 0 区分。"""
    if not observations:
        return None, False
    turns = (0, 90, 180, 270)
    texts = {cw: sum(row[0][cw] for row in observations) for cw in turns}
    faces = {cw: sum(row[1][cw] for row in observations) for cw in turns}
    text = dominant(texts, 3.9 if sheet else 5.5, 1.35, 1.15)
    face = dominant(faces, .006, 1.65, .0015)
    if face is not None:
        hits = sum(row[1][face] >= .0015 for row in observations)
        if hits < 2 and not (allow_single_face and faces[face] >= .012):
            face = None
    if text is not None:
        if face not in (None, text):
            # 两个方向都有字时，主体人脸和部分文字相互印证，优先于杂乱的横向小字。
            if texts[face] >= .4 * texts[text] and faces[face] > .015:
                return face, False
            if texts[text] < 11.:
                return None, False
        return text, True
    if face is None:
        return None, False
    if max(texts.values()) >= 5.5 and texts[face] < .4 * max(texts.values()):
        return None, False
    return face, False


def _postcode_row(gray):
    """明信片左上角的六个空心邮编方格。必须同时有等距上下横线和十二条竖线。"""
    import numpy as np

    h, w = gray.shape
    if not 1.2 < w / h < 1.95:
        return False
    corner = gray[:round(h * .23), :round(w * .67)].astype(np.int16)
    if corner.mean() < 190:
        return False
    ink = corner < np.percentile(corner, 70) - 28
    # 行投影查找六个等宽横笔画。合并因抗锯齿产生的相邻行。
    for y in np.flatnonzero(ink.sum(1) > .16 * w):
        runs = np.flatnonzero(np.diff(np.r_[False, ink[y], False])).reshape(-1, 2)
        runs = runs[(np.diff(runs, axis=1)[:, 0] > w * .026) & (np.diff(runs, axis=1)[:, 0] < w * .10)]
        for start in range(len(runs)-5):
            cells = runs[start:start+6]
            pitch = np.diff(cells[:, 0])
            widths = cells[:, 1] - cells[:, 0]
            span = int(np.median(widths))
            if (cells[0, 0] > w * .09 or np.ptp(pitch) > .15 * pitch.mean()
                    or np.ptp(widths) > .19 * span or min(pitch) < 1.12 * span):
                continue
            strip = ink[y:y + round(span * 1.25)]
            if span < 11 or len(strip) < span * .85:
                continue
            strength = []
            for left, right in cells:
                inside = strip[4:round(.8*span), left+4:right-4]
                legs = [strip[:round(.78*span), max(0,x-3):x+4].any(axis=1).mean()
                        for x in (left, right-1)]
                bottom = strip[round(span*.80):, left:right].mean(axis=1)
                strength.append(inside.size and bottom.size and inside.mean() < .16
                                and min(legs) > .72 and bottom.max() > .73)
            if sum(strength) >= 5:
                return True
    return False


def postal_direction(gray):
    import numpy as np

    turns = [t for t in range(4) if _postcode_row(np.rot90(gray, -t))]
    return turns[0] * 90 if len(turns) == 1 else None


def consistent_direction(samples):
    """两种尺寸独立复核。只有同一位置、相近面积的主脸或重复文字才支持转向。"""
    if len(samples) != 2:
        return None, False
    turns = (0, 90, 180, 270)
    scores = dict.fromkeys(turns, 0.)
    texts = dict.fromkeys(turns, 0.)
    for turn in turns:
        rows = []
        weights = []
        for width, height, evidence in samples:
            w, h = (height, width) if turn % 180 else (width, height)
            faces = []
            row = evidence.get(turn, {})
            weights.append(text_evidence(row.get("text", "")))
            for face in row.get("faces", ()):
                if not face_evidence([face], w, h):
                    continue
                x, y, fw, fh = face
                cx, cy = (x + fw/2) / w, (y + fh/2) / h
                area = fw * fh / (w * h)
                if (.58 <= fw/fh <= 1.08 and .08 < cx < .92 and .06 < cy < .72
                        and .004 <= area <= .40):
                    faces.append((cx, cy, fw/w, fh/h))
            rows.append(faces)
        for x, y, fw, fh in rows[0]:
            if any(abs(x-u) < .05 and abs(y-v) < .05 and .65 < a/fw < 1.5 and .65 < b/fh < 1.5
                   for u, v, a, b in rows[1]):
                scores[turn] += fw * fh
        if min(weights) >= 2.8:
            texts[turn] = sum(weights)
    face = dominant(scores, .008, 1.55, .002)
    text = dominant(texts, 5.8, 1.7, 2.)
    if text is not None:
        other = max(sum(text_evidence(data.get(t, {}).get("text", "")) for _, _, data in samples)
                    for t in turns if t != text)
        if other * 2 > texts[text]:
            text = None
    if text is not None and (face is None or scores[face] < .015):
        return text, True
    return face, False


def register_orientation_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)
