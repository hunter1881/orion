"""orion-run memory telemetry, measure only: `peak_ram_gb` (the job's peak memory) and `commit_free_gb` (system commit
headroom when the run starts). Probe with real processes (Windows only): what the peak counts.

The bounds are wide on purpose: each Python process adds some 10 MB of its own to the job.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))
import orion_run  # noqa: E402

PYTHON = getattr(sys, '_base_executable', sys.executable)
RUN = str(HOOKS / 'orion_run.py')
windows_only = pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object and commit accounting')
MB = 1024 ** 2
GB = 1024 ** 3

# writes one byte in every page, so the memory is really used
TOUCH = 'import sys\nn=int(sys.argv[1])\nb=bytearray(n)\nb[::4096]=b"x"*len(range(0,n,4096))'
# commits pages and never reads or writes them (physical memory is not used until a page is accessed)
COMMIT_ONLY = ('import ctypes,sys\nfrom ctypes import wintypes\n'
               'k=ctypes.WinDLL("kernel32")\nk.VirtualAlloc.restype=ctypes.c_void_p\n'
               'k.VirtualAlloc.argtypes=[ctypes.c_void_p,ctypes.c_size_t,wintypes.DWORD,wintypes.DWORD]\n'
               'sys.exit(0 if k.VirtualAlloc(None,int(sys.argv[1]),0x3000,0x04) else 3)')
# the parent starts one grandchild, which ends before the parent does
ONE_CHILD = ('import subprocess,sys\n'
             'sys.exit(subprocess.run([sys.executable,"-c",sys.argv[1],sys.argv[2]]).returncode)')
# two grandchildren hold their memory at the same time
TWO_AT_ONCE = ('import subprocess,sys\n'
               'code=sys.argv[1]+"\\nprint(1,flush=True)\\nsys.stdin.read()"\n'
               'kids=[subprocess.Popen([sys.executable,"-c",code,sys.argv[2]],stdin=subprocess.PIPE,'
               'stdout=subprocess.PIPE) for _ in range(2)]\n'
               'ok=all(k.stdout.readline().strip()==b"1" for k in kids)\n'
               'for k in kids: k.communicate()\n'
               'sys.exit(0 if ok else 3)')


def peak_of(*command):
    usage = {}
    assert orion_run.run_command([PYTHON, '-c', *command], usage=usage) == 0
    return usage['peak_ram_gb'] * GB / MB


# ------------------------------------------------------------------------------------------------ probe (AC-5)

@windows_only
def test_probe_an_exited_grandchild_that_touched_200_mb_is_in_the_peak():
    idle = peak_of(ONE_CHILD, TOUCH, '0')
    used = peak_of(ONE_CHILD, TOUCH, str(200 * MB))
    print(f'idle tree {idle:.1f} MB, touched 200 MB in an exited grandchild {used:.1f} MB')
    assert idle < 100
    assert 200 <= used < 300


@windows_only
def test_probe_the_peak_is_the_whole_job_not_its_largest_process():
    together = peak_of(TWO_AT_ONCE, TOUCH, str(100 * MB))
    print(f'two grandchildren of 100 MB at once {together:.1f} MB')
    assert 200 <= together < 300  # the largest single process is near 110 MB


@windows_only
def test_probe_memory_committed_and_never_touched_is_counted():
    committed = peak_of(ONE_CHILD, COMMIT_ONLY, str(200 * MB))
    print(f'committed 200 MB, never touched {committed:.1f} MB')
    assert 200 <= committed < 300  # the peak is commit, not memory in use: it can be above the real RAM use


# ------------------------------------------------------------------------------------------------ peak_ram_gb

def fake_kernel32(monkeypatch, query):
    """orion_mutate's kernel32 with only the extended-limit query (class 9) replaced."""
    import orion_mutate as om
    real = om._kernel32

    class Proxy:
        def __getattr__(self, name):
            return getattr(real, name)

        def QueryInformationJobObject(self, job, kind, info, size, returned):  # noqa: N802 - Win32 name
            if kind == om.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS:
                return query(info)
            return real.QueryInformationJobObject(job, kind, info, size, returned)

    monkeypatch.setattr(om, '_kernel32', Proxy())
    return om


@windows_only
@pytest.mark.parametrize('query', [lambda info: 0, lambda info: 1, lambda info: 1 / 0],
                         ids=['call fails', 'zero peak', 'call raises'])
def test_an_unreadable_peak_is_none(monkeypatch, query):
    om = fake_kernel32(monkeypatch, query)
    assert om.job_peak_memory_bytes(123) is None
    assert om.job_peak_memory_bytes(None) is None


@windows_only
def test_a_closed_job_handle_gives_none():
    import orion_mutate as om
    job = om._kernel32.CreateJobObjectW(None, None)
    om.close_job(job)
    assert om.job_peak_memory_bytes(job) is None


@windows_only
def test_a_failed_peak_read_keeps_the_exit_code_and_ends_the_tree(monkeypatch, tmp_path):
    import ctypes
    fake_kernel32(monkeypatch, lambda info: 1 / 0)
    pid_file = tmp_path / 'pid'
    leave_one = ('import subprocess,sys,pathlib\n'
                 'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"])\n'
                 'pathlib.Path(sys.argv[1]).write_text(str(p.pid))\nimport os;os._exit(5)')
    usage = {}
    assert orion_run.run_command([PYTHON, '-c', leave_one, str(pid_file)], usage=usage) == 5
    assert usage['peak_ram_gb'] is None and usage['cpu_s'] is not None
    kernel32 = ctypes.WinDLL('kernel32')
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x00100000, False, int(pid_file.read_text()))  # SYNCHRONIZE
    if handle:  # no handle: the process is already gone
        try:
            assert kernel32.WaitForSingleObject(handle, 5000) == 0, 'the grandchild outlived the run'
        finally:
            kernel32.CloseHandle(handle)


