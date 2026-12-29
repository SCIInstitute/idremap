# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""What to say, and how much of it."""
import sys

level = 0                # -1 with --quiet, 1 with --verbose. Set once, by main()


def plural(count, one, many=None):
    """"1 host", "2 hosts", "1,000 entries"."""
    return f"{count:,} {one if count == 1 else many or one + 's'}"


def visible(text):
    """Without anything that could control the terminal: names of files and programs are chosen by their users."""
    if text.replace("\n", "").isprintable():
        return text
    return "".join(c if c == "\n" or c.isprintable() else _escaped(ord(c)) for c in text)


def one_line(text):
    return visible(text).replace("\n", "\\n")


def _escaped(number):
    if 0xdc80 <= number <= 0xdcff:           # how Python keeps a byte that isn't UTF-8
        number -= 0xdc00
    return f"\\x{number:02x}" if number < 0x100 else f"\\u{number:04x}" if number < 0x10000 else f"\\U{number:08x}"


class Visible:
    """An output stream that shows everything like that."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        self.stream.write(visible(text))
        return len(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def progress(text):
    if level >= 0:
        print(text, file=sys.stderr)


def detail(text):
    if level > 0:
        print(text, file=sys.stderr)
