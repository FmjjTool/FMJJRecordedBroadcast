"""Qt-free dashboard watch selection and bounded local-record drilldown.

No record/config replicas are persisted. Business files remain owned by tracker,
music_account and tcdoc; only config owner's narrow CAS writer may save the
existing home_watch_accounts preference. Opaque IDs last for this process and
bind source location, logical identity and record content, never a browser path.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import heapq
import hashlib
import hmac
import math
from pathlib import Path
import re
import secrets
import sys

from . import config_manager, dashboard_store as store
from .platform_names import ALL_PLATFORM_NAMES
from .output_privacy import public_payload

_KEY = secrets.token_bytes(32)
WINDOW = 1000
SOURCES = {"tracker": "网媒账号", "music": "音乐账号", "tcdoc": "文档指标", "tables": "表格变更"}
_FIELDS = {"platform","kind","name","fans","following","likes","video_count","weibo_count",
           "sign","official_title","verified_reason","verified","level","error","fans_source",
           "fans_approximate","interactions","listens","songs","albums","mvs","works","region",
           "birthday","extra"}
_NUMBERS = {"fans","following","likes","video_count","weibo_count","level","interactions",
            "listens","songs","albums","mvs","works"}


def _opaque(context, *parts):
    return hmac.new(_KEY,store.canonical([str(context["root"]),str(context["config"]),str(context["export"]),*parts]),hashlib.sha256).hexdigest()


def _text(value, maximum=2048):
    if value is None: return ""
    if isinstance(value,(datetime,date)): return value.isoformat(sep=" ") if isinstance(value,datetime) else value.isoformat()
    if type(value) is not str: raise store.DashboardReadError()
    if len(value.encode("utf-8"))>maximum or any(0xD800<=ord(ch)<=0xDFFF for ch in value): raise store.DashboardReadError()
    return value


def _public(value):
    nodes = [0]
    def clean(item,depth=0):
        nodes[0]+=1
        if nodes[0]>12000 or depth>12: raise store.DashboardReadError("记录详情超过显示预算")
        if type(item) is dict:
            if len(item)>128: raise store.DashboardReadError()
            result={}
            for key,child in item.items():
                key=clean(_text(key,256),depth+1)
                if key in result: raise store.DashboardReadError()
                result[key]=clean(child,depth+1)
            return result
        if type(item) is list:
            if len(item)>500: raise store.DashboardReadError()
            return [clean(child,depth+1) for child in item]
        if type(item) is str:
            item = _text(item,32768)
            if re.search(r"(?<![A-Za-z0-9])(?:[A-Za-z]:[\\/]|\\\\[^\\ ]+\\|file:)",item,re.I): return "[本地路径已隐藏]"
            return item
        if item is None or type(item) is bool: return item
        if type(item) is int and item.bit_length()<=128: return item
        if type(item) is float and math.isfinite(item): return item
        raise store.DashboardReadError()
    result=public_payload(clean(value))
    if len(store.canonical(result))>256*1024: raise store.DashboardReadError()
    return result


@contextmanager
def account_context(allow_partial=False):
    context=store.config_snapshot()
    with store.ReadFiles() as files:
        accounts, manifests, seen, errors = [], [], set(), set()
        for source, filename in (("tracker","accounts.json"),("music","music_accounts.json")):
            folder=context["config"] if getattr(sys,"frozen",False) else context["root"] / "src" / ("tracker" if source=="tracker" else "music_account")
            try:
                handle=files.open(folder/filename)
                raw=None if handle is None else files.read(handle)
                items=[] if raw is None else store.decode(raw)
                if type(items) is not list or len(items)>500: raise store.DashboardReadError()
                entries=[]
                for item in items:
                    if type(item) is not dict: raise store.DashboardReadError()
                    name=_text(item.get("name") or "未命名账号",512).strip() or "未命名账号"
                    platform=_text(item.get("platform") or "",64)
                    url=_text(item.get("url") or "",4096)
                    key=source+"|"+platform+"|"+(url or name)
                    if any(ord(char)<32 or ord(char)==127 for char in key): raise store.DashboardReadError()
                    if key in seen: continue
                    seen.add(key)
                    entries.append({"key":key,"name":name,"platform":platform,"url":url,"source":source,
                                    "account_id":_opaque(context,"account",key)})
                accounts.extend(entries)
                manifests.append([source,items,None if raw is None else files.binding(handle,raw)])
            except Exception:
                if not allow_partial: raise store.DashboardReadError("观察账号清单无法完整读取") from None
                errors.add(source)
        if len(accounts)>500: raise store.DashboardReadError("观察账号超过选择预算")
        selected=context["convert"].get("home_watch_accounts")
        if selected is not None and (type(selected) is not list or len(selected)>500
                or any(type(key) is not str for key in selected) or len(set(selected))!=len(selected)):
            raise store.DashboardReadError("已存观察范围格式不支持")
        context.update(accounts=accounts,selection=selected,account_errors=errors,
                       watch_revision=_opaque(context,"watch",context["revision"],manifests))
        yield context,files


def _watch_dto(context):
    selection=context["selection"]
    chosen=None if selection is None else set(selection)
    accounts=[{"account_id":item["account_id"],"name":item["name"],"source":item["source"],
               "source_label":SOURCES[item["source"]],"platform":item["platform"],
               "platform_label":ALL_PLATFORM_NAMES.get(item["platform"],item["platform"] or "未知"),
               "selected":chosen is None or item["key"] in chosen} for item in context["accounts"]]
    return _public({"schema_version":1,"revision":context["watch_revision"],
                    "selection":None if selection is None else [item["account_id"] for item in accounts if item["selected"]],
                    "accounts":accounts,"total":len(accounts),"selected_count":sum(item["selected"] for item in accounts),
                    "default_all":selection is None})


def watch_settings():
    with account_context() as (context,_files): return _watch_dto(context)


def save_watch_settings(payload):
    if (type(payload) is not dict or set(payload)!={"revision","selection","confirmed"}
            or payload["confirmed"] is not True or type(payload["revision"]) is not str
            or re.fullmatch(r"[0-9a-f]{64}",payload["revision"]) is None): raise ValueError("观察账号设置格式无效")
    ids=payload["selection"]
    if ids is not None and (type(ids) is not list or len(ids)>500
            or any(type(value) is not str or re.fullmatch(r"[0-9a-f]{64}",value) is None for value in ids)
            or len(set(ids))!=len(ids)): raise ValueError("观察账号选择无效")
    with account_context() as (context,_files):
        if payload["revision"]!=context["watch_revision"]: raise ValueError("观察范围或账号清单已变化，请刷新后重试")
        mapping={account["account_id"]:account["key"] for account in context["accounts"]}
        if ids is not None and any(value not in mapping for value in ids): raise ValueError("所选账号已变化，请刷新后重试")
        chosen=None if ids is None else [mapping[value] for value in ids]
        try: saved=config_manager.save_dashboard_watch_settings(chosen,context["revision"])
        except Exception: raise ValueError("观察账号设置未能核实保存，请刷新核对后再操作") from None
        if saved!=chosen or type(saved) is not type(chosen): raise ValueError("观察账号设置写后核对失败")
    return watch_settings()


def _record(context, source, identity, when, title, summary, detail):
    safe=_public(detail)
    content={"source":source,"time":_time(when),"title":_text(title,1024),"summary":_text(summary,4096),"detail":safe}
    return {"record_id":_opaque(context,"record",source,identity,detail,content),"source":source,"source_label":SOURCES[source],
            "time":content["time"],"title":_public(content["title"]),"summary":_public(content["summary"]),"detail":safe}


def _time(value):
    text=_text(value,128)
    try:
        result=datetime.fromisoformat(text)
        if result.tzinfo is not None: result=result.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return result.isoformat(sep=" ",timespec="microseconds")
    except (ValueError,OverflowError): raise store.DashboardReadError("记录时间格式不支持") from None


def _number(value):
    if type(value) is bool or value is None or value=="": return None
    try:
        result=float(value)
        return int(result) if math.isfinite(result) and result.is_integer() and abs(result)<1e18 else None
    except (TypeError,ValueError,OverflowError): return None


def _account_records(context, files, source):
    from .utils import sanitize_filename
    all_accounts=[item for item in context["accounts"] if item["source"]==source]
    accounts=[item for item in all_accounts
              if context["selection"] is None or item["key"] in context["selection"]]
    result, paths = [],set()
    budget=context.setdefault("history_budget",{"compressed":0,"rows":0})
    for item in all_accounts:
        filename=sanitize_filename(item["name"],120,"账号",collapse_ws=False)+".xlsx"
        if filename.casefold() in paths: raise store.DashboardReadError("账号历史文件归属存在重名冲突")
        paths.add(filename.casefold())
    for account in accounts:
        filename=sanitize_filename(account["name"],120,"账号",collapse_ws=False)+".xlsx"
        folder=config_manager.export_category_path("tracker" if source=="tracker" else "music_tracker", context["export"])
        path=folder/filename
        # Historical owner keys by sanitized name; collisions cannot establish ownership.
        handle=files.open(path)
        if handle is None: continue
        raw=files.read(handle,8*1024**2); budget["compressed"]+=len(raw)
        if budget["compressed"]>32*1024**2: raise store.DashboardReadError("账号历史达到累计读取预算")
        binding=files.binding(handle,raw)
        rows=store.workbook_rows(raw,budget)
        if not rows: continue
        headers=rows[0]
        if any(type(key) is not str or len(key)>64 for key in headers) or len(set(headers))!=len(headers) or "time" not in headers: raise store.DashboardReadError("账号历史表头不支持")
        previous=None
        for index,values in enumerate(rows[1:],2):
            files.check(); budget["rows"]+=1
            if budget["rows"]>20000: raise store.DashboardReadError("账号历史达到累计记录预算")
            if not any(value not in (None,"") for value in values): continue
            original=dict(zip(headers,values)); when=_time(original.get("time"))
            if not when: raise store.DashboardReadError("账号历史缺少记录时间")
            current={key:(_text(value,8192) if isinstance(value,(str,datetime,date)) else value)
                     for key,value in original.items() if key in _FIELDS}
            deltas={}
            for field in _NUMBERS:
                a,b=_number(current.get(field)),_number((previous or {}).get(field))
                comparable=(field!="fans" or (not current.get("fans_approximate") and not (previous or {}).get("fans_approximate")
                            and current.get("fans_source")== (previous or {}).get("fans_source")))
                if a is not None and b is not None and comparable: deltas[field]=a-b
            detail={"account_id":account["account_id"],"name":account["name"],"platform":account["platform"],
                    "time":when,"current":current,"previous":previous or {},"deltas":deltas}
            summary="首次记录" if previous is None else " · ".join(field+" "+("+" if value>0 else "")+str(value) for field,value in sorted(deltas.items()) if value) or "本次数值无变化或口径不可比较"
            record=_record(context,source,[binding,account["key"],index],when,account["name"],summary,detail)
            heapq.heappush(result,(record["time"],record["record_id"],record))
            if len(result)>WINDOW+1: heapq.heappop(result)
            previous=current
    return [row[2] for row in result]


def _doc_names(context):
    values=context["convert"].get("tcdocs") or []
    if type(values) is not list or len(values)>500: raise store.DashboardReadError()
    return {_text(item.get("key"),512):_text(item.get("name") or item.get("key"),1024)
            for item in values if type(item) is dict and item.get("key")}


def _database_records(context,source):
    if source=="tcdoc":
        from .tcdoc import legacy_recent
        data=legacy_recent.read_recent(WINDOW+1)
        names=_doc_names(context)
        result=[]
        for row in data["rows"]:
            name=names.get(row["doc_key"],row["doc_key"])
            identity=["legacy-unbound",data["cache_stamp"],row["doc_key"],row["id"]]
            number=lambda value:"—" if value is None else str(value)
            detail={key:row[key] for key in ("date","views","members","readers","views_delta","members_delta")}
            detail.update(document=name,storage_mode="legacy-unbound",source_note="本地未绑定账户历史")
            record=_record(context,source,identity,row["ts"],"文档指标 · 本地未绑定账户历史",
                name+" · 浏览量 "+number(row["views"])+" · 成员 "+number(row["members"]),detail)
            record["source_label"]="文档指标 · 本地未绑定账户历史"
            result.append(record)
        return result
    from .dashboard_catalog import query_with_binding
    base=context["export"]/config_manager.EXPORT_CATEGORIES["tcdoc"]
    names=_doc_names(context)
    rows,binding=query_with_binding(base/"tables.db","SELECT id,ts,doc_key,tab_id,tab_name,kind,record_id,summary,before_json,after_json FROM changes ORDER BY ts DESC,id DESC LIMIT ?",(WINDOW+1,))
    result=[]
    for row in rows:
        before=store.decode(_text(row[8] or "{}",128*1024).encode("utf-8"))
        after=store.decode(_text(row[9] or "{}",128*1024).encode("utf-8"))
        result.append(_record(context,source,[binding,row[0],row[2],row[3],row[6]],row[1],
            names.get(row[2],"文档")+" / "+_text(row[4],1024),row[7] or row[5] or "表格变更",
            {"table":row[4],"kind":row[5],"summary":row[7],"before":before,"after":after}))
    return result


def _load_records(source):
    from .dashboard_catalog import read_session
    sources=list(SOURCES) if source=="all" else [source]
    result,statuses=[],[]
    with account_context(allow_partial=True) as (context,files), read_session():
        for kind in sources:
            try:
                if kind in context["account_errors"]: raise store.DashboardReadError()
                rows=_account_records(context,files,kind) if kind in ("tracker","music") else _database_records(context,kind)
                result.extend(rows)
                statuses.append({"source":kind,"state":"ready" if rows else "empty","windowed":len(rows)>WINDOW})
            except Exception:
                statuses.append({"source":kind,"state":"error","message":"此来源暂时无法安全完整读取"})
    return result,statuses


def recent_changes(source="all",page=1,page_size=20,order="time",direction="desc"):
    if type(source) is not str or source not in {"all",*SOURCES}: raise ValueError("变化来源无效")
    if type(page) is not int or not 1<=page<=1000 or type(page_size) is not int or not 1<=page_size<=100: raise ValueError("分页参数无效")
    if order not in ("time","source","title") or type(order) is not str or direction not in ("asc","desc") or type(direction) is not str: raise ValueError("排序参数无效")
    rows,statuses=_load_records(source)
    rows.sort(key=lambda row:(row["time"],row["record_id"]),reverse=True)
    windowed=len(rows)>WINDOW or any(value.get("windowed") for value in statuses)
    rows=rows[:WINDOW]
    rows.sort(key=lambda row:(str(row[order]).casefold(),row["time"],row["record_id"]),reverse=direction=="desc")
    start=(page-1)*page_size
    return _public({"schema_version":1,"rows":[{key:value for key,value in row.items() if key!="detail"} for row in rows[start:start+page_size]],
                    "total":len(rows),"page":page,"page_size":page_size,"order":order,"direction":direction,
                    "sources":statuses,"complete":not any(value["state"]=="error" for value in statuses),
                    "windowed":windowed,"window_limit":WINDOW,"id_scope":"current_process"})


def record_detail(record_id):
    if type(record_id) is not str or re.fullmatch(r"[0-9a-f]{64}",record_id) is None: raise ValueError("记录标识无效")
    rows,statuses=_load_records("all")
    match=next((row for row in rows if hmac.compare_digest(row["record_id"],record_id)),None)
    if match is None: raise ValueError("记录已变化、不在当前观察范围或无法读取，请刷新后重试")
    return _public({"schema_version":1,"record":match,"readonly":True})
