"""app_version: the bundle's Info.plist when frozen, else the installed package."""

from __future__ import annotations

import plistlib
from importlib import metadata

from murmur import version


def make_bundle(tmp_path, short_version: str):
    app = tmp_path / "murmur.app"
    (app / "Contents").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": short_version})
    )
    return app


def test_reads_the_version_from_the_bundle_plist(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "bundle_path", lambda: make_bundle(tmp_path, "9.8.7"))
    assert version.app_version() == "9.8.7"


def test_falls_back_to_the_installed_package_outside_a_bundle(monkeypatch):
    monkeypatch.setattr(version, "bundle_path", lambda: None)
    assert version.app_version() == metadata.version("murmur-dictation")


def test_a_bundle_without_a_readable_plist_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "bundle_path", lambda: tmp_path / "missing.app")
    assert version.app_version() == metadata.version("murmur-dictation")
