"""探测周边图片的 90° 朝向（可选，仅 Windows）。

使用系统自带的 Windows.Media.Ocr 与 Windows.Media.FaceAnalysis，
不联网下载模型、不读写凭据。通过受控子进程调用 Windows PowerShell 5.1，
输入输出只经过 stdin/stdout JSON，结果仅在内存中使用。

调用方传入 4 个顺时针旋转角度（0/90/180/270）对应的全图缩略 JPEG 与
中心裁切 JPEG；返回每份的 OCR 文本与人脸框，由调用方决定是否旋转。
失败或非 Windows 时返回 None，调用方保持原图不变。
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
from typing import Optional

_MAX_SAMPLE_BYTES = 2 * 1024 * 1024
_MAX_TOTAL_BYTES = 12 * 1024 * 1024
_MAX_STDOUT = 256 * 1024

_SCRIPT = r"""
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.FaceAnalysis.FaceDetector, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
  $m = $asTaskGeneric.MakeGenericMethod($type)
  $t = $m.Invoke($null, @($op))
  $t.Wait(-1) | Out-Null
  $t.Result
}
function Decode-Bitmap($path) {
  $f = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
  $stream = Await ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
  $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  return @{ bmp = $bmp; stream = $stream }
}
$ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$face = Await ([Windows.Media.FaceAnalysis.FaceDetector]::CreateAsync()) ([Windows.Media.FaceAnalysis.FaceDetector])
$faceListType = $null
foreach ($m in $face.GetType().GetMethods()) {
  if ($m.Name -eq 'DetectFacesAsync' -and $m.ReturnType.IsGenericType) {
    $faceListType = $m.ReturnType.GetGenericArguments()[0]
    break
  }
}
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$out = @()
foreach ($item in $payload.items) {
  $text = ''
  $faces = @()
  if ($ocr -and $item.center) {
    $h1 = $null
    try {
      $h1 = Decode-Bitmap $item.center
      $res = Await ($ocr.RecognizeAsync($h1.bmp)) ([Windows.Media.Ocr.OcrResult])
      if ($res -and $res.Text) { $text = [string]$res.Text }
    } catch {
      $text = ''
    } finally {
      if ($h1 -and $h1.stream) { $h1.stream.Dispose() }
    }
  }
  if ($face -and $faceListType -and $item.full) {
    $h2 = $null
    try {
      $h2 = Decode-Bitmap $item.full
      $found = Await ($face.DetectFacesAsync($h2.bmp)) $faceListType
      foreach ($ff in $found) {
        $r = $ff.FaceBox
        $faces += ,@([double]$r.X, [double]$r.Y, [double]$r.Width, [double]$r.Height)
      }
    } catch {
      $faces = @()
    } finally {
      if ($h2 -and $h2.stream) { $h2.stream.Dispose() }
    }
  }
  $out += @{ cw = [int]$item.cw; text = $text; faces = $faces }
}
ConvertTo-Json -InputObject @($out) -Depth 6 -Compress
"""


def _powershell_command(script: str):
    from .subprocess_guard import system_executable
    exe = system_executable("WindowsPowerShell/v1.0/powershell.exe")
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return [str(exe), "-NoLogo", "-NoProfile", "-NonInteractive",
            "-EncodedCommand", encoded]


def detect_orientations(samples: dict) -> Optional[dict]:
    """返回 {cw: {"text": str, "faces": [[x, y, w, h], ...]}}；失败返回 None。"""
    if os.name != "nt":
        return None
    if not isinstance(samples, dict) or set(samples) != {0, 90, 180, 270}:
        return None
    total = 0
    for cw in (0, 90, 180, 270):
        item = samples.get(cw)
        if not isinstance(item, dict):
            return None
        for key in ("full", "center"):
            data = item.get(key)
            if not isinstance(data, (bytes, bytearray)) or not data:
                return None
            if len(data) > _MAX_SAMPLE_BYTES:
                return None
            total += len(data)
    if total > _MAX_TOTAL_BYTES:
        return None
    folder = None
    try:
        from .subprocess_guard import ProcessError, run
        folder = tempfile.mkdtemp(prefix="FengMingToolbox_orient_")
        payload_items = []
        for cw in (0, 90, 180, 270):
            full_path = os.path.join(folder, f"{cw}_full.jpg")
            center_path = os.path.join(folder, f"{cw}_center.jpg")
            with open(full_path, "xb") as handle:
                handle.write(samples[cw]["full"])
            with open(center_path, "xb") as handle:
                handle.write(samples[cw]["center"])
            payload_items.append({"cw": cw, "full": full_path, "center": center_path})
        body = json.dumps({"items": payload_items}, ensure_ascii=True).encode("utf-8")
        completed = run(_powershell_command(_SCRIPT), timeout=20, cwd=folder,
                        input=body, capture_output=True, check=False,
                        max_output_bytes=_MAX_STDOUT)
        if completed.returncode != 0:
            return None
        raw = completed.stdout
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            return None
        result = {}
        for item in parsed:
            if not isinstance(item, dict):
                return None
            cw = item.get("cw")
            if cw not in (0, 90, 180, 270) or cw in result:
                return None
            text = item.get("text")
            if not isinstance(text, str):
                text = ""
            faces = []
            raw_faces = item.get("faces") or []
            if isinstance(raw_faces, dict):
                raw_faces = [raw_faces]
            if not isinstance(raw_faces, list):
                return None
            for box in raw_faces:
                if (isinstance(box, list) and len(box) == 4
                        and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                for v in box)):
                    faces.append([float(v) for v in box])
            result[cw] = {"text": text[:4096], "faces": faces}
        if set(result) != {0, 90, 180, 270}:
            return None
        return result
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError, ProcessError):
        return None
    finally:
        if folder:
            try:
                shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                pass