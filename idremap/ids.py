# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Sets of ids written as text, such as "700, 1000-65533, 65535"."""
import re

HIGHEST = 2**32 - 1


class IdSet:
    def __init__(self, text):
        self.ranges = []
        for part in text.split(",") if text.strip() else []:
            m = re.fullmatch(r"\s*([0-9]+)(?:\s*-\s*([0-9]+))?\s*", part)
            if not m:
                raise ValueError(f"expected ids and ranges like 700, 1000-65533, not {text!r}")
            low = int(m[1])
            high = int(m[2]) if m[2] else low
            if low > high or high > HIGHEST:
                raise ValueError(f"{part.strip()} is not a range of ids")
            self.ranges.append((low, high))

    def __contains__(self, number):
        return any(low <= number <= high for low, high in self.ranges)

    def names(self, number):
        """True if the id is listed by itself, not just somewhere inside a wider range."""
        return (number, number) in self.ranges

    def __str__(self):
        return ", ".join(str(low) if low == high else f"{low}-{high}" for low, high in self.ranges)
