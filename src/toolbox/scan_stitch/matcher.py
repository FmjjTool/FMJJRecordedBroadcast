"""不依赖文件名的扫描件配对。原生像素坐标，所有变换限于刚体运动。"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np
from PIL import Image, ImageFilter


@dataclass(frozen=True)
class Features:
    size: tuple[int, int]
    points: np.ndarray
    vectors: np.ndarray
    scale: float


@dataclass(frozen=True)
class Match:
    matrix: np.ndarray  # 第二张原图 → 第一张原图
    count: int
    residual: float
    spread: float


def rotation(degrees):
    rad = math.radians(degrees)
    c, s = math.cos(rad), math.sin(rad)
    return np.array(((c, -s, 0.), (s, c, 0.), (0., 0., 1.)))


def apply(matrix, xy):
    return xy @ matrix[:2, :2].T + matrix[:2, 2]


def corners(size):
    w, h = size
    return np.array(((0., 0.), (w - 1., 0.), (w - 1., h - 1.), (0., h - 1.)))


def _smooth(data, radius=2):
    # 可分离方窗，避免造出 H × W × 窗宽 × 窗高 的大数组。
    for axis in (0, 1):
        data = sum(np.roll(data, i, axis=axis) for i in range(-radius, radius + 1))
    return data / (2 * radius + 1) ** 2


def describe(thumb: Image.Image, size: tuple[int, int]) -> Features | None:
    """分区选取二维角点，以局部亮度相关性匹配，忽略扫描亮度与色偏。"""
    size = tuple(size)
    scale = max(size) / 960.
    w, h = (round(x / scale) for x in size)
    if min(w, h) < 100 or min(size) < 240:
        return None
    gray = thumb.convert('L').resize((w, h), Image.Resampling.LANCZOS)
    pix = np.asarray(gray.filter(ImageFilter.GaussianBlur(1.15)), dtype=np.float32)
    dy, dx = np.gradient(pix)
    xx, xy, yy = _smooth(dx * dx), _smooth(dx * dy), _smooth(dy * dy)
    score = (xx * yy - xy * xy) / (xx + yy + 1.)
    margin = 17
    score[:margin] = score[-margin:] = 0
    score[:, :margin] = score[:, -margin:] = 0
    # 每个小区仅留一个局部极大值，防止密集标题挤掉纹理较少的外侧。
    peaks = np.ones(score.shape, dtype=bool)
    for axis in (0, 1):
        for delta in (-3, -2, -1, 1, 2, 3):
            peaks &= score >= np.roll(score, delta, axis=axis)
    ys, xs = np.nonzero(peaks & (score > .8))
    if len(xs) < 12:
        return None
    order = np.argsort(-score[ys, xs], kind='stable')
    ys, xs = ys[order], xs[order]
    _, keep = np.unique(ys // 21 * w + xs // 21, return_index=True)
    keep = np.sort(keep)[:540]
    ys, xs = ys[keep], xs[keep]
    grid = np.arange(-14, 16, 4)
    sm = np.asarray(gray.filter(ImageFilter.GaussianBlur(2)), dtype=np.float32)
    desc = sm[ys[:, None, None] + grid[None, :, None], xs[:, None, None] + grid[None, None, :]]
    desc -= desc.mean((1, 2), keepdims=True)
    norm = np.linalg.norm(desc.reshape(-1, 64), axis=1)
    good = norm > 23
    if np.count_nonzero(good) < 12:
        return None
    vectors = desc[good] / norm[good, None, None]
    points = (np.column_stack((xs[good], ys[good])) + .5) * (np.array(size) / [w, h]) - .5
    return Features(size, points, vectors, scale)


def fit_rigid(a, b, weights=None):
    """加权正交拟合 b → a，不允许镜像、缩放或剪切。"""
    ca = np.average(a, axis=0, weights=weights)
    cb = np.average(b, axis=0, weights=weights)
    da, db = a - ca, b - cb
    if weights is not None:
        da = da * weights[:, None]
    dot = (da * db).sum()
    cross = (db[:, 0] * da[:, 1] - db[:, 1] * da[:, 0]).sum()
    matrix = rotation(math.degrees(math.atan2(cross, dot)))
    matrix[:2, 2] = ca - apply(matrix, cb)
    return matrix


def _consensus(a, b, scale, turn):
    # 在正交方向附近按长基线点对生成候选。固定采样顺序让重复运行可回放。
    n = min(len(a), 56)
    i, j = np.triu_indices(n, 1)
    da, db = a[i] - a[j], b[i] - b[j]
    la, lb = np.linalg.norm(da, axis=1), np.linalg.norm(db, axis=1)
    ok = (la > 60 * scale) & (np.abs(la - lb) < 4 * scale)
    if not ok.any():
        return None
    i, j = i[ok], j[ok]
    arg = np.arctan2(da[ok, 1], da[ok, 0]) - np.arctan2(db[ok, 1], db[ok, 0])
    ok = np.cos(arg - math.radians(turn)) > math.cos(math.radians(9))
    if not ok.any():
        return None
    i, j, arg = i[ok][:192], j[ok][:192], arg[ok][:192]
    src = b[:, 0] + 1j * b[:, 1]
    dst = a[:, 0] + 1j * a[:, 1]
    delta = src[None, :] * np.exp(1j * arg[:, None]) - dst[None, :]
    idx = np.arange(len(i))
    errors = np.abs(delta - .5 * (delta[idx, i] + delta[idx, j])[:, None])
    good = errors < 3.6 * scale
    mask = good[np.argmax(good.sum(axis=1))]
    for threshold in (2.8, 2.0, 2.0):
        if mask.sum() < 6:
            return None
        matrix = fit_rigid(a[mask], b[mask])
        err = np.linalg.norm(apply(matrix, b) - a, axis=1)
        mask = err < threshold * scale
    if mask.sum() < 6:
        return None
    extent = np.ptp(a[mask], axis=0) / scale
    if min(extent) < 30 or max(extent) < 116:
        return None
    return Match(matrix, int(mask.sum()), float(np.median(err[mask])), float(np.prod(extent)))


def match(a, b, turns=(0, 180, 90, 270)):
    if a is None or b is None or abs(a.scale - b.scale) > min(a.scale, b.scale) * .08:
        return None
    best = None
    u = a.vectors.reshape(-1, 64)
    for turn in turns:
        v = np.rot90(b.vectors, -turn // 90, axes=(1, 2)).reshape(-1, 64)
        sim = u @ v.T
        idx = np.arange(len(u))
        near = sim.argmax(axis=1)
        alt = np.partition(sim, -2, axis=1)[:, -2]
        top = sim[idx, near]
        keep = (top > .81) & (1. - top < .76 * (1. - alt)) & (idx == sim.argmax(axis=0)[near])
        if keep.sum() < 6:
            continue
        idx = idx[keep][np.argsort(-top[keep])]
        m = _consensus(a.points[idx], b.points[near[idx]], (a.scale + b.scale) / 2, turn)
        if m is not None and (best is None or m.count > best.count):
            best = m
    return best


def shortlist(features, check):
    """旋转后的局部图块投影投票。只用稀有桶，避免白边和重复水印把配对数放大。"""
    n = len(features)
    if n > 512:
        raise ValueError("超出单次海报匹配数量限制")
    valid = [i for i, item in enumerate(features) if item is not None]
    if len(valid) < 2:
        return []
    if len(valid) < 10:
        return [(a, b, (0, 180, 90, 270)) for a in valid for b in valid if a < b]
    projection = np.random.default_rng(731).normal(size=(64, 60)).astype(np.float32)
    owners = np.concatenate([np.full(len(features[i].vectors), i, np.int32) for i in valid])
    source = np.concatenate([features[i].vectors for i in valid])

    def keys(vectors):
        projected = vectors.reshape(-1, 64) @ projection
        bits = np.packbits((projected > 0).reshape(-1, 3, 20), axis=2).astype(np.int32)
        return ((bits[:, :, 0] << 12) + (bits[:, :, 1] << 4) + (bits[:, :, 2] >> 4)
                + (np.arange(3, dtype=np.int32) << 20)).ravel()

    base = keys(source)
    owner = np.repeat(owners, 3)
    order = np.argsort(base, kind='stable')
    index, labels = base[order], owner[order]
    candidates = {}
    for turn in (0, 180, 90, 270):
        check()
        code = keys(np.rot90(source, -turn // 90, axes=(1, 2))) if turn else base
        # 过于常见的图案没有区分力，最多查找八个近邻。
        pos = np.searchsorted(index, code)
        pos[(np.searchsorted(index, code, side='right') - pos) > 8] = len(index)
        votes = np.zeros((n, n), np.int32)
        for offset in range(8):
            sel = np.flatnonzero(pos + offset < len(index))
            k = pos[sel] + offset
            sel = sel[index[k] == code[sel]]
            pos0 = pos[sel] + offset
            np.add.at(votes, (labels[pos0], owner[sel]), 1)
        for i in valid:
            scores = votes[i]
            scores[i] = 0
            for j in np.argsort(-scores, kind='stable')[:8]:
                if scores[j] < 7:
                    break
                a, b, t = (i, int(j), turn) if i < j else (int(j), i, (-turn) % 360)
                candidates.setdefault((a, b), set()).add(t)
    return [(a, b, sorted(v)) for (a, b), v in sorted(candidates.items())]
