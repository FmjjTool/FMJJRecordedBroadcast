"""估计纸面有效范围。真实纸边参与找平，画幅截断处只作覆盖边界。"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np


@dataclass(frozen=True)
class Outline:
    quad: np.ndarray
    # 四边依次为上、右、下、左，空值表示原扫描画幅在此截断。
    edges: tuple


def _line(rgb):
    """从外向内以低纹理的扫描台为背景，用带方向的投票拟合最外部连续跃变。"""
    h, w = rgb.shape[:2]
    if min(h, w) < 128:
        return None
    indices = np.linspace(int(.04*w), int(.96*w), 200).astype(np.int32)
    pix = rgb[:int(h*.43), indices].astype(np.float32)
    level = pix.mean(axis=2)
    # 部分扫描器在最外数行附加黑条，因此在离外边数个像素处判断底色。
    colored = (pix.max(axis=2) - pix.min(axis=2) > 17) | (level < 185)
    # 连续而平滑的灰色侧带也可能是扫描台；只接受沿整边亮度一致的外侧。
    band = level[16:48]
    if (np.percentile(np.abs(np.diff(band, axis=1)), 85) < 4 and 90 < band.mean() < 206
            and (np.ptp(pix[16:48], axis=2) < 15).mean() > .90):
        colored = (np.ptp(pix, axis=2) > 17) | (level < 85)
    ink = np.cumsum(colored, axis=0)
    change = np.max(np.abs(pix[2:] - pix[:-2]), axis=2)
    score = np.minimum(1., change / 25.)
    score[:9] = 0.
    score[change < 7.] = 0.
    # 背景以白色为主；已跨过长段彩色/深色画面时不能再吸到内部线条。
    score *= np.clip(1.0 - (ink[:-2] - 5) / 8., 0., 1.)
    peaks = (score > 0.) & (score >= np.roll(score, 1, 0)) & (score >= np.roll(score, -1, 0))
    y, col = np.nonzero(peaks)
    if len(y) < 48:
        return None
    weight = score[y, col]
    x = indices[col] - (w - 1) * .5
    y = y + 1.
    best = (0., 0., 0.)
    offset = int(w*.12) + 5
    for k in np.arange(-.105, .106, .003):
        bins = np.rint(y - k*x).astype(np.int32) + offset
        votes = np.bincount(bins, weights=weight, minlength=len(pix)+2*offset)
        votes = votes[1:-1] + .80*(votes[2:]+votes[:-2]) + .42*(np.roll(votes,2)[1:-1]+np.roll(votes,-2)[1:-1])
        pos = int(votes.argmax())
        if votes[pos] > best[0]:
            best = float(votes[pos]), k, pos + 1 - offset
    strength, slope, bias = best
    if strength < 39 or bias < 10:
        return None
    xx = indices - (w - 1) * .5
    for width in (8, 5, 3):
        guess = slope*xx + bias
        rows = np.rint(guess).astype(int)[None, :] + np.arange(-width, width + 1)[:,None]
        rows = np.clip(rows - 1, 0, len(score)-1)
        slot = np.arange(len(xx))
        s = score[rows, slot] * np.exp(-((rows+1-guess)/width)**2) * np.minimum(2., change[rows,slot]/25.)
        j = s.argmax(axis=0)
        yy = rows[j, slot] + 1
        quality = s[j, slot]
        valid = quality > .11
        if valid.sum() < 40 or np.ptp(xx[valid]) < w*.24:
            return None
        slope, bias = np.polyfit(xx[valid], yy[valid], 1, w=quality[valid]**.5)
    outside = np.arange(len(level))[:,None] < (slope*xx+bias-4)
    outside[:8] = False
    if outside.sum() > 300 and colored[outside].mean() > .11:
        return None
    return float(slope), float(bias), int(valid.sum())


def outline(thumb, size):
    gray = np.asarray(thumb.convert("RGB"))
    h, w = gray.shape[:2]
    edges, lines = [], []
    for i in range(4):
        edge = _line(np.rot90(gray, i))
        k, b, count = edge or (0., 0., 0)
        if (b < 14 and count < 110) or (abs(k) > .075 and count < 100):
            k, b, edge = 0., 0., None
        if i % 2:
            b -= (w-1)/2
        else:
            b -= (h-1)/2
        line = ((-k, 1, b), (-1, -k, b), (k, -1, b), (1, k, b))[i]
        lines.append(line)
        edges.append(edge)
    quad = []
    for i in range(4):
        rows = np.array([lines[i-1], lines[i]])
        x, y = np.linalg.solve(rows[:,:2], rows[:,2]) + [w/2,h/2]
        quad.append((min(size[0]-1.,max(0.,(x-.5)*(size[0]-1)/(w-1))), min(size[1]-1.,max(0.,(y-.5)*(size[1]-1)/(h-1)))))
    return Outline(np.asarray(quad), tuple(edges))
