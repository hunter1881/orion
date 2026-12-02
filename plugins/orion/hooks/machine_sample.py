"""One reading of the machine for the optional recorder: CPU, RAM, commit, swap or page file, disks, busiest programs.

    row, state = sample(previous)     # previous is None on the first call, else the last state

`row` is a JSON-ready dict that always has every key of ROW_KEYS; a reading that failed is None and one short entry
(`reader:ExceptionName`, never a message or a path) is added to `errors`. `state` is what the next call needs to turn
cumulative counters into rates (CPU %, cores per program, pages per second, disk busy %); it is opaque and not JSON.
`sample` never raises an Exception, has no side effect at import, writes nothing and, on Windows and Linux, starts no
process. macOS runs a few short commands with a timeout.

Privacy: a program is its executable NAME only (no command line, path, user or window title is ever read).
Memory per program (`top_ram`): Windows counts private bytes (PrivatePageCount, the committed private memory), so a program
whose pages were compressed or sent to the page file still shows. Linux and macOS count resident memory (rss); swapped-out
memory is NOT included (VmSwap needs one more file per process, not worth the cost every minute).

Sources (research note 2026-12-02, machine-recorder-sampling):
  Windows (ctypes): GetSystemTimes, GetActiveProcessorCount, GlobalMemoryStatusEx (through run_admission), EnumPageFilesW,
      IOCTL_DISK_PERFORMANCE: documented. NtQuerySystemInformation classes 5 (processes) and 2 (page counters): only
      partly documented (the process times, and the page counters, use the layout of the public
      `phnt` headers); a failure there gives null plus an error entry.
  Linux: /proc/stat, /proc/meminfo, /proc/vmstat, /proc/diskstats, /proc/<pid>/stat, /proc/uptime.
  macOS: ps, vm_stat, sysctl.
Limits: Windows reports CPU % from GetSystemTimes, which covers only one processor group (64 CPUs); above 64 logical CPUs
`cpu_pct` is derived from the sum of per-program cores instead. Linux page rates are swap traffic (pswpin/pswpout), not
hard faults. macOS has no commit figures and no disk figures (null), and its CPU % is derived from the programs seen.
"""
import datetime
import functools
import os
import struct
import sys
import time
from collections import Counter, namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path
import run_admission  # noqa: E402

GB = float(1 << 30)
TOP_NAMES = 6
TOP_PROCESSES = 3
NAME_MAX = 64
MIN_CORES = 0.005          # a program below this is not "busy": it is left out of the top lists
MAX_GROUP_CPUS = 64        # GetSystemTimes covers one processor group
COMMAND_TIMEOUT_S = 5
PAGE_BYTES = 4096          # EnumPageFilesW counts pages; every supported Windows architecture uses 4 KiB pages
WIN_EPOCH_FILETIME = 116444736000000000
FILETIME_PER_S = 1e7
UINT32 = 1 << 32
MAX_DISKS = 32
MAX_DISK_GAP = 3           # consecutive missing PhysicalDrive numbers that end the scan

ROW_KEYS = ('ts', 'gap_s', 'cpu_pct', 'cpus', 'free_ram_gb', 'total_ram_gb', 'commit_gb', 'commit_limit_gb',
            'swap_used_gb', 'pages_in_s', 'pages_out_s', 'disks', 'processes', 'top_cpu', 'top_process', 'top_ram',
            'errors')

Proc = namedtuple('Proc', 'name start cpu_s ram_gb')  # start and the snapshot's `now` share one clock, in seconds


# ---------------------------------------------------------------------------------------------- pure functions

def rate(previous, current, elapsed_s, wrap=None):
    """(current - previous) / elapsed_s, or None when it cannot be trusted.

    None for a missing value, no elapsed time, or a counter that went backwards. A counter of `wrap` size (32-bit page
    counters) that went backwards is read as one wrap, unless that would mean more than half the range (a reset).
    """
    if previous is None or current is None or elapsed_s is None or elapsed_s <= 0:
        return None
    delta = current - previous
    if delta < 0:
        if wrap is None:
            return None
        delta += wrap
        if delta < 0 or delta > wrap / 2:
            return None
    return delta / elapsed_s


def busy_pct(previous, current):
    """CPU busy % between two (idle, total) cumulative pairs, or None when the pairs do not make sense."""
    if previous is None or current is None:
        return None
    d_total = current[1] - previous[1]
    d_idle = current[0] - previous[0]
    if d_total <= 0 or d_idle < 0 or d_idle > d_total:
        return None
    return round(100.0 * (1.0 - d_idle / d_total), 1)


