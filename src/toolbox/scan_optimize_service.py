"""L3 scan optimization use cases; source files read-only, PNG records derived.

No configuration/database owner. Each exported PNG owns its embedded schema-v1
parameter record. Source identity is verified for every action; no Qt dependency.
"""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import io
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import stat

import numpy as np
from PIL import Image, ImageCms, ImageOps, PngImagePlugin
from .native_media_directory import locked_directory
from .image_crop_output import CropDestination, CropExportCancelled, CropOutputError
from .scan_optimize_engine import (PRESETS, PRESET_LABELS, ALGORITHM_VERSION,
    ScanOptimizeError, ScanOptimizeCancelled, parameters, check_cancel,
    filter_pixels, spectrum_evidence)

MAX_BYTES=256*1024*1024
MAX_PIXELS=120_000_000
MAX_DIMENSION=20_000
MAX_ITEMS=1000
MAX_DIRECTORY_ENTRIES=20_000
EXTS={".png",".jpg",".jpeg",".webp",".bmp"}
FORMATS={"PNG","JPEG","WEBP","BMP"}

def _path(value):
    if not isinstance(value,(str,os.PathLike)):
        raise ScanOptimizeError("请选择本地图片路径")
    text=os.fspath(value)
    if not isinstance(text,str) or not re.match(r"^[A-Za-z]:[\\/]",text) or ".." in PureWindowsPath(text).parts:
        raise ScanOptimizeError("仅支持本地 NTFS 图片目录")
    return Path(os.path.abspath(text))

def _stamp(st):
    return (st.st_mtime_ns,st.st_size,st.st_dev,st.st_ino)

def _hash(stream,cancel):
    stream.seek(0);h=hashlib.sha256();size=0
    while True:
        check_cancel(cancel)
        b=stream.read(1024*1024)
        if not b:break
        size+=len(b)
        if size>MAX_BYTES:raise ScanOptimizeError("图片超过 256 MiB 限制")
        h.update(b)
    stream.seek(0)
    return h.hexdigest()

@contextmanager
def _source(source,*,cancel=None,decode=True):
    """Hold deny-write/delete native handles for entire decode/use lifetime."""
    expected=source if isinstance(source,dict) else None
    p=_path(expected.get("path") if expected else source)
    if p.suffix.lower() not in EXTS:raise ScanOptimizeError("图片格式不受支持")
    try:
        with locked_directory(p.parent) as directory:
            with directory.file(p.name) as stream:
                check_cancel(cancel)
                st=os.fstat(stream.fileno());stamp=_stamp(st)
                if not stat.S_ISREG(st.st_mode) or not 0<st.st_size<=MAX_BYTES:
                    raise ScanOptimizeError("图片文件无效或超过 256 MiB")
                digest=_hash(stream,cancel)
                header=stream.read(32);stream.seek(0)
                if header.startswith(b"\x89PNG\r\n\x1a\n") and (len(header)<25 or header[24]==16):
                    raise ScanOptimizeError("不支持 16 位 PNG，请先转换为 8 位图片")
                if expected is not None and (tuple(expected.get("stamp",()))!=stamp or expected.get("sha256")!=digest):
                    raise ScanOptimizeError("原图已发生变化，请重新导入")
                if not decode:
                    yield None,{"path":str(p),"stamp":stamp,"sha256":digest}
                else:
                    with Image.open(stream) as raw:
                        if raw.format not in FORMATS or getattr(raw,"n_frames",1)!=1:
                            raise ScanOptimizeError("不支持此格式或多帧图片")
                        if raw.width*raw.height>MAX_PIXELS or max(raw.size)>MAX_DIMENSION:
                            raise ScanOptimizeError("图片超过 1.2 亿像素或单边 20000 像素")
                        if raw.mode not in ("RGB","RGBA","L","LA","P"):
                            raise ScanOptimizeError("仅支持 8 位 RGB、灰度或调色板图片")
                        raw.load();check_cancel(cancel)
                        metadata={k:raw.info[k] for k in ("dpi","icc_profile","srgb","gamma") if k in raw.info}
                        profile=metadata.get("icc_profile")
                        if profile:
                            if not isinstance(profile,bytes) or not 128<=len(profile)<=4*1024*1024:
                                raise ScanOptimizeError("图片色彩配置无效或过大")
                            if raw.mode in ("L","LA") or profile[16:20]!=b"RGB ":
                                raise ScanOptimizeError("此色彩配置无法无损保留，请先转换为 8 位 RGB 图片")
                            try:ImageCms.ImageCmsProfile(io.BytesIO(profile))
                            except Exception:raise ScanOptimizeError("图片色彩配置无效") from None
                        else:metadata.pop("icc_profile",None)
                        orientation=raw.getexif().get(274,1)
                        if orientation in (5,6,7,8) and isinstance(metadata.get("dpi"),(list,tuple)):
                            metadata["dpi"]=tuple(reversed(metadata["dpi"]))
                        work=ImageOps.exif_transpose(raw) if orientation not in (1,None) else raw
                        try:
                            has_alpha="A" in work.getbands() or "transparency" in raw.info
                            target="RGBA" if has_alpha else "RGB"
                            normalized=work if work.mode==target else work.convert(target)
                            try:
                                yield normalized,{"path":str(p),"stamp":stamp,"sha256":digest,
                                    "name":p.name,"width":normalized.width,"height":normalized.height,
                                    "format":raw.format,"mode":target,"source_mode":raw.mode,
                                    "orientation":orientation,"metadata":metadata}
                            finally:
                                if normalized is not work:normalized.close()
                        finally:
                            if work is not raw:work.close()
                if _stamp(os.fstat(stream.fileno()))!=stamp:
                    raise ScanOptimizeError("读取期间原图已变化，请重新导入")
    except (ScanOptimizeError,CropExportCancelled,CropOutputError):raise
    except Exception:
        raise ScanOptimizeError("无法安全读取图片：文件被占用、损坏或目录包含链接") from None

