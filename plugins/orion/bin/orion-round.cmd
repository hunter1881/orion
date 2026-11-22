@echo off
rem orion-round: set the judgment fields of a rounds-log row. Implementation: hooks\orion_round.py.
python -I "%~dp0..\hooks\orion_round.py" %*