def disk_busy_pct(previous, current):
    """Disk busy % between two (busy, span) cumulative pairs in the same unit, clamped to 0..100; None when invalid."""
    d_span = current[1] - previous[1]
    d_busy = current[0] - previous[0]
    if d_span <= 0 or d_busy < 0:
        return None
    return round(min(100.0, 100.0 * d_busy / d_span), 1)


def clean_name(raw):
    """A name kept whole: printable characters only, at most NAME_MAX of them. For sources that hold a bare name (the
    Linux kernel's `comm`, where `ksoftirqd/0` and `kworker/u16:3-events` are names, not paths)."""
    name = ''.join(ch for ch in str(raw) if ch.isprintable()).strip()
    return name[:NAME_MAX] or '?'


def file_name(raw):
    """The last path piece of `raw`, then clean_name: for sources that may hold a path (Windows image names, macOS comm)."""
    return clean_name(str(raw).replace('\\', '/').rsplit('/', 1)[-1])


def process_cores(previous, current, elapsed_s):
    """Cores used per pid between two snapshots {'now': seconds, 'procs': {pid: Proc}}, or None without a usable pair.

    The same pid with the same start time is the same process: its CPU difference counts (a negative one is dropped).
    A pid that is new, or reused by a process that started after the previous snapshot, was born inside the window: all
    its CPU time is inside the window. A pid that is new but started BEFORE the previous snapshot could not be read then
    (protected, or a race): there is no baseline, so it is left out.
    """
    if not previous or not current or elapsed_s is None or elapsed_s <= 0:
        return None
    cores = {}
    for pid, proc in current['procs'].items():
        old = previous['procs'].get(pid)
        if old is not None and old.start == proc.start:
            used = proc.cpu_s - old.cpu_s
        elif proc.start >= previous['now']:
            used = proc.cpu_s
        else:
            continue
        if used >= 0:
            cores[pid] = used / elapsed_s
    return cores


def top_cpu(procs, cores):
    """At most TOP_NAMES `{name, n, cores}`: cores summed per program name, n = running instances of that name."""
    counts = Counter(p.name for p in procs.values())
    total = {}
    for pid, used in cores.items():
        name = procs[pid].name
        total[name] = total.get(name, 0.0) + used
    ranked = sorted(((used, name) for name, used in total.items() if used >= MIN_CORES), key=lambda t: (-t[0], t[1]))
    return [{'name': name, 'n': counts[name], 'cores': round(used, 2)} for used, name in ranked[:TOP_NAMES]]


def top_process(procs, cores):
    """At most TOP_PROCESSES `{name, pid, cores}`: the single busiest processes."""
    ranked = sorted(((used, pid) for pid, used in cores.items() if used >= MIN_CORES), key=lambda t: (-t[0], t[1]))
    return [{'name': procs[pid].name, 'pid': pid, 'cores': round(used, 2)} for used, pid in ranked[:TOP_PROCESSES]]


def top_ram(procs):
    """At most TOP_NAMES `{name, n, gb}`: memory summed per program name."""
    groups = {}
    for proc in procs.values():
        entry = groups.setdefault(proc.name, [0, 0.0])
        entry[0] += 1
        entry[1] += proc.ram_gb
    ranked = sorted(groups.items(), key=lambda kv: (-kv[1][1], kv[0]))
    return [{'name': name, 'n': n, 'gb': round(gb, 2)} for name, (n, gb) in ranked[:TOP_NAMES]]


# ---------------------------------------------------------------------------------------------- Linux parsers

def parse_stat_cpu(text):
    """(idle, total) ticks from the first `cpu` line of /proc/stat; idle includes iowait. Raises ValueError."""
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == 'cpu':
            values = [int(v) for v in parts[1:9]]  # user nice system idle iowait irq softirq steal (guest is in user)
            if len(values) < 5:
                raise ValueError('short cpu line')
            return values[3] + values[4], sum(values)
    raise ValueError('no cpu line')


def parse_vmstat(text):
    """{'pages_in': pswpin, 'pages_out': pswpout} from /proc/vmstat text (missing counters are left out)."""
    wanted = {'pswpin': 'pages_in', 'pswpout': 'pages_out'}
    found = {}
    for line in text.splitlines():
        name, _, value = line.partition(' ')
        if name in wanted and value.strip().isdigit():
            found[wanted[name]] = int(value)
    return found


