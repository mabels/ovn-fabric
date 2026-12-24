from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import bundle


class BuildInfoTest(unittest.TestCase):
    def _clean_env(self) -> dict[str, str]:
        return {
            k: v
            for k, v in os.environ.items()
            if k not in ("OVN_FABRIC_COMMIT", "OVN_FABRIC_DIRTY", "OVN_FABRIC_VERSION")
        }

    def test_env_is_the_only_source_of_build_info(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                **self._clean_env(),
                "OVN_FABRIC_COMMIT": "deadbeef",
                "OVN_FABRIC_DIRTY": "1",
                "OVN_FABRIC_VERSION": "1.2.3",
            },
            clear=True,
        ):
            self.assertEqual(bundle.build_info(), ("deadbeef", True, "1.2.3"))

    def test_missing_build_env_is_empty(self) -> None:
        with mock.patch.dict(os.environ, {**self._clean_env()}, clear=True):
            self.assertEqual(bundle.build_info(), ("", False, ""))

    def test_generated_build_info_module(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(
                os.environ,
                {
                    **self._clean_env(),
                    "OVN_FABRIC_COMMIT": "abc123",
                    "OVN_FABRIC_DIRTY": "false",
                    "OVN_FABRIC_VERSION": "0.5.0",
                },
                clear=True,
            ),
        ):
            staging = Path(tmp) / "staging"
            bundle._write_build_info(staging)
            text = (staging / "runtime" / "build_info.py").read_text()
            namespace: dict[str, object] = {}
            exec(compile(text, "build_info.py", "exec"), namespace)
            self.assertEqual(namespace["COMMIT"], "abc123")
            self.assertEqual(namespace["DIRTY"], False)
            self.assertEqual(namespace["RELEASE"], "0.5.0")


if __name__ == "__main__":
    unittest.main()
