"""在原生像素网格上复核配准。只估计平移和转角，不给每一片单独拉伸。"""
from dataclasses import replace
import math

import numpy as np

from .grouping import layout, level, bounds
from .matcher import apply, corners, fit_rigid


def _grid(radius, step):
    x = np.arange(-radius, radius + .01, step)
    return np.stack(np.meshgrid(x, x), -1).reshape(-1, 2)


def _samples(gray, points):
    x, y = np.moveaxis(points, -1, 0)
    x0 = np.floor(x).astype(np.int32)
    y0 = np.floor(y).astype(np.int32)
    u, v = (x - x0).astype(np.float32), (y - y0).astype(np.float32)
    return ((1 - v) * ((1 - u) * gray[y0, x0] + u * gray[y0, x0 + 1])
            + v * ((1 - u) * gray[y0 + 1, x0] + u * gray[y0 + 1, x0 + 1]))


def _inside(points, quad, margin):
    keep = np.ones(len(points), bool)
    for a, b in zip(quad, np.roll(quad, -1, axis=0)):
        dx, dy = b - a
        keep &= dx * (points[:, 1] - a[1]) - dy * (points[:, 0] - a[0]) > math.hypot(dx, dy) * margin
    return keep


def _locations(matrix, qa, qb):
    other = apply(matrix, qb)
    lo = np.maximum(qa.min(0), other.min(0))
    hi = np.minimum(qa.max(0), other.max(0))
    xs, ys = [np.linspace(a, b, 23) for a, b in zip(lo, hi)]
    points = np.stack(np.meshgrid(xs, ys), -1).reshape(-1, 2)
    return points[_inside(points, qa, 55) & _inside(points, other, 55)]


def _peaks(fixed, moving, base, offsets, offsets0):
    # 所有候选在同一已旋正的局部网格采样。去均值并归一化，避免曝光差改变匹配。
    points = base[:, None] + offsets[None, :, None] + offsets0[:, None, None]
    x, y = np.moveaxis(np.rint(points).astype(np.int32), -1, 0)
    values = moving[y, x].astype(np.float32)
    values -= values.mean(axis=-1, keepdims=True)
    values /= np.maximum(1., np.linalg.norm(values, axis=-1, keepdims=True))
    scores = np.einsum('ijk,ik->ij', values, fixed)
    return scores, offsets0 + offsets[scores.argmax(1)]


def refine(edge, gray_a, gray_b, qa, qb, check):
    """稀疏块相关二次定位，抛弃空白、折痕、相关性低和位移不一致的区域。"""
    m = edge.matrix
    pts = _locations(m, qa, qb)
    if len(pts) < 12:
        return edge
    grid = _grid(21, 3)
    target = _samples(gray_a, pts[:, None] + grid)
    contrast = target.std(1)
    # 先分区，再选有纹理的块，让长边两端都能对旋转角作出约束。
    cells = np.floor((pts - pts.min(0)) / (np.ptp(pts, 0) + 1) * 8).astype(int)
    order = np.argsort(-contrast)
    _, best = np.unique((cells[:, 1] * 8 + cells[:, 0])[order], return_index=True)
    keep = order[best]
    keep = keep[contrast[keep] > 4.0]
    if len(keep) < 6:
        return edge
    pts, target = pts[keep], target[keep]
    target -= target.mean(axis=1, keepdims=True)
    target /= np.linalg.norm(target, axis=1, keepdims=True)
    inv = np.linalg.inv(m)
    centers = apply(inv, pts)
    base = centers[:, None] + grid @ inv[:2, :2].T
    check()
    _, shift = _peaks(target, gray_b, base, _grid(12, 2), np.zeros_like(pts))
    scores, shift = _peaks(target, gray_b, base, _grid(2, 1), shift)
    # 在峰值附近按真实亚像素位置重新取样，对两个方向分别拟合抛物线。
    local = np.array([[0, 0], [-1, 0], [1, 0], [0, -1], [0, 1]])
    corr = _samples(gray_b, base[:, None] + shift[:, None, None] + local[None, :, None])
    corr -= corr.mean(axis=-1, keepdims=True)
    corr /= np.maximum(1., np.linalg.norm(corr, axis=-1, keepdims=True))
    center, left, right, up, down = np.einsum('ijk,ik->ij', corr, target).T
    for k, (a, b) in enumerate(((left, right), (up, down))):
        shift[:, k] += np.clip(.5 * (b - a) / np.maximum(2 * center - a - b, .001), -.6, .6)
    valid = (center > .80) & (scores.max(1) > .78)
    if valid.sum() < 6:
        return edge
    p, q = pts[valid], (centers + shift)[valid]
    weights = center[valid].astype(float) ** 4
    for _ in range(5):
        candidate = fit_rigid(p, q, weights)
        errors = np.linalg.norm(p - apply(candidate, q), axis=1)
        weights = 1. / (1. + (errors / max(.65, np.median(errors) * 1.5)) ** 2)
    delta = np.linalg.norm(apply(candidate - m, corners(gray_b.shape[::-1])), axis=1)
    if (np.median(errors) > 2.8 or np.ptp(p[errors < 3.5], axis=0).max() < max(gray_b.shape) * .20
            or delta.max() > max(3., max(gray_b.shape) * .0035)):
        return edge
    return replace(edge, matrix=candidate, residual=float(np.median(errors)))


def _trim_to_supported_edges(matrices, size, outlines):
    # 两片以上测得同一纸边时，第三片缺边不应把扫描台带进成品。
    limits = np.array([[0., 0.], np.array(size, dtype=float) - 1])
    for axis in (0, 1):
        for side in (0, 1):
            extent = size[axis]
            support = []
            for i, mat in matrices.items():
                quad = apply(mat, outlines[i].quad)
                for k, edge in enumerate(outlines[i].edges):
                    if edge is None:
                        continue
                    line = quad[[k, (k + 1) % 4], axis]
                    if abs(line.mean() - limits[side, axis]) < extent * .04 and abs(np.diff(line)[0]) < extent * .012:
                        support.append(line)
            if len(support) < 2 or np.ptp(support) > extent * .012:
                continue
            pos = np.ceil(np.max(support)) if side else np.floor(np.min(support))
            limits[side, axis] = pos
    for m in matrices.values():
        m[:2, 2] -= limits[0]
    return tuple((limits[1] - limits[0] + 1).astype(int).tolist())


def align(group, edges, scans, grayscale, check):
    outlines = {i: scans[i].boundary for i in group}
    sizes = {i: scans[i].size for i in group}
    improved = {}
    for (i, j), edge in edges.items():
        check()
        improved[i, j] = refine(edge, grayscale(i), grayscale(j), outlines[i].quad, outlines[j].quad, check)
    world = layout(group, improved, sizes)
    matrices, size = bounds(world, outlines, level(world, outlines))
    from .perspective import correct_perspective
    size = _trim_to_supported_edges(matrices, size, outlines)
    return correct_perspective(matrices, size, outlines)