# ------------------------------------------------------------------------------------------------ commit_free_gb

@windows_only
def test_commit_free_drops_by_what_is_committed():
    """Checks the structure layout against the real system: 1 GB committed (no RAM used) is 1 GB less headroom."""
    import ctypes
    kernel32 = ctypes.WinDLL('kernel32')
    kernel32.VirtualAlloc.restype = ctypes.c_void_p
    kernel32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
    kernel32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
    before = orion_run.read_commit_free_gb()
    block = kernel32.VirtualAlloc(None, GB, 0x3000, 0x04)
    if not block:
        pytest.skip('less than 1 GB of commit headroom on this machine')
    try:
        after = orion_run.read_commit_free_gb()
    finally:
        kernel32.VirtualFree(block, 0, 0x8000)
    print(f'commit_free_gb before {before:.3f}, after committing 1 GB {after:.3f}')
    assert 0.5 <= before - after <= 1.5


def fake_psapi(monkeypatch, result=1, **values):
    import ctypes

    def get_performance_info(pointer, size):
        info = pointer._obj
        assert size == info.cb == ctypes.sizeof(info)
        for name, value in values.items():
            setattr(info, name, value)
        return result

    monkeypatch.setattr(ctypes, 'WinDLL', lambda *a, **k: SimpleNamespace(GetPerformanceInfo=get_performance_info))


@windows_only
@pytest.mark.parametrize('values, expected', [
    ({'CommitLimit': 3 * 262144, 'CommitTotal': 262144, 'PageSize': 4096}, 2.0),
    ({'CommitLimit': 262144, 'CommitTotal': 262144, 'PageSize': 4096}, 0.0),
    ({'CommitLimit': 100, 'CommitTotal': 101, 'PageSize': 4096}, None),
    ({'CommitLimit': 0, 'CommitTotal': 0, 'PageSize': 4096}, None),
    ({'CommitLimit': 100, 'CommitTotal': 1, 'PageSize': 0}, None),
    ({'result': 0, 'CommitLimit': 100, 'CommitTotal': 1, 'PageSize': 4096}, None),
], ids=['pages to GB', 'no headroom', 'negative', 'no limit', 'no page size', 'call fails'])
def test_commit_free_from_the_system_values(monkeypatch, values, expected):
    fake_psapi(monkeypatch, **values)
    assert orion_run.read_commit_free_gb() == expected


@windows_only
def test_commit_free_is_none_when_psapi_cannot_be_used(monkeypatch):
    import ctypes

    def missing(*args, **kwargs):
        raise OSError('no psapi')

    monkeypatch.setattr(ctypes, 'WinDLL', missing)
    assert orion_run.read_commit_free_gb() is None


def test_commit_free_is_none_outside_windows(monkeypatch):
    monkeypatch.setattr(orion_run, 'os', SimpleNamespace(name='posix'))
    assert orion_run.read_commit_free_gb() is None


def test_commit_free_is_read_once_before_the_command_starts(monkeypatch, tmp_path):
    marker = tmp_path / 'started'
    seen = []
    monkeypatch.setattr(orion_run, 'read_commit_free_gb', lambda: seen.append(marker.exists()) or 1.5)
    usage = {}
    touch = 'import pathlib,sys;pathlib.Path(sys.argv[1]).touch()'
    assert orion_run.run_command([PYTHON, '-c', touch, str(marker)], usage=usage) == 0
    assert seen == [False] and marker.exists() and usage['commit_free_gb'] == 1.5


def test_an_interrupted_run_has_commit_free_and_no_peak(monkeypatch):
    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, 'wait', interrupted)
    usage = {}
    with pytest.raises(KeyboardInterrupt):
        orion_run.run_command([PYTHON, '-c', 'pass'], usage=usage)
    assert 'commit_free_gb' in usage and 'peak_ram_gb' not in usage


# ------------------------------------------------------------------------------------------------ telemetry rows

def run_cli(home, options, command, mode='serial'):
    (home / '.claude').mkdir(parents=True, exist_ok=True)
    (home / '.claude' / 'orion.json').write_text(json.dumps({'heavy_run_mode': mode}), encoding='utf-8')
    env = dict(os.environ, ORION_RUN_HOME=str(home))
    env.pop('CLAUDE_PROJECT_DIR', None)
    subprocess.run([PYTHON, '-I', RUN, *options, '--', *command], env=env, capture_output=True, timeout=60,
                   cwd=str(home))
    lines = (home / '.claude' / 'state' / 'orion-run.jsonl').read_text(encoding='utf-8').splitlines()
    return json.loads(lines[-1])


@pytest.mark.parametrize('mode, options', [('serial', []), ('slots', ['--cpu', '1']), ('slots', ['--exclusive'])],
                         ids=['serial', 'shared', 'exclusive'])
def test_every_launch_path_writes_both_fields(tmp_path, mode, options):
    row = run_cli(tmp_path, options, [PYTHON, '-c', 'pass'], mode)
    assert row['mode'] == mode and row['exit'] == 0
    for name in ('peak_ram_gb', 'commit_free_gb'):
        value = row[name]
        if os.name == 'nt':
            assert value is not None and value > 0 and value == round(value, 3), row
        else:
            assert value is None, row


def test_a_command_not_found_row_has_null_memory_fields(tmp_path):
    row = run_cli(tmp_path, [], ['orion-no-such-command-xyz'])
    assert row['exit'] == orion_run.EXIT_NOT_FOUND
    assert row['peak_ram_gb'] is None and row['commit_free_gb'] is None
