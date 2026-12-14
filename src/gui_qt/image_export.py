"""Qt 图片编码共用受控目标，保留各页面自己的格式与质量设置。"""
from PySide6.QtCore import QFile, QFileDevice, QIODevice

from toolbox.image_crop_output import CropOutputError


def save_qimage(image, destination, fmt, quality):
    def encode(descriptor, output_format, output_quality):
        output = QFile()
        if not output.open(descriptor, QIODevice.WriteOnly, QFileDevice.DontCloseHandle):
            raise CropOutputError("图片导出失败：无法打开临时编码文件，请重试")
        try:
            result = image.save(output, output_format, output_quality)
            if not output.flush():
                raise CropOutputError("图片导出失败：临时图片写入不完整，请检查可用空间")
            return result
        finally:
            output.close()

    return destination.save(encode, fmt, quality)
