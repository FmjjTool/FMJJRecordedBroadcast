"""L4 traditional scan filters; no Qt, configuration, AI or file writes."""
from __future__ import annotations
import math
import numpy as np

PRESETS = {
    "B1": {"radius_px": 2, "sigma_spatial_px": 1.0, "sigma_color": 12.0},
    "B2": {"radius_px": 3, "sigma_spatial_px": 1.5, "sigma_color": 24.0},
    "B3": {"radius_px": 4, "sigma_spatial_px": 2.0, "sigma_color": 36.0},
}
PRESET_LABELS = {"B1": "较轻 B1", "B2": "适中 B2", "B3": "较强 B3"}
ALGORITHM_VERSION = "square_bilateral_rgb_v1"

class ScanOptimizeError(ValueError):
    pass

class ScanOptimizeCancelled(ScanOptimizeError):
    pass

def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise ScanOptimizeCancelled("已取消扫描优化")

def parameters(value="B1"):
    if isinstance(value, str):
        if value not in PRESETS:
            raise ScanOptimizeError("扫描优化参数无效")
        return dict(PRESETS[value])
    if type(value) is not dict or set(value) != set(PRESETS["B1"]):
        raise ScanOptimizeError("扫描优化参数不完整")
    r = value["radius_px"]
    if type(r) is not int or not 1 <= r <= 8:
        raise ScanOptimizeError("处理半径须为 1–8 像素")
    out = {"radius_px": r}
    for key, lo, hi in (("sigma_spatial_px", .1, 12.), ("sigma_color", 1., 80.)):
        v = value[key]
        if type(v) not in (int, float) or not math.isfinite(v) or not lo <= v <= hi:
            raise ScanOptimizeError("扫描优化强度超出允许范围")
        out[key] = float(v)
    return out

def filter_pixels(pixels, preset="B1", *, cancel=None, progress=None):
    """Square bilateral filter in bounded tiles; alpha is immutable.

    Hidden RGB never contributes to visible pixels. Partial alpha scales neighbor
    contributions. This equals the sample operator for opaque RGB images.
    """
    p = parameters(preset)
    a = np.asarray(pixels)
    if a.dtype != np.uint8 or a.ndim != 3 or a.shape[2] not in (3, 4):
        raise ScanOptimizeError("只支持 8 位 RGB/RGBA 像素")
    h, w, channels = a.shape
    if not h or not w or h*w > 120_000_000 or max(h, w) > 20_000:
        raise ScanOptimizeError("图片尺寸超过扫描优化限制")
    check_cancel(cancel)
    out = np.empty_like(a)
    r, ss, sc = p["radius_px"], p["sigma_spatial_px"], p["sigma_color"]
    tile = 256
    total = math.ceil(h/tile)*math.ceil(w/tile)
    count = 0
    for top in range(0, h, tile):
        for left in range(0, w, tile):
            check_cancel(cancel)
            bottom, right = min(top+tile, h), min(left+tile, w)
            y0, x0 = max(0, top-r), max(0, left-r)
            y1, x1 = min(h, bottom+r), min(w, right+r)
            block = a[y0:y1, x0:x1]
            pad = ((max(0,r-top), max(0,bottom+r-h)),
                   (max(0,r-left), max(0,right+r-w)), (0,0))
            block = np.pad(block, pad, mode="symmetric" if min(h,w)==1 else "reflect")
            th, tw = bottom-top, right-left
            center = block[r:r+th, r:r+tw, :3].astype(np.float32)
            acc = np.zeros_like(center)
            weights = np.zeros((th,tw), np.float32)
            for dy in range(-r,r+1):
                check_cancel(cancel)
                for dx in range(-r,r+1):
                    nb = block[r+dy:r+dy+th,r+dx:r+dx+tw,:3].astype(np.float32)
                    distance = np.mean((nb-center)**2, axis=2)
                    wt = np.exp(-(distance/(2*sc*sc)+(dx*dx+dy*dy)/(2*ss*ss)))
                    if channels == 4:
                        wt *= block[r+dy:r+dy+th,r+dx:r+dx+tw,3]/255.
                    acc += nb*wt[:,:,None]
                    weights += wt
            result = np.clip(np.rint(acc/np.maximum(weights[:,:,None],1e-20)),0,255).astype(np.uint8)
            if channels == 4:
                alpha = a[top:bottom,left:right,3]
                result[alpha==0] = a[top:bottom,left:right,:3][alpha==0]
                out[top:bottom,left:right,3] = alpha
            out[top:bottom,left:right,:3] = result
            count += 1
            if progress:
                progress(count,total,"正在减轻扫描纹理")
    check_cancel(cancel)
    return out

def spectrum_evidence(pixels):
    """Measure periodicity, never infer that periodic material must be removed."""
    a = np.asarray(pixels)
    if a.ndim != 3 or min(a.shape[:2]) < 32:
        return {"valid": False, "reason": "分析区域太小"}
    if a.shape[2] == 4 and np.mean(a[:,:,3] == 255) < .98:
        return {"valid": False, "reason": "分析区域含透明边，请选择内部区域"}
    n = min(384,*a.shape[:2])
    a = a[:n,:n,:3].astype(np.float64) @ np.array([.2126,.7152,.0722])
    yy,xx = np.mgrid[0:n,0:n]
    x = np.column_stack((xx.ravel()/n,yy.ravel()/n,np.ones(n*n)))
    a -= (x @ np.linalg.lstsq(x,a.ravel(),rcond=None)[0]).reshape(n,n)
    if float(np.std(a)) < 1e-6:
        return {"valid":False,"reason":"区域缺少可测量的纹理"}
    power = np.abs(np.fft.fftshift(np.fft.fft2(a*np.outer(np.hanning(n),np.hanning(n)))) )**2
    f = np.fft.fftshift(np.fft.fftfreq(n))
    fx,fy = np.meshgrid(f,f)
    radius = np.hypot(fx,fy)
    valid = (radius>.05)&(radius<.48)&((fy>0)|((fy==0)&(fx>0)))
    score = np.where(valid,power,0.)
    peaks=[]
    for _ in range(6):
        v,u = np.unravel_index(np.argmax(score),score.shape)
        dist = np.hypot(xx-u,yy-v)
        bg = power[(dist>=5)&(dist<=12)]
        prominence = float(10*np.log10((power[v,u]+1e-12)/(np.median(bg)+1e-12)))
        peaks.append({"fx":float(fx[v,u]),"fy":float(fy[v,u]),
                      "period_px":float(1/radius[v,u]),
                      "frequency_direction_deg":float(np.degrees(np.arctan2(fy[v,u],fx[v,u]))%180),
                      "prominence_db":prominence})
        score[dist<=6]=0
    return {"valid":True,"roi_pixels":n,"peaks":peaks,
            "method":"RGB亮度代理 / 去平面趋势 / Hann窗 / 二维FFT",
            "frequency_resolution":1/n}
