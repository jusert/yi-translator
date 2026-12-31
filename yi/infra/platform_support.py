"""Small OS-specific boundary; all application callers use the same contract."""
from __future__ import annotations
import os
from pathlib import Path


class FileLock:
    def __init__(self, path):
        self.path = Path(path)
        self.fd = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == 'nt':
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b' ')
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self):
        if self.fd is None:
            return
        try:
            if os.name == 'nt':
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError(f'另一个实例正在使用 {self.path.parent}')
        return self

    def __exit__(self, *_):
        self.release()


def external_popen(args, **kwargs):
    """Run native engines without inheriting the frozen Python library search path."""
    import subprocess
    import sys
    import threading
    env = dict(kwargs.pop('env', os.environ))
    if getattr(sys, 'frozen', False) and os.name != 'nt':
        original = env.get('LD_LIBRARY_PATH_ORIG')
        if original is None:
            env.pop('LD_LIBRARY_PATH', None)
        else:
            env['LD_LIBRARY_PATH'] = original
    if getattr(sys, 'frozen', False) and os.name == 'nt':
        import ctypes
        with _dll_lock:
            ctypes.windll.kernel32.SetDllDirectoryW(None)
            try:
                return subprocess.Popen(args, env=env, **kwargs)
            finally:
                ctypes.windll.kernel32.SetDllDirectoryW(str(getattr(sys, '_MEIPASS', '')))
    return subprocess.Popen(args, env=env, **kwargs)


import threading
_dll_lock = threading.Lock()


class ProcessGroup:
    """Own only a child process tree; Windows kills members if the host crashes."""
    def __init__(self):
        self.handle = None
        if os.name != 'nt':
            return
        import ctypes
        from ctypes import wintypes as w
        class Basic(ctypes.Structure):
            _fields_ = [('ProcessTime',ctypes.c_int64),('JobTime',ctypes.c_int64),
                ('LimitFlags',w.DWORD),('MinWS',ctypes.c_size_t),('MaxWS',ctypes.c_size_t),
                ('ActiveProcessLimit',w.DWORD),('Affinity',ctypes.c_size_t),
                ('PriorityClass',w.DWORD),('SchedulingClass',w.DWORD)]
        class IO(ctypes.Structure):
            _fields_ = [(name,ctypes.c_uint64) for name in ('ReadOps','WriteOps','OtherOps','ReadBytes','WriteBytes','OtherBytes')]
        class Extended(ctypes.Structure):
            _fields_ = [('Basic',Basic),('IO',IO),('ProcessMemory',ctypes.c_size_t),
                ('JobMemory',ctypes.c_size_t),('PeakProcessMemory',ctypes.c_size_t),('PeakJobMemory',ctypes.c_size_t)]
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.CreateJobObjectW.restype=w.HANDLE
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,w.LPCWSTR]
        kernel.SetInformationJobObject.argtypes=[w.HANDLE,ctypes.c_int,ctypes.c_void_p,w.DWORD]
        kernel.AssignProcessToJobObject.argtypes=[w.HANDLE,w.HANDLE]
        kernel.CloseHandle.argtypes=[w.HANDLE]
        handle=kernel.CreateJobObjectW(None,None)
        info=Extended();info.Basic.LimitFlags=0x2000
        if not handle or not kernel.SetInformationJobObject(handle,9,ctypes.byref(info),ctypes.sizeof(info)):
            if handle: kernel.CloseHandle(handle)
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle=handle;self.kernel=kernel

    def attach(self, process):
        if self.handle is not None:
            import ctypes
            from ctypes import wintypes
            if not self.kernel.AssignProcessToJobObject(self.handle,wintypes.HANDLE(int(process._handle))):
                raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.handle is not None:
            self.kernel.CloseHandle(self.handle)
            self.handle=None


def nvidia_smi_command():
    import shutil
    found = shutil.which('nvidia-smi')
    if found:
        return found
    if os.name == 'nt':
        for path in (Path(os.environ.get('WINDIR', r'C:\Windows')) / 'System32/nvidia-smi.exe',
                     Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'NVIDIA Corporation/NVSMI/nvidia-smi.exe'):
            if path.is_file():
                return str(path)
    return 'nvidia-smi'