def parse_diskstats(text, whole_disks, now_ms):
    """{name: (busy_ms, now_ms, in_flight)} for the names in `whole_disks`, from /proc/diskstats text."""
    disks = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 13 and parts[2] in whole_disks:
            try:
                disks[parts[2]] = (int(parts[12]), now_ms, int(parts[11]))  # io_ticks (ms), I/Os in flight
            except ValueError:
                continue
    return disks


def parse_proc_stat_line(text):
    """(name, cpu_ticks, start_ticks, rss_pages) from one /proc/<pid>/stat line. The name sits between the FIRST '(' and
    the LAST ')', because a name may contain spaces and parentheses. Raises ValueError (or IndexError) when malformed."""
    left, right = text.find('('), text.rfind(')')
    if left < 0 or right < left:
        raise ValueError('no name')
    rest = text[right + 2:].split()  # rest[0] is field 3 (state), so field n is rest[n - 3]
    return text[left + 1:right], int(rest[11]) + int(rest[12]), int(rest[19]), int(rest[21])


# ---------------------------------------------------------------------------------------------- macOS parsers

def parse_cputime(text):
    """Seconds from a ps `cputime` value: `[dd-]hh:mm:ss`, `mm:ss.cc` or `ss.cc`. Raises ValueError."""
    days = 0
    if '-' in text:
        day_text, _, text = text.partition('-')
        days = int(day_text)
    seconds = 0.0
    for piece in text.split(':'):
        seconds = seconds * 60 + float(piece)
    return days * 86400 + seconds


def parse_ps(text):
    """{pid: Proc} from `ps -axo pid=,rss=,cputime=,lstart=,comm=` text (rss in KB; comm reduced to its file name)."""
    procs = {}
    for line in text.splitlines():
        parts = line.split(None, 8)  # pid rss cputime then lstart (5 words) then the name, which may hold spaces
        if len(parts) < 9:
            continue
        try:
            start = time.mktime(time.strptime(' '.join(parts[3:8]), '%a %b %d %H:%M:%S %Y'))
            procs[int(parts[0])] = Proc(file_name(parts[8]), start, parse_cputime(parts[2]), int(parts[1]) * 1024 / GB)
        except (ValueError, OverflowError):
            continue
    return procs


def parse_vm_stat(text):
    """{'free_ram_gb', 'pages_in', 'pages_out'} from `vm_stat` text; free = free + inactive + speculative pages."""
    size = 4096
    pages = {}
    for line in text.splitlines():
        if 'page size of' in line:
            digits = [w for w in line.replace('(', ' ').split() if w.isdigit()]
            if digits:
                size = int(digits[0])
            continue
        key, _, value = line.partition(':')
        value = value.strip().rstrip('.')
        if value.isdigit():
            pages[key.strip().strip('"')] = int(value)
    found = {}
    if 'Pages free' in pages:
        free = pages['Pages free'] + pages.get('Pages inactive', 0) + pages.get('Pages speculative', 0)
        found['free_ram_gb'] = free * size / GB
    if 'Pageins' in pages:
        found['pages_in'] = pages['Pageins']
    if 'Pageouts' in pages:
        found['pages_out'] = pages['Pageouts']
    return found


def parse_swapusage(text):
    """GB used from `total = 2048.00M  used = 1024.00M  free = ...` (the vm.swapusage text). Raises ValueError."""
    words = text.replace('=', ' = ').split()
    value = words[words.index('used') + 2]
    units = {'K': 1 / (1 << 20), 'M': 1 / 1024, 'G': 1.0, 'T': 1024.0}
    return float(value[:-1]) * units[value[-1].upper()]


# ---------------------------------------------------------------------------------------------- Windows readers

