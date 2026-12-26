# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Family office portal: private estate view behind Authentik forward auth."""

from app.logging_setup import configure_logging

__version__ = "0.1.0"

# Here, so the web app and every command write one format, and so that
# reloading a module in a test does not replace a log capture.
configure_logging()
