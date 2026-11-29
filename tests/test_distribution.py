"""Whitelist wheel checks; no private repository or native build dependency."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from coursecompiler_zhiyun_collector import __version__

ROOT = Path(__file__).resolve().parents[1]


class DistributionTests(unittest.TestCase):
    def test_wheel_contains_only_collector_and_distribution_metadata(self):
        spec = importlib.util.spec_from_file_location("build_collector", ROOT / "scripts/build_collector.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        with tempfile.TemporaryDirectory() as temporary:
            wheel = builder.build(Path(temporary))
            with zipfile.ZipFile(wheel) as archive:
                names = archive.namelist()
                allowed = {"coursecompiler_zhiyun_collector/" + name for name in builder.ALLOW}
                allowed |= {"coursecompiler_zhiyun_collector/zhiyun_exporter.user.js", "coursecompiler_zhiyun_collector/LICENSE"}
                info = f"coursecompiler_zhiyun_collector-{__version__}.dist-info/"
                self.assertEqual(set(names), allowed | {info + name for name in ["METADATA", "WHEEL", "entry_points.txt", "collector-manifest.json", "RECORD"]})
                metadata = archive.read(info + "METADATA").decode()
                self.assertIn("Name: coursecompiler-zhiyun-collector", metadata)
                self.assertIn("Version: 0.3.0.dev3", metadata)
                self.assertEqual(archive.read(info + "entry_points.txt"), b"[console_scripts]\ncoursecompiler-zhiyun-collector = coursecompiler_zhiyun_collector.__main__:main\n")
                self.assertIn("License: LicenseRef-Proprietary", metadata)
                self.assertNotIn("License: MIT", metadata)
                self.assertIn(b"All rights reserved", archive.read("coursecompiler_zhiyun_collector/LICENSE"))
                self.assertIn(b"Copyright (c) 2026 8eoyw", archive.read("coursecompiler_zhiyun_collector/THIRD_PARTY_NOTICES.txt"))
                manifest = json.loads(archive.read(info + "collector-manifest.json"))
                self.assertEqual(set(manifest["files"]), allowed | {info + name for name in ["METADATA", "WHEEL", "entry_points.txt"]})
