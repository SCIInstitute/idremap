# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""An Ansible callback plugin: write each host's result to its own JSON file, for fleet.py to read.

Ansible loads this, not idremap. The --tree option did the same, but it goes away in ansible-core 2.23.
"""
import json
import os

from ansible.plugins.callback import CallbackBase

DOCUMENTATION = """
    name: idremap_results
    type: aggregate
    short_description: Save the result of each host for idremap
    description: Writes one JSON file for each host to the directory in the IDREMAP_RESULTS environment variable.
"""


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "aggregate"
    CALLBACK_NAME = "idremap_results"
    CALLBACK_NEEDS_ENABLED = True

    def _save(self, result, **status):
        # The names without an underscore came with ansible-core 2.19.
        host = getattr(result, "host", None) or result._host
        data = result.result if hasattr(result, "result") else result._result
        path = os.path.join(os.environ["IDREMAP_RESULTS"], host.get_name())
        with open(path + ".part", "w") as f:
            json.dump({**data, **status}, f, default=str)
        os.rename(path + ".part", path)          # so that nobody reads half a file

    def v2_runner_on_ok(self, result):
        self._save(result)

    def v2_runner_on_failed(self, result, ignore_errors=False):
        self._save(result, failed=True)

    def v2_runner_on_unreachable(self, result):
        self._save(result, unreachable=True)
