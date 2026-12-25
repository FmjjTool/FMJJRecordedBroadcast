"""只用有实测纸边支撑的整张海报做轻微梯形校正，所有分片共用一个投影。"""
from __future__ import annotations

import numpy as np

from .matcher import apply, corners
from .seams import project


def _border_lines(matrices, outlines, size):
    sides = {(axis, side): [] for axis in (0, 1) for side in (0, 1)}
    for key, matrix in matrices.items():
        quad = apply(matrix, outlines[key].quad)
        for k, measurement in enumerate(outlines[key].edges):
            if not measurement or measurement[2] < 100:
                continue
            segment = quad[[k, (k + 1) % 4]]
            delta = np.abs(segment[1] - segment[0])
            axis = int(delta.argmin())
            if delta[axis] > .035 * delta[1-axis]:
                continue
            side = int(segment[:, axis].mean() > .5 * size[axis])
            if abs(segment[:, axis].mean() - side * (size[axis] - 1)) < .025 * size[axis]:
                sides[axis, side].append(segment)
    lines = {}
    for (axis, side), segments in sides.items():
        if not segments:
            return None
        data = np.concatenate(segments)
        x, y = data[:, 1-axis], data[:, axis]
        if np.ptp(x) < .80 * size[1-axis]:
            return None
        slope, offset = np.polyfit(x, y, 1)
        # 端点既要覆盖纸边，还要在相邻原片之间相互印证。
        if np.max(np.abs(y - (slope*x + offset))) > max(2., size[axis] * .0012):
            return None
        lines[axis, side] = np.array([1., -slope, -offset]) if axis == 0 else np.array([-slope, 1., -offset])
    return lines


def _homography(quad, rectangle):
    rows, values = [], []
    for (x, y), (u, v) in zip(quad, rectangle):
        rows.extend(((x, y, 1., 0., 0., 0., -u*x, -u*y),
                     (0., 0., 0., x, y, 1., -v*x, -v*y)))
        values.extend((u, v))
    return np.append(np.linalg.solve(rows, values), 1.).reshape(3, 3)


def correct_perspective(matrices, size, outlines):
    """相对位置保持刚性。缺边、弯曲、接近平行或不可靠时仍用原有找平结果。"""
    lines = _border_lines(matrices, outlines, size)
    if lines is None:
        return matrices, size
    try:
        quad = []
        for horizontal, vertical in ((0, 0), (1, 0), (1, 1), (0, 1)):
            pair = np.array([lines[0, horizontal], lines[1, vertical]])
            quad.append(np.linalg.solve(pair[:, :2], -pair[:, 2]))
        quad = np.asarray(quad)
        lengths = np.linalg.norm(quad - np.roll(quad, -1, axis=0), axis=1)
        skew = max(np.abs(lengths[:2] - lengths[2:]) / size)
        if not .004 <= skew <= .018 or np.max(np.abs((quad - corners(size)) / size)) > .02:
            return matrices, size
        target = np.rint((lengths[:2] + lengths[2:]) * .5) + 1
        correction = _homography(quad, corners(target))
        if not np.isfinite(correction).all() or np.sum(np.abs(correction[2, :2]) * size) > .024:
            return matrices, size
        projected = {i: correction @ m for i, m in matrices.items()}
        all_points = np.concatenate([project(m, outlines[i].quad) for i, m in projected.items()])
        start = np.floor(all_points.min(0))
        end = np.ceil(all_points.max(0))
        if np.max(np.abs((end - start + 1) / size - 1.)) > .025:
            return matrices, size
        shift = np.eye(3)
        shift[:2, 2] = -start
        result = {}
        for key, m in projected.items():
            m = shift @ m / m[2, 2]
            # 外推过远会放大压纹或破坏回放约束。这时整组保持原生仿射变换。
            jacobian = m[:2, :2]
            if (abs(np.linalg.det(jacobian) - 1) > .05
                    or np.max(np.abs(jacobian.T @ jacobian - np.eye(2))) > .036):
                return matrices, size
            result[key] = m
        return result, tuple((end - start + 1).astype(int).tolist())
    except (np.linalg.LinAlgError, ArithmeticError, ValueError):
        return matrices, size
