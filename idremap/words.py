# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""What to say, and how much of it."""
import sys

level = 0                # -1 with --quiet, 1 with --verbose. Set once, by main()


def plural(count, one, many=None):
    """"1 host", "2 hosts", "1,000 entries"."""
    return f"{count:,} {one if count == 1 else many or one + 's'}"


def progress(text):
    if level >= 0:
        print(text, file=sys.stderr)


def detail(text):
    if level > 0:
        print(text, file=sys.stderr)