def _png(image,metadata=None):
    stream=io.BytesIO()
    opts=_metadata_options(metadata or {})
    image.save(stream,**opts)
    return stream.getvalue()

def _enumerate(paths,cancel):
    if not isinstance(paths,(list,tuple)) or len(paths)>MAX_ITEMS:
        raise ScanOptimizeError("一次最多导入 1000 个路径")
    result=[];seen=set();entries_seen=0
    for value in paths:
        check_cancel(cancel);p=_path(value)
        with locked_directory(p.parent):
            st=os.stat(p,follow_symlinks=False)
            if getattr(st,"st_file_attributes",0)&0x400:
                raise ScanOptimizeError("不支持链接或重解析点目录")
        if stat.S_ISDIR(st.st_mode):
            with locked_directory(p):
                with os.scandir(p) as entries:
                    files=[]
                    for e in entries:
                        check_cancel(cancel)
                        entries_seen+=1
                        if entries_seen>MAX_DIRECTORY_ENTRIES:
                            raise ScanOptimizeError("一次目录扫描最多检查 20000 个条目，请选择更小的目录")
                        if e.is_file(follow_symlinks=False) and Path(e.name).suffix.lower() in EXTS:
                            files.append(p/e.name)
                            if len(files)+len(result)>MAX_ITEMS:raise ScanOptimizeError("一次最多导入 1000 张图片")
                candidates=sorted(files,key=lambda q:q.name.casefold())
        else:candidates=[p]
        for q in candidates:
            key=os.path.normcase(str(q))
            if key not in seen:result.append(q);seen.add(key)
        if len(result)>MAX_ITEMS:raise ScanOptimizeError("一次最多导入 1000 张图片")
    return result

def import_sources(paths,*,cancel=None,progress=None):
    items=[];errors=[]
    try:
        try:files=_enumerate(paths,cancel)
        except ScanOptimizeError:raise
        except Exception:raise ScanOptimizeError("无法安全枚举图片，请检查目录、权限与链接") from None
        for i,p in enumerate(files):
            check_cancel(cancel)
            try:
                with _source(p,cancel=cancel) as (im,data):
                    thumb=im.copy();thumb.thumbnail((96,96),Image.Resampling.LANCZOS)
                    data["thumbnail_png"]=_png(thumb,data["metadata"]);thumb.close()
                    data["id"]=data["sha256"]+":"+os.path.normcase(data["path"])
                    items.append(data)
            except ScanOptimizeCancelled:raise
            except ScanOptimizeError as exc:errors.append({"name":p.name,"error":str(exc)})
            if progress:progress(i+1,len(files),"正在导入扫描图片")
        check_cancel(cancel)
    except ScanOptimizeCancelled:return {"items":items,"errors":errors,"cancelled":True}
    return {"items":items,"errors":errors,"cancelled":False}

