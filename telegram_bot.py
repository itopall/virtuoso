#!/usr/bin/env python3
"""Compatibility entrypoint for the Virtuoso Telegram gateway."""

from virtuoso.gateways.telegram import build_application, main

__all__ = ["build_application", "main"]


if __name__ == "__main__":
    main()
