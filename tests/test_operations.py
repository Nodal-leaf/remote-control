import asyncio
import sys
import unittest

from rc_dashboard.operations import OUTPUT_LIMIT, execute


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_collects_output_and_exit_status(self):
        chunks = []
        code, output = await execute(
            [sys.executable, "-c", "import sys; print('hello'); sys.exit(3)"],
            output=lambda text, truncated: chunks.append((text, truncated)),
        )
        self.assertEqual(code, 3)
        self.assertEqual(output, "hello")
        self.assertEqual(chunks[-1], ("hello\n", False))

    async def test_output_is_bounded(self):
        code, output = await execute([sys.executable, "-c", f"print('x' * {OUTPUT_LIMIT * 2}, end='!')"])
        self.assertEqual(code, 0)
        self.assertEqual(len(output), OUTPUT_LIMIT)
        self.assertTrue(output.endswith("!"))

    async def test_times_out_and_reaps_command(self):
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(execute([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.1), 1)


class PowerOffTests(unittest.IsolatedAsyncioTestCase):
    async def test_submits_only_fixed_poweroff_command_once(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from rc_dashboard.operations import Operations

        operations = Operations(SimpleNamespace())
        with patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, ""))) as command:
            self.assertEqual(await operations.poweroff(), (True, "", 200))
            self.assertEqual((await operations.poweroff())[2], 409)
        command.assert_awaited_once_with(
            ["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "--no-block", "poweroff"], timeout=8,
        )