def _roi(value,width,height):
    if value is None:
        w,h=min(768,width),min(768,height)
        return ((width-w)//2,(height-h)//2,w,h)
    if not isinstance(value,(list,tuple)) or len(value)!=4 or any(type(v)is not int for v in value):
        raise ScanOptimizeError("预览区域无效")
    x,y,w,h=value
    if x<0 or y<0 or not 1<=w<=768 or not 1<=h<=768 or x+w>width or y+h>height:
        raise ScanOptimizeError("预览区域须位于原图内，单边不超过 768 像素")
    return x,y,w,h

def _bound_source(source):
    if not isinstance(source,dict):
        raise ScanOptimizeError("请先将原图导入扫描优化列表")
    stamp=source.get("stamp")
    digest=source.get("sha256")
    if (not isinstance(stamp,(list,tuple)) or len(stamp)!=4 or
            any(type(v)is not int for v in stamp) or
            not isinstance(digest,str) or not re.fullmatch(r"[0-9a-f]{64}",digest)):
        raise ScanOptimizeError("原图校验记录无效，请重新导入")
    _path(source.get("path"))
    return source

def preview(source,preset="B1",roi=None,*,cancel=None,progress=None):
    params=parameters(preset)
    source=_bound_source(source)
    with _source(source,cancel=cancel) as (im,data):
        x,y,w,h=_roi(roi,im.width,im.height);r=params["radius_px"]
        x0,y0=max(0,x-r),max(0,y-r);x1,y1=min(im.width,x+w+r),min(im.height,y+h+r)
        crop=im.crop((x0,y0,x1,y1))
        filtered=filter_pixels(np.asarray(crop),params,cancel=cancel,progress=progress)
        before=im.crop((x,y,x+w,y+h))
        with Image.fromarray(filtered) as full:
            after=full.crop((x-x0,y-y0,x-x0+w,y-y0+h))
        try:
            check_cancel(cancel)
            before_png=_png(before,data["metadata"]);after_png=_png(after,data["metadata"])
            check_cancel(cancel)
            return {"before_png":before_png,"after_png":after_png,
                "roi":(x,y,w,h),"width":im.width,"height":im.height,"preset":params}
        finally:
            crop.close();before.close();after.close()

def analyze(source,rois=None,*,cancel=None,progress=None):
    source=_bound_source(source)
    with _source(source,cancel=cancel) as (im,data):
        if rois is None:
            w,h=min(384,im.width),min(384,im.height)
            rois=[(int((im.width-w)*q),int((im.height-h)*q),w,h) for q in (.2,.5,.8)]
        if not isinstance(rois,(list,tuple)) or not 1<=len(rois)<=9:
            raise ScanOptimizeError("分析区域数量须为 1–9")
        evidence=[];seen=set()
        for i,value in enumerate(rois):
            check_cancel(cancel);x,y,w,h=_roi(value,im.width,im.height)
            n=min(384,w,h);key=(x,y,n,n)
            if key in seen:continue
            seen.add(key)
            with im.crop((x,y,x+n,y+n)) as region:
                item=spectrum_evidence(np.asarray(region))
            item["roi"]=key;evidence.append(item)
            if progress:progress(i+1,len(rois),"正在测量周期纹理")
        valid=[e for e in evidence if e.get("valid")]
        # Matching locations across ROIs are supporting evidence, not calibrated probability.
        repeated=[]
        if len(valid)>=2:
            for peak in valid[0]["peaks"]:
                matches=[]
                for e in valid:
                    near=[p for p in e["peaks"] if p["prominence_db"]>=15 and
                          math.hypot(p["fx"]-peak["fx"],p["fy"]-peak["fy"])<=.015]
                    if near:matches.append(max(near,key=lambda p:p["prominence_db"]))
                if len(matches)>=2:
                    repeated.append({"period_px":float(np.median([m["period_px"] for m in matches])),
                        "frequency_direction_deg":peak["frequency_direction_deg"],"support_rois":len(matches)})
        period=repeated[0]["period_px"] if repeated else None
        suggest="B1" if period is not None and period<=6 else None
        summary=(f"多个区域存在重复纹理，主要周期约 {period:.2f} 像素。" if period else
                 "尚未发现跨区域稳定的周期纹理。")
        check_cancel(cancel)
        return {"summary":summary,"rois":evidence,"repeated_peaks":repeated,
            "suggested_preset":suggest,"warning":"周期性也可能来自布纹或正常图案；建议仅是较轻试处理起点，请用文字、轮廓和材质区域验收。"}

def _metadata_options(metadata,record=None):
    opts={"format":"PNG","compress_level":4}
    if metadata.get("icc_profile"):opts["icc_profile"]=metadata["icc_profile"]
    dpi=metadata.get("dpi")
    if isinstance(dpi,(list,tuple)) and len(dpi)==2 and all(isinstance(v,(int,float)) and math.isfinite(v) and 0<v<100000 for v in dpi):opts["dpi"]=dpi
    info=PngImagePlugin.PngInfo()
    if record is not None:info.add_itxt("scan_optimize",json.dumps(record,ensure_ascii=False))
    if not metadata.get("icc_profile"):
        if type(metadata.get("srgb"))is int and 0<=metadata["srgb"]<=3:info.add(b"sRGB",bytes([metadata["srgb"]]))
        gamma=metadata.get("gamma")
        if isinstance(gamma,(int,float)) and math.isfinite(gamma) and 0<gamma<100:info.add(b"gAMA",round(gamma*100000).to_bytes(4,"big"))
    opts["pnginfo"]=info
    return opts

def export_batch(sources,out_dir,preset="B1",*,cancel=None,progress=None):
    params=parameters(preset);target=_path(out_dir)
    if not isinstance(sources,(list,tuple)) or not 1<=len(sources)<=MAX_ITEMS:
        raise ScanOptimizeError("导出数量须为 1–1000 张")
    completed=[];errors=[];stopped=False
    try:
        with locked_directory(target):
            for index,source in enumerate(sources):
                check_cancel(cancel)
                name=Path(str(source.get("path",""))).name if isinstance(source,dict) else "图片"
                output=None;result=None;pixels=None
                try:
                    with _source(_bound_source(source),cancel=cancel) as (im,data):
                        def report(done,total,message):
                            if progress:progress(index*100+int(done*90/max(1,total)),len(sources)*100,f"{index+1}/{len(sources)} · {message}")
                        pixels=np.asarray(im)
                        result=filter_pixels(pixels,params,cancel=cancel,progress=report)
                        output=Image.fromarray(result)
                        record={"schema_version":1,"algorithm":ALGORITHM_VERSION,"parameters":params,
                            "source_name":data["name"],"source_sha256":data["sha256"],
                            "source_size_bytes":data["stamp"][1],"dimensions":[im.width,im.height],
                            "exif_orientation_applied":data["orientation"],"ai_used":False,
                            "acceptance":"待人工验收","auto_color":False,"sharpen":False}
                        opts=_metadata_options(data["metadata"],record)
                        stem=re.sub(r'[<>:"/\\|?*\x00-\x1f]','_',Path(data["name"]).stem).rstrip(' .')[:100] or "scan"
                        path=target/(stem+"_扫描优化.png")
                        def encoder(fd,fmt,quality):
                            if cancel is not None and cancel.is_set():raise CropExportCancelled("已取消扫描优化")
                            with os.fdopen(os.dup(fd),"w+b") as stream:
                                output.save(stream,**opts);stream.flush();stream.seek(0)
                                with Image.open(stream) as check:
                                    check.load()
                                    if check.size!=output.size or check.mode!=output.mode:
                                        raise ScanOptimizeError("导出图片读回校验失败")
                                    if check.info.get("icc_profile")!=data["metadata"].get("icc_profile"):
                                        raise ScanOptimizeError("导出色彩配置校验失败")
                                    if "dpi" in opts and any(abs(a-b)>.03 for a,b in zip(check.info.get("dpi",(0,0)),opts["dpi"])):
                                        raise ScanOptimizeError("导出分辨率记录校验失败")
                                    if not opts.get("icc_profile"):
                                        original=data["metadata"]
                                        if type(original.get("srgb"))is int and 0<=original["srgb"]<=3 and check.info.get("srgb")!=original["srgb"]:
                                            raise ScanOptimizeError("导出 sRGB 记录校验失败")
                                        gamma=original.get("gamma")
                                        if isinstance(gamma,(int,float)) and math.isfinite(gamma) and 0<gamma<100 and abs(check.info.get("gamma",0)-gamma)>.000011:
                                            raise ScanOptimizeError("导出 gamma 记录校验失败")
                                    if output.mode=="RGBA" and check.getchannel("A").tobytes()!=im.getchannel("A").tobytes():
                                        raise ScanOptimizeError("透明通道校验失败")
                                    if json.loads(check.info.get("scan_optimize","{}"))!=record:
                                        raise ScanOptimizeError("导出参数记录校验失败")
                            if cancel is not None and cancel.is_set():raise CropExportCancelled("已取消扫描优化")
                            return True
                        with CropDestination(path,unique=True,cancel=cancel) as dest:
                            saved=dest.save(encoder,"PNG",-1)
                        if not saved:raise ScanOptimizeError("PNG 编码失败，未发布结果")
                        completed.append({"path":saved,"name":Path(saved).name,"source_name":data["name"],"record":record})
                except (ScanOptimizeCancelled,CropExportCancelled):raise ScanOptimizeCancelled("已取消扫描优化")
                except CropOutputError as exc:
                    errors.append({"name":name,"error":str(exc)});stopped=True
                    break
                except Exception as exc:
                    error=str(exc) if isinstance(exc,ScanOptimizeError) else "导出失败：图片被占用或目标不可安全写入"
                    errors.append({"name":name,"error":error})
                finally:
                    if output is not None:output.close()
                    output=None;result=None;pixels=None
                if progress:progress((index+1)*100,len(sources)*100,"已完成当前图片")
    except (ScanOptimizeCancelled,CropExportCancelled):
        return {"completed":completed,"errors":errors,"cancelled":True,"stopped":False}
    except Exception:
        errors.append({"name":"导出目录","error":"导出已停止：目标目录不可安全访问，请选择其它目录"})
        stopped=True
    return {"completed":completed,"errors":errors,"cancelled":False,"stopped":stopped}