@functools.lru_cache(maxsize=None)
def _win_types():
    import ctypes
    from ctypes import wintypes

    class DiskPerformance(ctypes.Structure):
        _fields_ = [('BytesRead', ctypes.c_int64), ('BytesWritten', ctypes.c_int64), ('ReadTime', ctypes.c_int64),
                    ('WriteTime', ctypes.c_int64), ('IdleTime', ctypes.c_int64), ('ReadCount', wintypes.DWORD),
                    ('WriteCount', wintypes.DWORD), ('QueueDepth', wintypes.DWORD), ('SplitCount', wintypes.DWORD),
                    ('QueryTime', ctypes.c_int64), ('StorageDeviceNumber', wintypes.DWORD),
                    ('StorageManagerName', ctypes.c_wchar * 8)]

    class SystemProcess(ctypes.Structure):  # SYSTEM_PROCESS_INFORMATION up to PrivatePageCount (x64 layout)
        _fields_ = [('NextEntryOffset', wintypes.ULONG), ('NumberOfThreads', wintypes.ULONG),
                    ('WorkingSetPrivateSize', ctypes.c_int64), ('HardFaultCount', wintypes.ULONG),
                    ('NumberOfThreadsHighWatermark', wintypes.ULONG), ('CycleTime', ctypes.c_uint64),
                    ('CreateTime', ctypes.c_int64), ('UserTime', ctypes.c_int64), ('KernelTime', ctypes.c_int64),
                    ('ImageNameLength', ctypes.c_ushort), ('ImageNameMaximumLength', ctypes.c_ushort),
                    ('ImageNameBuffer', ctypes.c_void_p), ('BasePriority', ctypes.c_long),
                    ('UniqueProcessId', ctypes.c_void_p), ('InheritedFromUniqueProcessId', ctypes.c_void_p),
                    ('HandleCount', wintypes.ULONG), ('SessionId', wintypes.ULONG), ('UniqueProcessKey', ctypes.c_void_p),
                    ('PeakVirtualSize', ctypes.c_size_t), ('VirtualSize', ctypes.c_size_t),
                    ('PageFaultCount', wintypes.ULONG), ('PeakWorkingSetSize', ctypes.c_size_t),
                    ('WorkingSetSize', ctypes.c_size_t), ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPagedPoolUsage', ctypes.c_size_t), ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaNonPagedPoolUsage', ctypes.c_size_t), ('PagefileUsage', ctypes.c_size_t),
                    ('PeakPagefileUsage', ctypes.c_size_t), ('PrivatePageCount', ctypes.c_size_t)]

    class PageFileInfo(ctypes.Structure):  # ENUM_PAGE_FILE_INFORMATION
        _fields_ = [('cb', wintypes.DWORD), ('Reserved', wintypes.DWORD), ('TotalSize', ctypes.c_size_t),
                    ('TotalInUse', ctypes.c_size_t), ('PeakUsage', ctypes.c_size_t)]

    pagefile_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPCWSTR)
    return DiskPerformance, SystemProcess, PageFileInfo, pagefile_callback


_win_functions = {}


def _win_function(dll, name, restype, argtypes):
    """A declared (restype and argtypes) function of a Windows DLL, looked up once."""
    function = _win_functions.get((dll, name))
    if function is None:
        import ctypes
        function = getattr(ctypes.WinDLL(dll, use_last_error=True), name)
        function.restype = restype
        function.argtypes = argtypes
        _win_functions[(dll, name)] = function
    return function


def _filetime_int(filetime):
    return (filetime.dwHighDateTime << 32) | filetime.dwLowDateTime


def win_cpus():
    from ctypes import wintypes
    count = _win_function('kernel32', 'GetActiveProcessorCount', wintypes.DWORD, [wintypes.WORD])(0xFFFF)
    if count <= 0:
        raise OSError('GetActiveProcessorCount failed')
    return int(count)


