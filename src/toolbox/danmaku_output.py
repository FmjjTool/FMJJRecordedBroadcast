"""直播弹幕的本地输出。平台由后端确定，界面输入只允许作为房间号。"""
import re
from datetime import datetime

from toolbox.recording_sidecar_output import append_recording_csv


def room_number(value):
    if type(value) not in (str, int) or not re.fullmatch(r"[0-9]{1,32}", str(value)):
        raise ValueError("房间号格式不正确")
    return str(value)


def append_stats(directory, room, line):
    try:
        number = room_number(room)
        if type(line) is not str or len(line) > 4096:
            return ""
        fields = line.split(",")
        if len(fields) != 5:
            return ""
        path = directory(room=number) / f"{number}_{datetime.now():%Y%m%d}.csv"
        header = ["时间", "在线人数", "点赞数", "粉丝数", "累计观看"]
        return str(path) if append_recording_csv(path, fields, header) else ""
    except (OSError, ValueError):
        return ""
