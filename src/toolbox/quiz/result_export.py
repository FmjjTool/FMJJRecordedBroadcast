"""默认版练习成绩报告。"""
from .exchange import output_file


def export_result(session, file_path):
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "练习结果"

    # 标题
    ws.merge_cells('A1:F1')
    title_cell = ws['A1']
    title_cell.value = "练习结果报告"
    title_cell.font = Font(size=16, bold=True)
    title_cell.alignment = Alignment(horizontal='center', vertical='center')

    # 统计信息
    stats = session.get_statistics()
    ws['A3'] = "总题数："
    ws['B3'] = stats['total']
    ws['A4'] = "已答题数："
    ws['B4'] = stats['answered']
    ws['A5'] = "正确题数："
    ws['B5'] = stats['correct']
    ws['A6'] = "错误题数："
    ws['B6'] = stats['answered'] - stats['correct']
    ws['A7'] = "正确率："
    ws['B7'] = f"{stats['accuracy']:.1f}%"
    ws['A8'] = "得分："
    ws['B8'] = f"{stats.get('earned_score', 0)} / {stats.get('total_score', 0)}"

    # 设置统计信息样式
    for row in range(3, 9):
        ws[f'A{row}'].font = Font(bold=True)

    # 表头
    headers = ["题号", "题型", "题目内容", "你的答案", "正确答案", "结果",
               "分值", "得分", "解析"]
    ws.append([])  # 空行
    ws.append(headers)

    header_row = ws[10]
    for cell in header_row:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(start_color="4CAF50", end_color="4CAF50", fill_type="solid")
        cell.alignment = Alignment(horizontal='center', vertical='center')

    # 数据
    for idx, question in enumerate(session.questions):
        user_answer = session.get_user_answer(question.id)
        is_correct = session.get_answer_result(question.id) if user_answer else None

        result = "✓ 正确" if is_correct else ("✗ 错误" if user_answer else "未作答")
        q_score = session.get_question_score(question.id)
        got = q_score if is_correct else 0

        row_data = [
            idx + 1,
            question.question_type.value,
            question.content,
            user_answer if user_answer else "未作答",
            question.answer,
            result,
            q_score,
            got,
            question.explanation if question.explanation else "无"
        ]
        ws.append(row_data)

        # 设置行样式
        current_row = ws.max_row
        if is_correct:
            for col in range(1, 10):
                ws.cell(current_row, col).fill = PatternFill(start_color="E8F5E9", end_color="E8F5E9", fill_type="solid")
        elif user_answer and not is_correct:
            for col in range(1, 10):
                ws.cell(current_row, col).fill = PatternFill(start_color="FFEBEE", end_color="FFEBEE", fill_type="solid")

    # 设置列宽
    ws.column_dimensions['A'].width = 8
    ws.column_dimensions['B'].width = 12
    ws.column_dimensions['C'].width = 50
    ws.column_dimensions['D'].width = 15
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 12
    ws.column_dimensions['G'].width = 8
    ws.column_dimensions['H'].width = 8
    ws.column_dimensions['I'].width = 40

    # 保存

    # 题干、解析、填空作答等来自本机文件或用户输入，强制作为文本写入。
    for row in ws.iter_rows(min_row=11):
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = 's'
    with output_file(file_path, ('.xlsx',)) as temp:
        wb.save(temp)
