"""Explicit diagnostic: pytest tests/tk_startup_probe.py --capture=fd -q.

Not part of default discovery: use --capture=sys or -s for the control run.
No player, services, threads, images, or timers are involved.
"""
import gc
import tkinter as tk

import pytest


@pytest.mark.parametrize('cycle', range(40))
def test_repeated_root_startup(cycle):
    root = tk.Tk()
    try:
        root.withdraw()
    finally:
        root.destroy()
        del root
        gc.collect()