def win_cpu():
    """(idle, kernel + user) in 100 ns ticks; kernel time already includes idle time."""
    import ctypes
    from ctypes import wintypes
    pointer = ctypes.POINTER(wintypes.FILETIME)
    function = _win_function('kernel32', 'GetSystemTimes', wintypes.BOOL, [pointer, pointer, pointer])
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not function(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise OSError('GetSystemTimes failed')
    return _filetime_int(idle), _filetime_int(kernel) + _filetime_int(user)


def win_status():
    """RAM and commit from GlobalMemoryStatusEx (the reader of run_admission)."""
    status = run_admission._windows_status()  # noqa: SLF001 - same package, one declaration of the structure
    if status is None:
        raise OSError('GlobalMemoryStatusEx failed')
    return {'free_ram_gb': status.ullAvailPhys / GB, 'total_ram_gb': status.ullTotalPhys / GB,
            'commit_gb': (status.ullTotalPageFile - status.ullAvailPageFile) / GB,
            'commit_limit_gb': status.ullTotalPageFile / GB}


def win_pagefile():
    """Page file in use, summed over every page file; the callback ignores the file names."""
    import ctypes
    from ctypes import wintypes
    _, _, page_file_info, callback_type = _win_types()
    used_pages = []

    def visit(_context, info, _filename):
        try:
            used_pages.append(ctypes.cast(info, ctypes.POINTER(page_file_info)).contents.TotalInUse)
        except Exception:  # noqa: BLE001 - an exception must not cross the C boundary
            return False
        return True

    callback = callback_type(visit)  # kept in a local so it lives during the call
    function = _win_function('kernel32', 'K32EnumPageFilesW', wintypes.BOOL, [callback_type, ctypes.c_void_p])
    if not function(callback, None):
        raise OSError('EnumPageFilesW failed')
    return {'swap_used_gb': sum(used_pages) * PAGE_BYTES / GB}


def win_system_pages():
    """Cumulative pages read from and written to disk (SystemPerformanceInformation, 32-bit counters)."""
    import ctypes
    from ctypes import wintypes
    query = _win_function('ntdll', 'NtQuerySystemInformation', ctypes.c_long,
                          [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)])
    buffer = ctypes.create_string_buffer(1024)
    length = wintypes.ULONG(0)
    if query(2, buffer, len(buffer), ctypes.byref(length)) < 0 or length.value < 112:
        raise OSError('NtQuerySystemInformation(2) failed')
    page_reads = struct.unpack_from('<I', buffer, 80)[0]      # PageReadCount
    dirty_writes = struct.unpack_from('<I', buffer, 96)[0]    # DirtyPagesWriteCount
    mapped_writes = struct.unpack_from('<I', buffer, 104)[0]  # MappedPagesWriteCount
    return {'pages_in': page_reads, 'pages_out': (dirty_writes + mapped_writes) % UINT32}


def win_disks():
    """{disk0: (busy, span, queue)} for each physical disk: DeviceIoControl(IOCTL_DISK_PERFORMANCE), access 0.

    busy = ReadTime + WriteTime (time requests took, perfmon's "% Disk Time": it can pass 100 % with a queue, so it is
    clamped). IdleTime is not used: it is only updated when a request arrives, so its difference is noisy and can go
    backwards (measured here).
    """
    import ctypes
    from ctypes import wintypes
    disk_performance = _win_types()[0]
    create = _win_function('kernel32', 'CreateFileW', ctypes.c_void_p,
                           [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                            wintypes.DWORD, ctypes.c_void_p])
    control = _win_function('kernel32', 'DeviceIoControl', wintypes.BOOL,
                            [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p])
    close = _win_function('kernel32', 'CloseHandle', wintypes.BOOL, [ctypes.c_void_p])
    invalid = ctypes.c_void_p(-1).value
    found, missing = {}, 0
    for number in range(MAX_DISKS):
        handle = create(r'\\.\PhysicalDrive%d' % number, 0, 3, None, 3, 0, None)  # access 0, share read+write, OPEN_EXISTING
        if handle in (None, invalid):
            missing += 1
            if missing >= MAX_DISK_GAP:
                break
            continue
        missing = 0
        try:
            performance, returned = disk_performance(), wintypes.DWORD(0)
            if control(handle, 0x70020, None, 0, ctypes.byref(performance), ctypes.sizeof(performance),
                       ctypes.byref(returned), None):  # IOCTL_DISK_PERFORMANCE
                found['disk%d' % number] = (performance.ReadTime + performance.WriteTime, performance.QueryTime,
                                            int(performance.QueueDepth))
        finally:
            close(handle)
    if not found:
        raise OSError('no disk could be read')
    return found


_process_buffer_size = [1 << 20]


