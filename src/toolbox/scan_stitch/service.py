"""周边批处理用例。先按全页证据分组，确认能完整回放后才消耗组内的原图。"""
from __future__ import annotations

from .records import Poster, check_size


class Cancelled(Exception):
    """仅中止当前未完成的一组，已经完成的组保持可用。"""


def assemble(group, links, scans, sources, analyze, orient, check):
    from .alignment import align
    from .seams import compose

    if sum(scans[i].size[0] * scans[i].size[1] for i in group) > 400_000_000:
        raise ValueError("海报来源过大")
    gray, thumbs = {}, {}
    for i in group:
        check()
        gray[i], thumbs[i] = analyze(sources[i])
    transforms, size = align(group, links, scans, gray.__getitem__, check)
    gray.clear()
    check_size(size)
    return compose(group, scans, sources, transforms, size, thumbs.__getitem__,
                   lambda view: orient(view, check), check)


def _groups(slots, inspect, progress, check):
    eligible = [i for i, slot in enumerate(slots) if slot.product and not slot.auto_part
                and slot.poster is None and slot.stamp and slot.source_size is not None]
    if not 2 <= len(eligible) <= 512:
        return {}, {}, {}
    try:
        from .grouping import survey, find_groups
    except ImportError:
        return {}, {}, {}
    scans, sources = {}, {}
    for n, i in enumerate(eligible):
        check()
        progress(0, f"查找互补海报 · {n + 1}/{len(eligible)}")
        try:
            sample = inspect(slots[i])
            if sample is None:
                continue
            thumb, source = sample
            entry = survey(thumb, source.size)
            if entry is not None:
                scans[i], sources[i] = entry, source
        except (ValueError, RuntimeError, ArithmeticError, OSError):
            # 无法读出的图片仍由单页入口独立检查和报告，禁止用旧缩略图替代原片。
            continue
    check()
    progress(0, "核对海报重叠区域…")
    groups = {min(group): (group, edges) for group, edges in find_groups(scans, check)}
    return groups, scans, sources


def process(slots, *, inspect, analyze, orient, merge, single, compact, cancelled, progress):
    """所有回调都在调用线程执行。未匹配、匹配失败、已取消三种情况分别处理。"""
    def check():
        if cancelled():
            raise Cancelled

    results, consumed = [], set()
    completed = 0
    try:
        try:
            groups, scans, sources = _groups(slots, inspect, progress, check)
        except (ImportError, ArithmeticError, ValueError, RuntimeError, MemoryError):
            groups, scans, sources = {}, {}, {}
        for index, slot in enumerate(slots):
            check()
            if index in consumed:
                continue
            if index in groups:
                group, links = groups[index]
                progress(completed, f"对齐并合并 {len(group)} 张海报原片…")
                try:
                    poster = assemble(group, links, scans, sources, analyze, orient, check)
                    check()
                    piece = merge(slot, poster, check)
                    check()
                    if type(poster) is not Poster or piece.get("poster") is not poster:
                        raise ValueError("海报结果无效")
                    piece = compact(piece)
                except Cancelled:
                    raise
                except (ImportError, ArithmeticError, ValueError, RuntimeError, OSError, MemoryError):
                    # 未完成合成时绝不移除任何一张原片，继续按独立图片处理。
                    pass
                else:
                    results.append((slot, [piece], None))
                    consumed.update(group)
                    completed += len(group)
                    del piece
                    continue
            progress(completed, f"{completed + 1}/{len(slots)} · {slot.name}")
            try:
                pieces = [compact(p) for p in single(slot, check)]
                check()
                results.append((slot, pieces, None))
            except Cancelled:
                raise
            except Exception as exc:
                results.append((slot, None, str(exc)))
            completed += 1
        progress(len(slots), "自动对齐完成")
    except Cancelled:
        pass
    return results
