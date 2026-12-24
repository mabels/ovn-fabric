from __future__ import annotations

import argparse
import unittest
from unittest import mock

from .. import __main__ as main
from .. import generated as g


class VersionFormatTest(unittest.IsolatedAsyncioTestCase):
    async def _print(self, res: g.VersionRes) -> str:
        out: list[str] = []
        with (
            mock.patch.object(main, "_ask", new=mock.AsyncMock(return_value=res)),
            mock.patch("builtins.print", side_effect=lambda text: out.append(text)),
        ):
            self.assertEqual(await main._version(argparse.Namespace(address="x")), 0)
        return out[0]

    async def test_a_source_checkout_still_says_so(self) -> None:
        text = await self._print(g.VersionRes(kind="VersionRes", runtime="0.0.0", protocol=1))
        self.assertEqual(text, "runtime 0.0.0 (protocol 1, from a source checkout)")

    async def test_a_pex_shows_release_as_runtime_and_commit(self) -> None:
        text = await self._print(
            g.VersionRes(
                kind="VersionRes",
                runtime="0.5.0",
                protocol=1,
                hash="sha256:abc",
                commit="deadbeef" * 5,
                dirty=False,
            )
        )
        self.assertEqual(
            text,
            "runtime 0.5.0 (protocol 1, commit " + "deadbeef" * 5 + ", sha256:abc)",
        )

    async def test_a_dirty_pex_says_dirty(self) -> None:
        text = await self._print(
            g.VersionRes(
                kind="VersionRes",
                runtime="0.1.0",
                protocol=1,
                hash="sha256:abc",
                commit="abc123",
                dirty=True,
            )
        )
        self.assertIn("commit abc123+dirty", text)


if __name__ == "__main__":
    unittest.main()
