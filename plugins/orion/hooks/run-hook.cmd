: << 'CMDBLOCK'
@echo off
REM Orion hook launcher, a cmd/sh polyglot: run-hook.cmd <name>.py   (the hook script, in this folder)
REM Finds a working Python 3.9+ (python, then python3) and runs the hook with -I, stdin passed through.
REM The hook is passed by NAME, relative to this folder (hooks.json does `cd` here first): a full path in the argument
REM breaks cmd quoting when the plugin folder has a space or a parenthesis. Anything that is not a plain <name>.py
REM sitting in this folder is refused (message on stderr, exit 0: a hook that cannot run must not break the session).
REM No usable Python: exit 0; for session_start.py only, print one visible line so the gates are not silently off.
REM The interpreter that worked is cached (first existing of CLAUDE_PLUGIN_DATA, LOCALAPPDATA, TEMP): the next calls
REM only check that the file still exists and skip the PATH search and the version probe. A stale cache is re-resolved.
REM session_start.py never trusts the cache: it probes again and rewrites it (or deletes it when no Python is found), so
REM a cached interpreter that exists but is broken lasts until the next session start and is announced there.
REM Windows: cmd.exe runs this part. `where.exe $PATH:` looks only in PATH folders, never in the current folder, and
REM each candidate is probed, because the Microsoft Store `python` stubs exist but do not run.
REM Unix: the shell treats the line above as a here-document that swallows this part, and runs the part below.
setlocal
if /i not "%~x1"==".py" echo run-hook.cmd: the argument must be a plain ^<name^>.py in the hooks folder>&2 & exit /b 0
if not "%~1"=="%~nx1" echo run-hook.cmd: the argument must be a plain ^<name^>.py in the hooks folder>&2 & exit /b 0
if not exist "%~dp0%~1" echo run-hook.cmd: no such hook in the hooks folder: %~1>&2 & exit /b 0
set "PY="
set "CDIR=%CLAUDE_PLUGIN_DATA%"
if not defined CDIR set "CDIR=%LOCALAPPDATA%"
if not defined CDIR set "CDIR=%TEMP%"
set "CFILE=%CDIR%\orion-hooks-python.txt"
if /i not "%~1"=="session_start.py" if exist "%CFILE%" set /p PY=<"%CFILE%"
if defined PY if not exist "%PY%" set "PY="
set "FRESH="
if not defined PY set "FRESH=1"
if not defined PY if defined SystemRoot for %%N in (python python3) do for /f "delims=" %%B in ('"%SystemRoot%\System32\where.exe" $PATH:%%N 2^>nul') do if not defined PY "%%B" -I -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 9) else 1)" >nul 2>&1 && set "PY=%%B"
set "CTMP=%CFILE%.%RANDOM%.tmp"
if defined FRESH if defined PY 2>nul >"%CTMP%" echo %PY%& 2>nul move /y "%CTMP%" "%CFILE%" >nul
if not defined PY if exist "%CFILE%" 2>nul del /q "%CFILE%"
if defined PY "%PY%" -I "%~dp0%~1" & call exit /b %%ERRORLEVEL%%
if /i "%~1"=="session_start.py" echo Orion hooks need Python 3.9 or newer: install it or put python/python3 on PATH; the gates are off.
exit /b 0
CMDBLOCK

# Unix part. The hook is passed by name and must be a plain <name>.py next to this file.
case "$0" in */*|*\\*) dir=${0%[/\\]*} ;; *) dir=. ;; esac
case "$1" in
  ""|*/*|*\\*|.*|*[!A-Za-z0-9_.]*|[!A-Za-z0-9_]*) echo "run-hook.cmd: the argument must be a plain <name>.py in the hooks folder" >&2; exit 0 ;;
  *.py) ;;
  *) echo "run-hook.cmd: the argument must be a plain <name>.py in the hooks folder" >&2; exit 0 ;;
esac
if [ ! -f "$dir/$1" ]; then echo "run-hook.cmd: no such hook in the hooks folder: $1" >&2; exit 0; fi
cdir=${CLAUDE_PLUGIN_DATA:-${XDG_CACHE_HOME:-${HOME:+$HOME/.cache}}}
cfile=
[ -n "$cdir" ] && cfile=$cdir/orion-hooks-python.txt   # no cache folder known: do not cache (never a shared /tmp)
py=
if [ "$1" != session_start.py ] && [ -n "$cfile" ] && [ -f "$cfile" ]; then read -r py < "$cfile"; fi
if [ -n "$py" ] && [ -f "$py" ] && [ -x "$py" ]; then
  "$py" -I "$dir/$1"
  exit $?
fi
for cand in python python3; do
  p=$(command -v "$cand" 2>/dev/null) || continue
  if "$p" -I -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 9) else 1)' >/dev/null 2>&1; then
    if [ -n "$cfile" ]; then
      [ -d "$cdir" ] || mkdir -p "$cdir" 2>/dev/null
      printf '%s\n' "$p" > "$cfile" 2>/dev/null
    fi
    "$p" -I "$dir/$1"
    exit $?
  fi
done
[ -n "$cfile" ] && rm -f "$cfile" 2>/dev/null
case "$1" in
  session_start.py)
    echo "Orion hooks need Python 3.9 or newer: install it or put python/python3 on PATH; the gates are off." ;;
esac
exit 0
