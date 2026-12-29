from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import logging
import tempfile
import unittest
from typing import Any
from unittest import mock

from runtime import generated as rg
from runtime import logconfig
from runtime.peer import Call
from runtime.runtime import Runtime
from runtime.service import Service
from runtime.test_message import IR_SAMPLE

from . import __main__ as cli
from . import generated as g
from .services import abstract_deps, unit
from .services.apply import Apply
from .services.ir import IrStore
from .services.test_apply import HOST, PLAN, Fakes
from .services.test_ir import _put


class FailingUnits(Fakes):
    """Every unit logs a debug line; the second one fails."""

    async def unit(self, call: Call) -> object:
        await call.log("debug", f"$ doing {call.body.unit.name}")
        if call.body.unit.name == PLAN[1]:
            self.fail = PLAN[1]
        return await super().unit(call)


def _run_cli(debug: bool, components: dict[str, int] | None = None) -> str:
    async def run() -> str:
        fakes = FailingUnits()
        runtime = Runtime()
        runtime.register(
            IrStore(tempfile.mkdtemp()).service(),
            Apply(runtime.client, HOST).service(),
            Service(
                name="abstract_deps",
                bodies=abstract_deps.BODIES,
                handlers={"AbstractDepsReq": fakes.deps},
            ),
            Service(name="unit", bodies=unit.BODIES, handlers={"UnitExecReq": fakes.unit}),
        )
        stop = asyncio.Event()
        address = f"mem://cli-{id(runtime)}"
        server = asyncio.create_task(runtime.serve(address, stop))
        await asyncio.sleep(0)
        await cli._ask(address, _put("draft", IR_SAMPLE))
        req = g.IrApplyReq(kind="IrApplyReq", ref="draft", action=g.ApplyAction.create)
        err = io.StringIO()
        handler = logging.StreamHandler(err)
        handler.setFormatter(logging.Formatter("%(levelname)s %(component)s: %(message)s"))
        cli.remote_log.handlers[:] = [handler]
        cli.remote_log.propagate = False
        cli.remote_log.setLevel(logging.DEBUG if debug else logging.INFO)
        logconfig.COMPONENTS.clear()
        logconfig.COMPONENTS.update(components or {})
        with contextlib.redirect_stderr(err):
            await cli._ask(address, req)
        stop.set()
        await server
        return err.getvalue()

    return asyncio.run(run())


class FailedUnitDebugTest(unittest.TestCase):
    def tearDown(self) -> None:
        cli.remote_log.handlers.clear()
        cli.remote_log.setLevel(logging.NOTSET)
        logconfig.COMPONENTS.clear()

    def test_the_debug_of_a_failed_unit_is_shown_and_only_its(self) -> None:
        out = _run_cli(debug=False)
        self.assertIn(f"WARNING cli: --- what the failed unit {PLAN[1]} did ---", out)
        self.assertIn(f"DEBUG unit: $ doing {PLAN[1]}", out)
        self.assertNotIn(f"$ doing {PLAN[0]}", out)  # it succeeded: its debug stays hidden
        # Everything in the one format, the client's own lines as `cli`.
        self.assertIn(f"INFO cli: {PLAN[0]}: done", out)
        self.assertIn(f"WARNING cli: {PLAN[1]}: failed — boom", out)

    def test_a_component_can_have_its_own_level(self) -> None:
        out = _run_cli(debug=False, components={"unit": logging.DEBUG})
        self.assertIn(f"DEBUG unit: $ doing {PLAN[0]}", out)  # live: its level is debug
        self.assertNotIn("--- what the failed unit", out)  # nothing hidden, nothing to show

    def test_with_debug_shown_live_nothing_is_repeated(self) -> None:
        out = _run_cli(debug=True)
        self.assertNotIn("--- what the failed unit", out)
        self.assertEqual(out.count(f"$ doing {PLAN[1]}"), 1)
        self.assertIn(f"$ doing {PLAN[0]}", out)


class ShowTableTest(unittest.TestCase):
    def test_every_kind_the_cli_shows_is_a_message_kind(self) -> None:
        for kind in cli._SHOW:
            with self.subTest(kind=kind):
                part = getattr(g, kind, None) or getattr(rg, kind, None)
                self.assertIsNotNone(part, f"{kind} is no message part")


class IrApplyLastLineTest(unittest.TestCase):
    def _run(self, res: object) -> tuple[int, str, str]:
        async def ask(_address: str, _body: object, on_request: Any = None) -> object:
            if on_request is not None:
                on_request("req-1")
            return res

        args = argparse.Namespace(
            address="x",
            action="run",
            ref="deployed",
            put=None,
            name=None,
            host=None,
            dry_run=False,
            command_timeout=None,
            keep_deployed=False,
            no_cleanup=False,
            detach=False,
            wait_background=False,
            image_jobs=0,
        )
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, "_ask", ask),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = asyncio.run(cli._ir_apply(args))
        return code, out.getvalue(), err.getvalue()

    def test_the_last_line_names_the_request_and_the_ir(self) -> None:
        res = g.IrApplyRes(
            kind="IrApplyRes",
            hash="sha256:abc",
            action=g.ApplyAction.run,
            host="h",
            state=g.IrApplyOutcome.done,
            units=[],
        )
        code, out, _err = self._run(res)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[-1], "req=req-1 ir=sha256:abc")

    def test_without_a_result_it_names_what_was_asked(self) -> None:
        code, out, err = self._run(None)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err.splitlines()[-1], "req=req-1 ir=deployed")


class RouterosCommandTest(unittest.TestCase):
    """`fabric routeros` asks no runtime, so a deployed host does not refuse it."""

    def _run(self, *argv: str, nodes: str = "[]") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with tempfile.NamedTemporaryFile("w", suffix=".json") as ir:
            ir.write(f'{{"kind": "IrCollection", "collection": {nodes}}}')
            ir.flush()
            with (
                mock.patch("sys.argv", ["fabric", "routeros", ir.name, *argv]),
                mock.patch.object(cli, "_refuse_not_deployed", lambda: "not deployed"),
                mock.patch.object(logconfig, "configure"),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                code = cli.main()
        return code, out.getvalue(), err.getvalue()

    def test_the_script_goes_to_stdout(self) -> None:
        code, out, err = self._run()
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("# ovn-fabric RouterOS export"))

    def test_what_cannot_be_mapped_is_a_warning_not_an_error(self) -> None:
        service = (
            '[{"id": "kernel.app.service:s", "kind": "kernel.app.service", '
            '"key": {"name": "s"}, "data": {"host": "host:h", "up": ["true"]}}]'
        )
        code, out, err = self._run(nodes=service)
        self.assertEqual(code, 0)
        warning = "kernel.app.service:s: not mapped yet"
        self.assertIn(f"warning: {warning}", err)
        self.assertIn(f"#   - {warning}", out)

    def test_the_action_picks_the_script(self) -> None:
        for argv, title in (
            ((), "RouterOS export"),
            (("--action", "create"), "RouterOS export"),
            (("--action", "delete"), "RouterOS removal"),
        ):
            code, out, _err = self._run(*argv)
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith(f"# ovn-fabric {title}"), out)

    def test_a_malformed_iface_is_an_error(self) -> None:
        code, out, err = self._run("--iface", "eth0")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("expected FROM=TO", err)


if __name__ == "__main__":
    unittest.main()
