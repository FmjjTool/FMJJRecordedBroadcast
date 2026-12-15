"""本机题库交换格式。只消费题目字段，不沿用原文件保存位置。"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from toolbox.config_manager import get_config_dir_readonly, get_export_dir_readonly

from .practice import (FILL, JUDGE, LETTERS, MAX_QUESTIONS, MULTI, SINGLE, TYPES,
                       Question, QuizError, text)
from .store import StoreError, local_path

LOCAL_TIME = timezone(timedelta(hours=8))
HEADERS = ('题目类型', '题目内容', *LETTERS, '答案', '解析', '分值', '匹配方式', '相似度', '格式版本')
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = MAX_QUESTIONS + 64
INVALID = '题库格式不正确，请按模板修改后重试'


def stamp(seconds):
    return datetime.fromtimestamp(seconds, LOCAL_TIME).strftime('%Y-%m-%d %H:%M:%S')


def check(cancel):
    if cancel and cancel():
        raise QuizError('已取消')


def _file(path):
    path = local_path(path, file=True)
    suffix = path.suffix.lower()
    if suffix not in ('.csv', '.xlsx', '.docx', '.json'):
        raise QuizError('请使用 CSV、XLSX、DOCX 或 JSON 题库，旧版 XLS 请先另存为 XLSX')
    if (path.is_relative_to(get_config_dir_readonly()) or
            re.search(r'(?i)cookie|token|session|storage_state|tcdoc_state|accounts?\.|credential|password', path.name)):
        raise QuizError('该文件不属于可导入的题库，请重新选择')
    with path.open('rb') as stream:
        if not os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
            raise QuizError('文件已变化，请重新选择')
        data = stream.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise QuizError('文件为空或超过 8 MiB，请检查或拆分题库')
    return suffix, data


def _office(data, cancel):
    # 不落盘解压。限制文档容器和 XML 规模，拒绝实体、加密、宏及路径歧义。
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 512 or sum(e.file_size for e in entries) > 32 * 1024**2:
            raise QuizError('文档解压后过大，请拆分题库')
        names = set()
        for e in entries:
            check(cancel)
            name = e.filename.lower()
            if (name in names or ':' in name or '\\' in name or name.startswith('/') or
                    '..' in PurePosixPath(name).parts or e.flag_bits & 1 or
                    e.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or
                    e.file_size > 16 * 1024**2 or e.file_size > max(1, e.compress_size) * 200 or
                    name.endswith(('.bin', '.exe'))):
                raise QuizError('文档含不支持的内容，请另存为普通题库')
            names.add(name)
            if name.endswith(('.xml', '.rels')):
                xml = archive.read(e)
                if (b'\x00' in xml or b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper()
                        or xml.count(b'<') > 1200000):
                    raise QuizError('文档结构不受支持，请另存为普通题库')


def _legacy(item):
    if not isinstance(item, dict):
        raise QuizError(INVALID)
    values = {key: item[key] for key in ('question_type', 'content', 'answer', 'explanation',
                                        'match_mode', 'fuzzy_threshold', 'score') if key in item}
    options = item.get('options', [])
    if not isinstance(options, list) or len(options) > 8:
        raise QuizError('选项格式不正确')
    values['options'] = [re.sub(rf'^{key}\s*[.．、]\s*', '', option)
                         for key, option in zip(LETTERS, options)]
    return values


def _cell(value):
    return str(value).strip() if value is not None else ''


def _table_row(headers, raw, *, csv_input=False):
    row = dict(zip(headers, map(_cell, raw)))
    if csv_input and row.get('格式版本') == '1':
        # 仅还原本工具 CSV 的表格公式保护前缀。XLSX 以文本单元格写出，不加前缀。
        row = {k: v[1:] if len(v) > 1 and v[0] == "'" and v[1] in "'=+-@" else v
               for k, v in row.items()}

    def get(*keys):
        return next((row[key] for key in keys if row.get(key)), '')

    if get('格式版本') not in ('', '1'):
        raise QuizError('题库版本不受支持')
    options = [get(key, '选项' + key) for key in LETTERS]
    while options and not options[-1]:
        options.pop()
    answer = get('答案', 'answer')
    label = get('题目类型', '题型', '类型', 'type')
    if label:
        kind = next((k for k in TYPES if k[:2] in label), '')
    elif len(options) == 2 and set(options) <= {'对', '错', '正确', '错误', '是', '否'}:
        kind = JUDGE
    elif not options:
        kind = FILL
    else:
        kind = MULTI if len(re.findall('[A-H]', answer.upper())) > 1 else SINGLE
    return dict(question_type=kind, content=get('题目内容', '题目', '问题', 'content'), options=options,
                answer=answer, explanation=get('解析', 'explanation'), score=int(get('分值', 'score') or 0),
                match_mode=get('匹配方式', 'match_mode') or 'exact',
                fuzzy_threshold=float(get('相似度', 'fuzzy_threshold') or 0.8))


def _word(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        doc = ElementTree.fromstring(archive.read('word/document.xml'))
    tables = doc.findall('.//{*}tbl')
    for table in tables:
        yield ([''.join(t.text or '' for t in cell.findall('.//{*}t')) for cell in row.findall('{*}tc')]
               for row in table.findall('{*}tr'))
    if tables:
        return
    # 旧版 Word 模板也允许「题目 N [题型]」开头的段落。
    rows = [HEADERS]
    for p in doc.findall('.//{*}p'):
        line = ''.join(t.text or '' for t in p.findall('.//{*}t')).strip()
        header = re.match(r'^题目.*?\[(.+?)\]', line)
        if header:
            rows.append([header[1]] + [''] * 11)
        elif line and len(rows) > 1:
            if not rows[-1][1]:
                rows[-1][1] = line
            elif re.match(r'^[A-H]\.', line):
                rows[-1][2 + LETTERS.index(line[0])] = line[2:].strip()
            elif line.startswith(('答案：', '解析：')):
                rows[-1][10 if line.startswith('答案') else 11] = line[3:]
    yield rows


def read_questions(path, sheets=None, cancel=None):
    """多表时先返回工作表名，不创建题库。解析错误精确到记录，不部分写入。"""
    questions = []
    workbook = None
    try:
        check(cancel)
        ext, data = _file(path)
        if ext in ('.xlsx', '.docx'):
            _office(data, cancel)
        if ext == '.json':
            obj = json.loads(data.decode('utf-8-sig'))
            if not isinstance(obj, dict) or obj.get('version', 1) != 1 or not isinstance(obj.get('questions'), list):
                raise QuizError(INVALID)
            tables = [obj['questions']]
        elif ext == '.csv':
            try:
                decoded = data.decode('utf-8-sig')
            except UnicodeDecodeError:
                decoded = data.decode('gb18030')
            tables = [csv.reader(io.StringIO(decoded, newline=''), strict=True)]
        elif ext == '.docx':
            tables = _word(data)
        else:
            from openpyxl import load_workbook
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
            names = [text(sheet.title, 80, required=True) for sheet in workbook.worksheets]
            if len(names) > 64:
                raise QuizError('工作表超过 64 张，请拆分文件')
            if sheets is None and len(names) > 1:
                return names, []
            if sheets is not None and (not sheets or set(sheets) - set(names)):
                raise QuizError('工作表已变化，请重新选择')
            tables = []
            for sheet in workbook.worksheets:
                if sheets is not None and sheet.title not in sheets:
                    continue
                if (sheet.max_column or 0) > 64 or (sheet.max_row or 0) > MAX_ROWS:
                    raise QuizError('表格超出范围，请检查多余行列或拆分题库')
                tables.append(sheet.iter_rows(max_col=64, values_only=True))
        scanned = 0
        for index, rows in enumerate(tables, 1):
            headers = None
            for line, row in enumerate(rows, 1):
                check(cancel)
                scanned += 1
                if scanned > MAX_ROWS or len(questions) >= MAX_QUESTIONS or len(row) > 64:
                    raise QuizError('题库超过 10000 题或 64 列，请拆分后重试')
                if ext != '.json':
                    if not any(_cell(v) for v in row):
                        continue
                    if headers is None:
                        headers = list(map(_cell, row))
                        if not {'题目内容', '题目', '问题', 'content'}.intersection(headers):
                            raise QuizError(f'第 {index} 张表缺少题目内容列，请按模板填写')
                        continue
                try:
                    values = _legacy(row) if ext == '.json' else _table_row(headers, row, csv_input=ext == '.csv')
                    q = Question.parse(len(questions) + 1, values)
                except (ValueError, TypeError) as exc:
                    reason = str(exc) if isinstance(exc, QuizError) else INVALID
                    raise QuizError(f'第 {index} 张表第 {line} 条记录有误，{reason}') from None
                questions.append(q)
        if not questions:
            raise QuizError('未找到题目，请检查表头和所选工作表')
        return [], questions
    except (QuizError, StoreError):
        raise
    except ImportError:
        raise QuizError('缺少 Excel 组件，请检查全局设置或使用 CSV') from None
    except Exception:
        raise QuizError('读取失败，请检查文件是否可用且格式与模板一致') from None
    finally:
        if workbook is not None:
            workbook.close()


def _rows(questions, result=None):
    if result:
        yield ('题号', '题目类型', '题目内容', '作答', '答案', '结果', '分值', '得分', '解析', '格式版本')
        for i, q in enumerate(questions, 1):
            ok = result.result(q)
            label = '未答' if q.id not in result.answers else {None: '未判分', True: '正确', False: '错误'}[ok]
            yield (i, q.question_type, q.content, result.answers.get(q.id, ''), q.answer, label,
                   result.scores[q.id], result.scores[q.id] if ok else 0, q.explanation, 1)
    else:
        yield HEADERS
        for q in questions:
            yield (q.question_type, q.content, *q.options, *([''] * (8 - len(q.options))),
                   q.answer, q.explanation, q.score, q.match_mode, q.fuzzy_threshold, 1)


def _spreadsheet(path, rows, cancel, split):
    from openpyxl import Workbook
    book = Workbook()
    header = next(rows)
    sheets = {}
    positions = {}
    try:
        for row in rows:
            check(cancel)
            title = row[0] if split else '题目明细'
            if title not in sheets:
                sheet = book.create_sheet() if sheets else book.active
                sheet.title = title
                sheet.freeze_panes = 'A2'
                sheet.append(header)
                sheets[title] = sheet
                positions[title] = 1
            sheet = sheets[title]
            positions[title] += 1
            for col, value in enumerate(row, 1):
                cell = sheet.cell(positions[title], col, value)
                if isinstance(value, str):
                    cell.data_type = 's'
        book.save(path)
    finally:
        book.close()


def _report(path, session):
    from toolbox.image_render import render_report
    data = session.summary()
    correct = data['correct']
    answered = data['answered']
    student = ' · '.join(filter(None, session.student))
    render_report('练习成绩单', f'{session.name} · {session.mode}', [{
        'title': f"得分  {data['earned']} / {data['full']}",
        'subtitle': student or '本机练习',
        'headers': ('题数', '已答', '正确', '未答'),
        'weights': (0.25, 0.25, 0.25, 0.25),
        'rows': [(str(data['total']), str(answered), str(correct), str(data['total'] - answered))],
        'notes': [f'开始  {stamp(session.started)}        结束  {stamp(session.finished)}',
                  f'正确率  {correct / max(1, answered):.1%}'],
    }], path, source='刷题工具')


def export(name, questions, ext, *, result=None, template=False, split=False, cancel=None):
    from toolbox.image_render import build_output_path
    if not questions or ext not in (('.xlsx', '.png') if result else ('.xlsx', '.csv')):
        raise QuizError('请先选择非空题库和支持的导出格式')
    if result and not result.finished:
        raise QuizError('请先结束练习再导出成绩')
    check(cancel)
    try:
        root = local_path(get_export_dir_readonly() / '刷题工具')
        if root.is_relative_to(get_config_dir_readonly()):
            raise QuizError('请在全局设置中选择独立的导出目录')
        root.mkdir(parents=True, exist_ok=True)
        title = ('成绩单' if ext == '.png' else '练习明细') if result else ('题库模板' if template else '题库')
        outputs = []
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            parts = [(name, questions)]
            if split and ext == '.csv':
                parts = [(t, [q for q in questions if q.question_type == t]) for t in TYPES]
            for index, (label, items) in enumerate(parts):
                if not items:
                    continue
                temp = Path(tmp) / f'{index}{ext}'
                rows = _rows(items, result)
                if ext == '.png':
                    _report(temp, result)
                elif ext == '.csv':
                    with temp.open('w', encoding='utf-8-sig', newline='') as stream:
                        writer = csv.writer(stream)
                        for row in rows:
                            check(cancel)
                            writer.writerow(["'" + v if isinstance(v, str) and v.startswith(("'", '=', '+', '-', '@'))
                                             else v for v in row])
                else:
                    _spreadsheet(temp, rows, cancel, split)
                if temp.stat().st_size > 32 * 1024**2:
                    raise QuizError('导出文件过大，请拆分题库后重试')
                outputs.append((temp, build_output_path(root, title, text(label), ext, datetime.now(LOCAL_TIME))))
            check(cancel)
            for temp, target in outputs:
                local_path(root)
                if os.name == 'nt':
                    os.rename(temp, target)  # Windows 原子发布，重名拒绝覆盖
                else:
                    os.link(temp, target)
            return [target.name for _, target in outputs]
    except (QuizError, StoreError):
        raise
    except ImportError:
        raise QuizError('导出组件不可用，请检查全局设置') from None
    except Exception:
        raise QuizError('导出失败，请检查目标目录和可用空间后重试') from None