def win_procs():
    """Snapshot of every process from one NtQuerySystemInformation(SystemProcessInformation) call: no process handle is
    opened, so protected processes are read too. Only the image NAME is taken from each entry."""
    import ctypes
    from ctypes import wintypes
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise OSError('64-bit Python is required')
    system_process = _win_types()[1]
    query = _win_function('ntdll', 'NtQuerySystemInformation', ctypes.c_long,
                          [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)])
    size = _process_buffer_size[0]
    for _ in range(5):
        buffer = ctypes.create_string_buffer(size)
        length = wintypes.ULONG(0)
        status = query(5, buffer, size, ctypes.byref(length))
        if status in (-1073741820, -1073741789):  # STATUS_INFO_LENGTH_MISMATCH, STATUS_BUFFER_TOO_SMALL
            size = max(size * 2, length.value + (1 << 16))  # processes may start between the two calls
            continue
        break
    if status < 0:
        raise OSError('NtQuerySystemInformation(5) failed')
    _process_buffer_size[0] = max(_process_buffer_size[0], length.value + (1 << 16))
    raw, base, used = buffer.raw, ctypes.addressof(buffer), min(length.value, size)
    procs, offset = {}, 0
    while offset + ctypes.sizeof(system_process) <= used:
        entry = system_process.from_buffer(buffer, offset)
        pid = entry.UniqueProcessId or 0
        if pid:  # pid 0 is the idle process: its time is every idle CPU, not a program
            start = entry.ImageNameBuffer - base if entry.ImageNameBuffer else -1
            if 0 <= start and start + entry.ImageNameLength <= used:
                name = file_name(raw[start:start + entry.ImageNameLength].decode('utf-16-le', 'replace'))
            else:
                name = '?'
            procs[pid] = Proc(name, (entry.CreateTime - WIN_EPOCH_FILETIME) / FILETIME_PER_S,
                              (entry.UserTime + entry.KernelTime) / FILETIME_PER_S,
                              entry.PrivatePageCount / GB)  # private bytes: still counted when paged out
        if not entry.NextEntryOffset:
            break
        offset += entry.NextEntryOffset
    return {'now': time.time(), 'procs': procs}


# ---------------------------------------------------------------------------------------------- Linux readers

def _read_text(path, limit=1 << 20):
    with open(path, encoding='utf-8', errors='replace') as handle:
        return handle.read(limit)


def linux_cpu():
    return parse_stat_cpu(_read_text('/proc/stat', 1 << 16))


def linux_cpus():
    count = os.cpu_count()
    if not count:
        raise OSError('cpu count unknown')
    return count


def linux_meminfo():
    text = _read_text('/proc/meminfo', 1 << 16)
    values = {name: run_admission.parse_meminfo(text, field) for name, field in (
        ('free_ram_gb', 'MemAvailable'), ('total_ram_gb', 'MemTotal'), ('commit_gb', 'Committed_AS'),
        ('commit_limit_gb', 'CommitLimit'))}
    swap_total = run_admission.parse_meminfo(text, 'SwapTotal')
    swap_free = run_admission.parse_meminfo(text, 'SwapFree')
    if swap_total is not None and swap_free is not None:
        values['swap_used_gb'] = max(0.0, swap_total - swap_free)
    return {key: value for key, value in values.items() if value is not None}


def linux_vmstat():
    return parse_vmstat(_read_text('/proc/vmstat', 1 << 18))


def linux_disks():
    whole = {name for name in os.listdir('/sys/block') if not name.startswith(('loop', 'ram', 'zram'))}
    return parse_diskstats(_read_text('/proc/diskstats', 1 << 18), whole, time.monotonic() * 1000.0)


def linux_procs():
    hertz = os.sysconf('SC_CLK_TCK')
    page = os.sysconf('SC_PAGE_SIZE')
    now = float(_read_text('/proc/uptime', 256).split()[0])
    procs = {}
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            name, cpu_ticks, start_ticks, rss_pages = parse_proc_stat_line(_read_text('/proc/%s/stat' % entry, 4096))
        except (OSError, ValueError, IndexError):  # exited meanwhile, not readable, or malformed: skip this one
            continue
        procs[int(entry)] = Proc(clean_name(name), start_ticks / hertz, cpu_ticks / hertz, rss_pages * page / GB)
    return {'now': now, 'procs': procs}


# ---------------------------------------------------------------------------------------------- macOS readers

def _mac_run(args):
    import subprocess
    done = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S,
                          env=dict(os.environ, LC_ALL='C'), check=True)
    return done.stdout


def mac_cpus():
    return int(_mac_run(['sysctl', '-n', 'hw.logicalcpu']).split()[0])


def mac_vm():
    return parse_vm_stat(_mac_run(['vm_stat']))


def mac_sysctl():
    lines = _mac_run(['sysctl', '-n', 'hw.memsize', 'vm.swapusage']).splitlines()
    return {'total_ram_gb': int(lines[0]) / GB, 'swap_used_gb': parse_swapusage(lines[1])}


def mac_procs():
    return {'now': time.time(), 'procs': parse_ps(_mac_run(['ps', '-axo', 'pid=,rss=,cputime=,lstart=,comm=']))}


