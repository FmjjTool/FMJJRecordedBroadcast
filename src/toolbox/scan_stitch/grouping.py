"""互补扫描的重叠验证、分组与全局几何。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .matcher import apply, rotation, corners, match, shortlist, describe
from .outline import outline
from PIL import Image
from hashlib import sha256


def overlap_samples(a, b, matrix, qa, qb, sa, sb):
    """检查共同覆盖区域的颜色，不能仅凭相同的文字或水印认定是同一件。"""
    other = apply(matrix, qb)
    lo = np.maximum(other.min(0), qa.min(0))
    hi = np.minimum(other.max(0), qa.max(0))
    if (hi - lo).min() < max(sa) * .06:
        return None
    grid = np.stack(np.meshgrid(*[np.linspace(i, j, 80) for i, j in zip(lo, hi)]), -1).reshape(-1, 2)
    valid = np.ones(len(grid), bool)
    values = []
    for image, points, quad, size in ((a, grid, qa, sa), (b, apply(np.linalg.inv(matrix), grid), qb, sb)):
        scale = np.array(image.size) / size
        pixels = np.asarray(image)
        for p, q in zip(quad, np.roll(quad, -1, axis=0)):
            nx, ny = q - p
            v = points - p
            valid &= nx * v[:, 1] - ny * v[:, 0] > math.hypot(nx, ny) * max(size) * .008
        values.append((pixels, (points + .5) * scale - .5))
    if valid.sum() < 1200:
        return None
    return [_bilinear(pixels, points[valid]) for pixels, points in values]


def _bilinear(pixels, points):
    xy = np.clip(points, 0, np.array(pixels.shape[:2][::-1]) - 1.001)
    x, y = xy.astype(int).T
    u, v = (xy - xy.astype(int)).T[:, :, None]
    return ((1 - v) * ((1 - u) * pixels[y, x] + u * pixels[y, x + 1])
            + v * ((1 - u) * pixels[y + 1, x] + u * pixels[y + 1, x + 1]))


def complementary(a, b, matrix, qa, qb, sa, sb):
    """一条扫描带内应有相同的横截面，并且两张沿拼接轴都贡献新增内容。"""
    other = apply(matrix, qb)
    mid = other.mean(0) - qa.mean(0)
    axis = int(np.argmax(abs(mid)))
    cross = 1 - axis
    extent = np.ptp(qa, 0)
    added = np.ptp(other, 0)
    step = mid / ((extent + added) * .5)
    if (not .255 <= abs(step[axis]) <= .78 or abs(step[cross]) > .068
            or abs(added[cross] - extent[cross]) > max(added[cross], extent[cross]) * .1):
        return False
    # 两个相向的扫描截断边应当各自延伸至图像外沿，而非完整独立商品。
    for side, quad, frame in ((step[axis], qa, corners(sa)),
                             (-step[axis], other, apply(matrix, corners(sb)))):
        extreme = np.max if side > 0 else np.min
        if abs(extreme(quad[:, axis]) - extreme(frame[:, axis])) > extent[axis] * .05:
            return False
    return colors_match(a, b, matrix, qa, qb, sa, sb)


def colors_match(a, b, matrix, qa, qb, sa, sb):
    samples = overlap_samples(a, b, matrix, qa, qb, sa, sb)
    if not samples:
        return False
    x, y = samples
    errors = np.abs(x - y).mean(1)
    if (np.median(errors) > 10 or np.percentile(errors, 90) > 20
            or np.mean(errors > 30) > .045 or min(x.std(), y.std()) < 6):
        return False
    return np.corrcoef(x.ravel(), y.ravel())[0, 1] > .89


def components(edges):
    groups = {}
    for (i, j), link in sorted(edges.items(), key=lambda item: -item[1].count):
        group = groups.get(i, {i}) | groups.get(j, {j})
        for pos in group:
            groups[pos] = group
    return [tuple(sorted(g)) for i, g in sorted(groups.items()) if min(g) == i and 2 <= len(g) <= 8]


def layout(group, edges, sizes):
    """最大权树建立原生坐标系，闭环必须自洽。"""
    world = {group[0]: np.eye(3)}
    links = sorted([(i, j, edge) for (i, j), edge in edges.items() if i in group and j in group],
                   key=lambda row: -row[2].count)
    while len(world) < len(group):
        for i, j, edge in links:
            if (i in world) != (j in world):
                if i in world:
                    world[j] = world[i] @ edge.matrix
                else:
                    world[i] = world[j] @ np.linalg.inv(edge.matrix)
                break
        else:
            raise ValueError('合并区域不连通')
    for i, j, edge in links:
        delta = world[i] @ edge.matrix - world[j]
        if np.linalg.norm(apply(delta, corners(sizes[j])), axis=1).max() > max(3., max(sizes[j]) * .0035):
            raise ValueError("海报重叠位置不一致")
    return world


def level(world, outlines):
    """选择已测纸边的一致倾角，避免把扫描截断的边界当成纸张水平边。"""
    tilts = []
    for i, matrix in world.items():
        for result in outlines[i].edges:
            if result is None:
                continue
            slope, offset, count = result
            angle = math.degrees(math.atan(slope) + math.atan2(matrix[1, 0], matrix[0, 0]))
            tilts.extend([(angle+45) % 90 - 45] * int(count * min(1., offset / 20)))
    if not tilts:
        return 0.
    tilt = float(np.median(tilts))
    if abs(tilt) > 8:
        return 0.
    return -tilt


def bounds(world, outlines, angle):
    matrices = {i:rotation(angle) @ mat for i, mat in world.items()}
    allq = np.concatenate([apply(mat, outlines[i].quad) for i, mat in matrices.items()])
    start = np.floor(allq.min(0))
    end = np.ceil(allq.max(0))
    for mat in matrices.values():
        mat[:2, 2] -= start
    return matrices, tuple((end-start+1).astype(int).tolist())


def crossed_links(groups, matches, outlines, thumbs, sizes):
    """两组扫描带在反向补扫时，至少两处独立交叠且共同增加横向覆盖才跨带。"""
    links = {}
    for ia, ga in enumerate(groups):
        if len(ga) < 3:
            continue
        for gb in groups[ia+1:]:
            if len(gb) < 3 or len(ga) + len(gb) > 8:
                continue
            # 只有深底与扫描台可明确分离时才跨带，浅色印刷稿的外沿容易与白台混淆。
            if not all(np.asarray(thumbs[i]).mean() < 145 for i in ga + gb):
                continue
            candidates = {}
            first, second = set(), set()
            for a in ga:
                for b in gb:
                    i, j = sorted((a, b))
                    m = matches.get((i, j))
                    if m is None or m.count < 75 or m.matrix[0, 0] > -.98:
                        continue
                    qa = outlines[i].quad
                    qb = apply(m.matrix, outlines[j].quad)
                    step = np.abs(qa.mean(0) - qb.mean(0)) / np.maximum(np.ptp(qa, 0), np.ptp(qb, 0))
                    if (.085 < step[1] < .20 and step[0] < .67
                            and colors_match(thumbs[i], thumbs[j], m.matrix, qa, outlines[j].quad,
                                             sizes[i], sizes[j])):
                        candidates[i, j] = m
                        first.add(a)
                        second.add(b)
            if len(candidates) >= 3 and len(first) > 1 and len(second) > 1:
                links.update(candidates)
    return links


def viable(group, world, outlines):
    """重扫、放在白纸上的独立小物件与折叠布料保留单张。"""
    quads = [apply(world[i], outlines[i].quad) for i in group]
    if len(group) == 2:
        measured = [sum(e is not None for e in outlines[i].edges) for i in group]
        if min(measured) < 3 and max(measured) > 0:
            return False
    elif len(group) > 3 and sum(sum(e is not None for e in outlines[i].edges) for i in group) < len(group):
        return False
    for i, a in enumerate(quads):
        for b in quads[:i]:
            overlap = np.maximum(0., np.minimum(a.max(0), b.max(0)) - np.maximum(a.min(0), b.min(0)))
            if np.prod(overlap) > .97 * min(np.prod(np.ptp(a, 0)), np.prod(np.ptp(b, 0))):
                return False
    return True


@dataclass(frozen=True)
class Survey:
    size: tuple
    key: bytes
    features: object
    boundary: object
    color: Image.Image


def survey(thumb, size):
    """保留图像特征与小幅色样。归一化次序仅取决于像素，和路径、导入次序无关。"""
    features = describe(thumb, size)
    if features is None:
        return None
    boundary = outline(thumb, size)
    key = sha256(thumb.tobytes()).digest()
    color = thumb.copy()
    color.thumbnail((480, 480), Image.Resampling.LANCZOS)
    return Survey(size, key, features, boundary, color)


def find_groups(scans, check):
    """先排除重复输入，再核对配对证据和整组几何，歧义组不消耗任何原片。"""
    from collections import Counter
    counts = Counter(s.key for s in scans.values())
    ids = sorted((i for i, s in scans.items() if counts[s.key] == 1), key=lambda i: scans[i].key)
    # 以连续的内容序号作为图算法的顶点，冲突时选择也可重放。
    original = ids
    scans = dict(enumerate(scans[i] for i in original))
    ids = list(scans)
    outlines = {i: scans[i].boundary for i in ids}
    sizes = {i: scans[i].size for i in ids}
    thumbs = {i: scans[i].color for i in ids}
    matches, edges = {}, {}
    for a, b, turns in shortlist([scans[i].features for i in ids], check):
        check()
        i, j = ids[a], ids[b]
        pair = match(scans[i].features, scans[j].features, turns)
        if pair is None or pair.count < 30 or pair.spread < 38000:
            continue
        matches[i, j] = pair
        if complementary(thumbs[i], thumbs[j], pair.matrix, outlines[i].quad, outlines[j].quad,
                         sizes[i], sizes[j]):
            edges[i, j] = pair
    edges.update(crossed_links(components(edges), matches, outlines, thumbs, sizes))
    for group in components(edges):
        check()
        try:
            world = layout(group, edges, sizes)
        except ValueError:
            continue
        if viable(group, world, outlines):
            yield tuple(original[i] for i in group), {
                (original[a], original[b]): m for (a, b), m in edges.items() if a in group and b in group}
