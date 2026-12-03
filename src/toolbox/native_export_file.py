"""L5 seekable native export files with sealed writer receipts.

The trusted caller owns growth/entry budgets and supplies an owner with
checkpoint(), reject(), failed, published and receipts. Publication is exclusive
and no-follow; original-writer identity and digest authorize the later pinned
download. This is cooperative local I/O, not a hard OS time or disk quota.
"""
from __future__ import annotations

import os

class NativeExportFile:
    """Seekable native FILE_CREATE temporary, published only after flush/close."""
    def __init__(self,owner,path):
        import ctypes
        import msvcrt
        from contextlib import ExitStack
        from toolbox.native_media_directory import locked_directory
        self.owner,self.path,self.raw=owner,path,None
        self._parent=ExitStack(); self._temporary=ExitStack(); self._writer=ExitStack()
        self.closed=False
        try:
            guard=self._parent.enter_context(locked_directory(path.parent))
            if guard.check(path.name,missing_ok=True): raise FileExistsError('导出目标已存在')
            self.temp=self._temporary.enter_context(guard.temporary())
            handle,_,_=self._writer.enter_context(guard.native.opened(
                self.temp.name,guard.handle,directory=False,write=True))
            api=guard.native; w=api.w; k=api.k
            k.GetCurrentProcess.restype=w.HANDLE
            k.DuplicateHandle.argtypes=[w.HANDLE,w.HANDLE,w.HANDLE,ctypes.POINTER(w.HANDLE),w.DWORD,w.BOOL,w.DWORD]
            k.DuplicateHandle.restype=w.BOOL
            duplicate=w.HANDLE(); process=k.GetCurrentProcess()
            if not k.DuplicateHandle(process,handle,process,ctypes.byref(duplicate),0,False,2):
                raise OSError('无法建立受控导出文件')
            try: fd=msvcrt.open_osfhandle(duplicate.value,os.O_RDWR|os.O_BINARY)
            except BaseException:
                k.CloseHandle(duplicate); raise
            self._writer.callback(os.close,fd)
            self.raw=os.fdopen(fd,'r+b',buffering=0,closefd=False)
        except BaseException:
            self.owner.failed=True
            self._cleanup()
            raise

    def _cleanup(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            stack.callback(self._parent.close)
            stack.callback(self._temporary.close)
            stack.callback(self._writer.close)
            if self.raw is not None: stack.callback(self.raw.close)

    def write(self,data): return self.raw.write(data)
    def tell(self): return self.raw.tell()
    def seek(self,*args): return self.raw.seek(*args)
    def flush(self): return self.raw.flush()

    def close(self):
        if self.closed: return
        self.closed=True
        try:
            self.owner.checkpoint()
            self.raw.flush(); os.fsync(self.raw.fileno())
            size=os.fstat(self.raw.fileno()).st_size
            # Seal the original seekable writer before its no-overwrite
            # publication. Never mint a receipt by reopening a pathname.
            import hashlib,msvcrt
            from toolbox.recording_cover_storage import _WindowsApi
            from toolbox.recording_download import RecordingReceipt
            api=_WindowsApi();handle=msvcrt.get_osfhandle(self.raw.fileno())
            identity=api.identity(handle);digest=hashlib.sha256();received=0
            if self.raw.seek(0)!=0: self.owner.reject()
            while received<size:
                self.owner.checkpoint()
                chunk=self.raw.read(min(65536,size-received))
                if type(chunk) is not bytes or not chunk: self.owner.reject()
                digest.update(chunk);received+=len(chunk)
            self.owner.checkpoint()
            if self.raw.read(1)!=b'' or api.identity(handle)!=identity or os.fstat(self.raw.fileno()).st_size!=size:
                self.owner.reject()
            receipt=RecordingReceipt(identity,size,digest.digest())
            self.raw.close(); self._writer.close()
            self.owner.checkpoint()
            self.temp.publish(self.path.name)
            self._temporary.close()
            self.owner.published[self.path]=size
            if receipt is not None: self.owner.receipts[self.path]=receipt
        except BaseException:
            self.owner.failed=True
            raise
        finally:
            self._cleanup()
