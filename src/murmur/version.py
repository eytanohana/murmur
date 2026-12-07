"""The running murmur version: the app bundle's Info.plist, else the installed package."""

from __future__ import annotations

import plistlib
from importlib import metadata

from .frozen import bundle_path


def app_version() -> str:
    app = bundle_path()
    if app is not None:
        try:
            with open(app / "Contents" / "Info.plist", "rb") as f:
                return str(plistlib.load(f)["CFBundleShortVersionString"])
        except (OSError, KeyError, plistlib.InvalidFileException):
            pass
    try:
        return metadata.version("murmur-dictation")
    except metadata.PackageNotFoundError:
        return "unknown"
