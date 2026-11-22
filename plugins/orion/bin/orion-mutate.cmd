@echo off
rem orion-mutate: mutation testing of the changed Python lines. Implementation: hooks\orion_mutate.py.
python -I "%~dp0..\hooks\orion_mutate.py" %*