# ---------------------------------------------------------------------------------------------- the sample

def _backend():
    """The readers of this system (None when unsupported), plus the wrap size of its page counters."""
    if os.name == 'nt':
        return {'cpus': win_cpus, 'cpu': win_cpu, 'memory': (win_status, win_pagefile, win_system_pages),
                'disks': win_disks, 'procs': win_procs, 'wrap': UINT32}
    if sys.platform.startswith('linux'):
        return {'cpus': linux_cpus, 'cpu': linux_cpu, 'memory': (linux_meminfo, linux_vmstat),
                'disks': linux_disks, 'procs': linux_procs, 'wrap': None}
    if sys.platform == 'darwin':
        return {'cpus': mac_cpus, 'cpu': None, 'memory': (mac_vm, mac_sysctl), 'disks': None, 'procs': mac_procs,
                'wrap': None}
    return None


def _read(errors, name, reader):
    """Run one reading: its result, or None plus a short `name:ExceptionName` entry (never a message: it may hold a path)."""
    if reader is None:
        return None
    try:
        return reader()
    except Exception as exc:  # noqa: BLE001 - one failed reading must not lose the others
        errors.append('%s:%s' % (name, type(exc).__name__))
        return None


def _round(value, digits=2):
    return None if value is None else round(value, digits)


def _empty_row(errors):
    row = dict.fromkeys(ROW_KEYS)
    row['errors'] = errors
    row['ts'] = datetime.datetime.now().astimezone().isoformat(timespec='seconds')
    return row


def _sample(previous):
    errors = []
    row = _empty_row(errors)
    backend = _backend()
    mono = time.monotonic()
    if backend is None:
        errors.append('platform:unsupported')
        return row, None
    last = previous if isinstance(previous, dict) and previous.get('platform') == sys.platform else {}
    before = last.get('mono')
    gap = mono - before if isinstance(before, float) and mono > before else None
    row['gap_s'] = _round(gap)

    cpus = _read(errors, 'cpus', backend['cpus'])
    cpu = _read(errors, 'cpu', backend['cpu'])
    memory = {}
    for reader in backend['memory']:
        memory.update(_read(errors, reader.__name__, reader) or {})
    disks = _read(errors, 'disks', backend['disks'])
    snapshot = _read(errors, 'procs', backend['procs'])
    procs = snapshot['procs'] if snapshot else None
    cores = process_cores(last.get('snapshot'), snapshot, gap) if procs is not None else None

    row['cpus'] = cpus
    if backend['cpu'] is not None and (cpus or 0) <= MAX_GROUP_CPUS:
        row['cpu_pct'] = busy_pct(last.get('cpu'), cpu)  # a failed reading stays null: no fallback hides it
    elif cores is not None and cpus:  # no whole-machine counter (macOS, more than 64 CPUs): the programs seen
        row['cpu_pct'] = round(min(100.0, 100.0 * sum(cores.values()) / cpus), 1)
    for key in ('free_ram_gb', 'total_ram_gb', 'commit_gb', 'commit_limit_gb', 'swap_used_gb'):
        row[key] = _round(memory.get(key))
    for key, field in (('pages_in_s', 'pages_in'), ('pages_out_s', 'pages_out')):
        row[key] = _round(rate((last.get('pages') or {}).get(field), memory.get(field), gap, backend['wrap']))
    if disks is not None:
        old_disks = last.get('disks') or {}
        row['disks'] = [{'disk': name, 'busy_pct': disk_busy_pct(old_disks[name], values) if name in old_disks else None,
                         'queue': values[2]} for name, values in sorted(disks.items())]
    if procs is not None:
        row['processes'] = len(procs)
        row['top_ram'] = top_ram(procs)
        if cores is not None:
            row['top_cpu'] = top_cpu(procs, cores)
            row['top_process'] = top_process(procs, cores)
    state = {'platform': sys.platform, 'mono': mono, 'cpu': cpu, 'snapshot': snapshot, 'disks': disks,
             'pages': {key: memory[key] for key in ('pages_in', 'pages_out') if key in memory}}
    return row, state


def sample(previous=None):
    """One reading of the machine: `(row, state)`. Never raises an Exception; see the module docstring."""
    try:
        return _sample(previous)
    except Exception as exc:  # noqa: BLE001 - last resort: a row of nulls, and the next call starts from scratch
        return _empty_row(['sample:%s' % type(exc).__name__]), None
