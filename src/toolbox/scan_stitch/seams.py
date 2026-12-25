"""按重叠区亮度、纹理和真实覆盖范围选接缝，最终只混合接缝两侧的窄带。"""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from .records import Layer, Poster, PREVIEW, check_size


def project(matrix, points):
    return ((points @ matrix[:2, :2].T + matrix[:2, 2])
            / (points @ matrix[2, :2] + matrix[2, 2])[..., None])


def _preview_layer(thumb, size, quad, mat, out_size, scale):
    target = np.diag([scale, scale, 1.]) @ mat
    inverse = np.diag([thumb.width / size[0], thumb.height / size[1], 1.]) @ np.linalg.inv(target)
    coeff = tuple((inverse / inverse[2, 2]).ravel()[:8])
    image = thumb.transform(out_size, Image.Transform.PERSPECTIVE, coeff, Image.Resampling.BILINEAR)
    mask = Image.new('L', out_size)
    ImageDraw.Draw(mask).polygon([tuple(p) for p in project(target, quad)], fill=255)
    return np.asarray(image), np.asarray(mask) != 0


def _least_cost(cost, valid):
    """在连续的交叠带内寻找绕开文字和五官的最小代价路径。"""
    start = valid.argmax(1)
    stop = valid.shape[1] - valid[:, ::-1].argmax(1)
    widths = stop - start
    good = np.flatnonzero(valid.any(1) & (widths >= 8))
    if not len(good):
        raise ValueError("有效交叠区过窄")
    rows = np.arange(good[0], good[-1] + 1)
    middle = (start + stop) / 2
    cols = np.arange(valid.shape[1])
    deviation = (cols[None, :] - middle[rows, None]) / np.maximum(1, widths[rows, None])
    score = cost[rows] + 34 * deviation ** 2
    score[~valid[rows] | (abs(deviation) > .37)] += 500
    steps = np.empty(score.shape, np.int8)
    acc = score[0]
    for y in range(1, len(rows)):
        prev = np.pad(acc, 1, constant_values=np.inf)
        choices = np.array([prev[:-2] + .7, acc, prev[2:] + .7])
        steps[y] = choices.argmin(0) - 1
        acc = score[y] + choices.min(0)
    line = np.empty(len(rows), np.int32)
    line[-1] = acc.argmin()
    for y in range(len(rows)-1, 0, -1):
        line[y - 1] = line[y] + steps[y, line[y]]
    return np.interp(np.arange(len(valid)), rows, line)


def _join(canvas, cover, layer, mask):
    shared = cover & mask
    if shared.sum() < 128 or (mask & ~cover).sum() < mask.sum() * .02:
        raise ValueError("海报缺少互补区域")
    # 以真正新增的面积决定接缝方向，反向补扫也可以沿短边衔接。
    coords = np.indices(mask.shape, dtype=np.float32)
    distance = np.array([v[mask & ~cover].mean() - v[shared].mean() for v in coords])[::-1]
    axis = int(abs(distance).argmax())
    sign = 1 if distance[axis] > 0 else -1
    delta = canvas.astype(np.int16) - layer.astype(np.int16)
    offset = np.rint(np.median(delta[shared], axis=0)).astype(np.int16).clip(-12, 12)
    cost = abs(delta - offset).mean(2).clip(0, 65)
    luma = layer.mean(2, dtype=np.float32)
    dy, dx = np.gradient(luma)
    cost += np.minimum(32, abs(dx) + abs(dy)) * .55
    line = _least_cost(cost.T if axis else cost, shared.T if axis else shared)
    choose = sign * (coords[1-axis] - (line[None, :] if axis else line[:, None])) > 0
    use = mask & (~cover | choose)
    canvas[use] = (layer[use].astype(np.int16) + offset).clip(0, 255).astype(np.uint8)
    return tuple(offset.tolist()), axis, sign, line


def compose(group, scans, sources, matrices, size, get_thumb, orient, check):
    check_size(size)
    scale = min(1., PREVIEW / max(size))
    w, h = [round(x * scale) for x in size]
    if min(w, h) < 64:
        raise ValueError("海报过窄")
    cover = np.zeros((h, w), bool)
    canvas = np.full((h, w, 3), 245, np.uint8)
    locations = {i: project(matrices[i], scans[i].boundary.quad).mean(0) for i in group}
    direction = int(np.ptp(list(locations.values()), axis=0).argmax())
    order = sorted(group, key=lambda i: locations[i][direction])
    layers = []
    for i in order:
        check()
        quad = scans[i].boundary.quad
        mat = matrices[i]
        pixels, valid = _preview_layer(get_thumb(i), scans[i].size, quad, mat, (w, h), scale)
        if not layers:
            canvas[valid] = pixels[valid]
            offset, axis, sign, seam = (0, 0, 0), 0, 1, ()
        else:
            offset, axis, sign, line = _join(canvas, cover, pixels, valid)
            length = min(PREVIEW, size[1-axis])
            seam = tuple(np.rint(np.interp(np.linspace(0, len(line)-1, length),
                                           np.arange(len(line)), line) / scale).astype(int).tolist())
        cover |= valid
        layers.append(Layer(sources[i], tuple(mat.ravel().tolist()), tuple(map(tuple, quad.tolist())),
                            offset, axis, sign, seam))
    if cover.mean() < .86:
        raise ValueError("海报空缺过大")
    check()
    turn = orient(Image.fromarray(canvas))
    poster = Poster(size, tuple(layers), turn)
    poster.validate(sources[group[0]].path)
    return poster


def blend_strip(target, source, layer, top, left, size):
    """输入与输出为 RGBA 字节视图。无交叠处直接保留原始像素，缺扫处保持透明。"""
    height, width = target.shape[:2]
    visible = source[:, :, 3] > 0
    if not visible.any():
        return
    for i, bias in enumerate(layer.offset):
        if bias:
            source[:, :, i] = (source[:, :, i].astype(np.int16) + bias).clip(0, 255)
    if not layer.seam:
        target[:] = source
        return
    if layer.axis:
        source, target, visible = source.transpose(1, 0, 2), target.transpose(1, 0, 2), visible.T
        top, left, width, height = left, top, height, width
    path = np.interp(np.arange(top, top + height),
                     np.linspace(0, size[1-layer.axis]-1, len(layer.seam)), layer.seam)
    distance = (np.arange(left, left + width, dtype=np.float32) - path.astype(np.float32)[:, None]) * layer.sign
    # 约 0.2% 的局部过渡，细线或高反差交界处再缩窄，以免产生双影。
    band = max(2., min(16., max(size) * .0015))
    existing = target[:, :, 3] > 0
    take = visible & (~existing | (distance >= band))
    np.copyto(target, source, where=take[:, :, None])
    overlap = visible & existing & (abs(distance) < band)
    if not overlap.any():
        return
    before, after = target[overlap].astype(np.float32), source[overlap].astype(np.float32)
    contrast = abs(before - after).max(1)
    fade = np.clip(.5 + .5 * distance[overlap] / np.where(contrast > 38, 1., band), 0, 1)
    target[overlap] = np.rint(before + (after - before) * fade[:, None]).astype(np.uint8)
