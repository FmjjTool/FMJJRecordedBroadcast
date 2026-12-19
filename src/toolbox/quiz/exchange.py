"""本机题库交换格式。只消费题目字段，不沿用原文件保存位置。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256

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

from toolbox.config_manager import export_category_path, get_config_dir_readonly, get_export_dir_readonly

from .practice import (FILL, JUDGE, LETTERS, MAX_QUESTIONS, MULTI, SINGLE, TYPES,
                       Question, QuizError, text)
from .store import StoreError, local_path

LOCAL_TIME = timezone(timedelta(hours=8))
HEADERS = ('题目类型', '题目内容', *LETTERS, '答案', '解析', '分值', '匹配方式', '相似度', '格式版本')
MAX_BYTES = 50 * 1024 * 1024
MAX_ROWS = MAX_QUESTIONS + 64
INVALID = '题库格式不正确，请按模板修改后重试'


def stamp(seconds):
    return datetime.fromtimestamp(seconds, LOCAL_TIME).strftime('%Y-%m-%d %H:%M:%S')


def check(cancel):
    if cancel and cancel():
        raise QuizError('已取消')


def _check_location(path):
    if (path.is_relative_to(get_config_dir_readonly()) or
            re.search(r'(?i)cookie|token|session|storage_state|tcdoc_state|accounts?\.|credential|password', str(path))):
        raise QuizError('该位置不可用于题库，请选择普通文档')


def _file(path):
    path = local_path(path, file=True)
    suffix = path.suffix.lower()
    if suffix not in ('.csv', '.xlsx', '.docx', '.json'):
        raise QuizError('请使用 CSV、XLSX、DOCX 或 JSON 题库，旧版 XLS 请先另存为 XLSX')
    _check_location(path)
    with path.open('rb') as stream:
        if not os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
            raise QuizError('文件已变化，请重新选择')
        data = stream.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise QuizError('文件为空或超过 50 MiB，请检查或拆分题库')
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


@dataclass(frozen=True)
class SheetInfo:
    name: str
    row_count: int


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
                return [SheetInfo(name, max(0, (sheet.max_row or 1) - 1))
                        for name, sheet in zip(names, workbook.worksheets)], [], sha256(data).hexdigest()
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
        return [], questions, sha256(data).hexdigest()
    except (QuizError, StoreError):
        raise
    except ImportError:
        raise QuizError('缺少 Excel 组件，请检查全局设置或使用 CSV') from None
    except Exception:
        raise QuizError('读取失败，请检查文件是否可用且格式与模板一致') from None
    finally:
        if workbook is not None:
            workbook.close()


def export_directory():
    root = local_path(export_category_path("quiz_tool", Path(get_export_dir_readonly())))
    root.mkdir(exist_ok=True, parents=True)
    return root


def suggested_path(name):
    return str(export_directory() / re.sub(r'[\\/:*?"<>|]', '_', name))


def _destination(path, formats):
    path = local_path(path, file=True)
    _check_location(path)
    if path.suffix.lower() not in formats:
        raise QuizError('请使用支持的文件扩展名')
    return path


@contextmanager
def output_file(path, formats, *, replace_digest=None):
    """同目录临时文件发布。回写仅限导入时的原件，发布前再检查一次。"""
    path = _destination(path, formats)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as f:
        temp = Path(f.name)
    try:
        yield temp
        local_path(temp, file=True)
        _destination(path, formats)
        if replace_digest and sha256(_file(path)[1]).hexdigest() != replace_digest:
            raise QuizError('原件已被修改，已取消回写')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def unique_file(directory, name):
    path = local_path(directory) / name
    for i in range(1, 10001):
        candidate = path if i == 1 else path.with_name(f'{path.stem}_{i}{path.suffix}')
        if not local_path(candidate, file=True).exists():
            return candidate
    raise QuizError('同名文件过多，请整理目录后再试')


def source_available(source, digest):
    if not source or not digest:
        return False
    try:
        return _destination(source, ('.xlsx', '.csv')).is_file()
    except (OSError, StoreError, QuizError):
        return False


def source_directory(source, digest):
    if source_available(source, digest):
        return str(Path(source).parent)
    return str(local_path(get_config_dir_readonly() / 'quiz'))


def _rows(questions):
    yield HEADERS
    for q in questions:
        yield (q.question_type, q.content, *q.options, *([''] * (8 - len(q.options))),
               q.answer, q.explanation, q.score, q.match_mode, q.fuzzy_threshold, 1)


def _csv_cell(value):
    if isinstance(value, str) and value.startswith(("'", '=', '+', '-', '@', '\t', '\r', '\n')):
        return "'" + value
    return value


def export_rows(path, questions, *, replace_digest=None):
    if not questions:
        raise QuizError('题库为空')
    with output_file(path, ('.xlsx', '.csv'), replace_digest=replace_digest) as temp:
        if temp.suffix.lower() == '.csv':
            with temp.open('w', encoding='utf-8-sig', newline='') as f:
                writer = csv.writer(f)
                for row in _rows(questions):
                    writer.writerow(map(_csv_cell, row))
        else:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill
            book = Workbook()
            sheet = book.active
            sheet.title = '题库'
            for i, row in enumerate(_rows(questions), 1):
                for j, value in enumerate(row, 1):
                    cell = sheet.cell(i, j, value)
                    if isinstance(value, str):
                        cell.data_type = 's'
                    if i == 1:
                        cell.font = Font(bold=True, color='FFFFFF')
                        cell.fill = PatternFill('solid', fgColor='4CAF50')
            for col, width in zip('ABCDEFGHIJKL', (12, 50, *([15] * 8), 12, 50)):
                sheet.column_dimensions[col].width = width
            book.save(temp)
            book.close()
        digest = sha256(temp.read_bytes()).hexdigest()
    return digest


def write_back(path, digest, questions):
    path = _destination(path, ('.xlsx', '.csv'))
    original = _file(path)[1]
    if not digest or sha256(original).hexdigest() != digest:
        raise QuizError('源文件已变化，请重新导入')
    backup = unique_file(path.parent, path.name + '.bak')
    with backup.open('xb') as stream:
        stream.write(original)
    if sha256(backup.read_bytes()).hexdigest() != digest:
        raise QuizError('备份校验失败，已取消回写')
    return export_rows(path, questions, replace_digest=digest), backup
