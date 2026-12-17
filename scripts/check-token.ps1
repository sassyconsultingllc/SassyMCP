# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
# Check if SASSYMCP_AUTH_TOKEN is set at User scope
if ([Environment]::GetEnvironmentVariable("SASSYMCP_AUTH_TOKEN", "User")) {
    exit 0
} else {
    exit 1
}
