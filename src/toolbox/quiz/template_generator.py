"""题库模板生成。只写入全局导出目录下「刷题工具/templates」，保留已有文件另存。"""
from __future__ import annotations

import csv
from pathlib import Path

from . import exchange

HEADERS = ['题目类型', '题目内容', 'A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', '答案', '解析']
SINGLE_EXAMPLES = [
    ['单选题', 'Python是什么类型的编程语言？', '编译型', '解释型', '汇编型', '机器语言', '', '', '', '', 'B', 'Python是一种解释型、面向对象的高级编程语言'],
    ['多选题', '以下哪些是Python的特点？', '简单易学', '开源免费', '跨平台', '编译执行', '', '', '', '', 'ABC', 'Python具有简单易学、开源免费、跨平台等特点'],
    ['判断题', 'Python支持面向对象编程', '', '', '', '', '', '', '', '', '对', 'Python是一种面向对象的编程语言'],
    ['填空题', 'Python的官方包管理工具是____', '', '', '', '', '', '', '', '', 'pip', 'pip是Python的标准包管理工具'],
]
SHEETS = {
    'Python基础': [
        ['单选题', 'Python是什么类型的编程语言？', '编译型', '解释型', '汇编型', '机器语言', '', '', '', '', 'B', 'Python是一种解释型语言'],
        ['判断题', 'Python支持面向对象编程', '', '', '', '', '', '', '', '', '对', 'Python是一种面向对象的编程语言'],
    ],
    '数据类型': [
        ['单选题', 'Python中哪个数据类型是可变的？', 'tuple', 'str', 'list', 'int', '', '', '', '', 'C', 'list是可变数据类型'],
        ['填空题', 'Python中的字典使用____和____存储数据', '', '', '', '', '', '', '', '', 'key|value', '字典使用键值对存储数据'],
    ],
    '函数模块': [
        ['单选题', '定义函数使用哪个关键字？', 'func', 'def', 'function', 'define', '', '', '', '', 'B', 'Python使用def关键字定义函数'],
        ['多选题', 'Python函数可以返回哪些类型？', '单个值', '多个值', 'None', '对象', '', '', '', '', 'ABCD', 'Python函数可以返回任何类型'],
    ],
}


def _target(output_dir, filename):
    directory = exchange.local_path(Path(output_dir))
    directory.mkdir(parents=True, exist_ok=True)
    return exchange.unique_file(directory, filename)


def _style_header(sheet):
    from openpyxl.styles import Alignment, Font, PatternFill

    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='4CAF50')
        cell.alignment = Alignment(horizontal='center', vertical='center')
    for col, width in zip('ABCDEFGHIJKL', (12, 50, *([15] * 8), 12, 50)):
        sheet.column_dimensions[col].width = width


class TemplateGenerator:
    """生成 Excel / CSV 单表与多表模板。"""

    @staticmethod
    def directory():
        path = Path(exchange.export_directory()) / 'templates'
        exchange.local_path(path).mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _xlsx(path, sheets):
        from openpyxl import Workbook

        book = Workbook()
        book.remove(book.active)
        for title, rows in sheets:
            sheet = book.create_sheet(title)
            sheet.append(HEADERS)
            _style_header(sheet)
            for row in rows:
                sheet.append(row)
        with exchange.output_file(path, ('.xlsx',)) as temp:
            book.save(temp)
        book.close()
        return str(path)

    @staticmethod
    def _csv(path, rows):
        with exchange.output_file(path, ('.csv',)) as temp:
            with temp.open('w', encoding='utf-8-sig', newline='') as stream:
                writer = csv.writer(stream)
                writer.writerow(HEADERS)
                writer.writerows(rows)
        return str(path)

    @staticmethod
    def generate_xlsx_single(output_dir):
        path = _target(output_dir, '模板_xlsx单表.xlsx')
        return TemplateGenerator._xlsx(path, [('题库', SINGLE_EXAMPLES)])

    @staticmethod
    def generate_xlsx_multi(output_dir):
        path = _target(output_dir, '模板_xlsx多表.xlsx')
        return TemplateGenerator._xlsx(path, list(SHEETS.items()))

    @staticmethod
    def generate_csv_single(output_dir):
        path = _target(output_dir, '模板_csv单表.csv')
        return TemplateGenerator._csv(path, SINGLE_EXAMPLES)

    @staticmethod
    def generate_csv_multi(output_dir):
        files = []
        for name, rows in SHEETS.items():
            path = _target(output_dir, f'模板_csv多表_{name}.csv')
            files.append(TemplateGenerator._csv(path, rows))
        return files
