"""Run a proof script as __main__ with time.sleep and asyncio.sleep scaled, so real-time pacing takes test time.

  python3 scaled_run.py <scale> <script> [args...]
"""
import asyncio
import runpy
import sys
import time

scale, script = float(sys.argv[1]), sys.argv[2]
_sleep, _asleep = time.sleep, asyncio.sleep
time.sleep = lambda seconds: _sleep(seconds * scale)


async def _scaled(delay, result=None):
    return await _asleep(delay * scale, result)


asyncio.sleep = _scaled
sys.argv = [script, *sys.argv[3:]]
runpy.run_path(script, run_name="__main__")
