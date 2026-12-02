#!/usr/bin/python3 -I
"""Launcher used by xosting-alert.service: python3 -I ignores PYTHONPATH and the working
directory, so put this directory on the path explicitly."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from xosting_alert.main import main  # noqa: E402

sys.exit(main())
