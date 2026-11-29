@echo off
rem orion-run: run one heavy command at a time on this machine, at low priority, with its process tree cleaned up. Implementation: hooks\orion_run.py.
python -I "%~dp0..\hooks\orion_run.py" %*
