@echo off
rem orion-mutate: mutation testing of the changed lines (Python, C#, JavaScript/TypeScript). Implementation: hooks\orion_mutate.py.
python -I "%~dp0..\hooks\orion_mutate.py" %*
