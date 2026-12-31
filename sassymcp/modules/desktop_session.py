# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Reports which desktop the GUI tools act on. See sassymcp._desktop."""
from typing import Any

from sassymcp import _desktop


def register(server):
    @server.tool()
    def sassy_desktop_status() -> dict[str, Any]:
        """Say whether GUI tools use the user's own desktop or a separate one."""
        return _desktop.status()
