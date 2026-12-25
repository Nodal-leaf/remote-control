import asyncio
import sys
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import psutil

from rc_dashboard.operations import OUTPUT_LIMIT, Operations, execute, read_battery, read_processes


class TelemetryTests(unittest.TestCase):
    def test_reads_battery_or_reports_unavailable(self):
        with patch("rc_dashboard.operations.psutil.sensors_battery") as sensor:
            for plugged_in in (True, False, None):
                with self.subTest(plugged_in=plugged_in):
                    sensor.return_value = SimpleNamespace(percent=72.5, power_plugged=plugged_in)
                    self.assertEqual(read_battery(), {"percent": 72.5, "plugged_in": plugged_in})
            sensor.return_value = None
            self.assertIsNone(read_battery())
            sensor.side_effect = OSError()
            self.assertIsNone(read_battery())

    def test_ranks_processes_and_samples_cpu_across_matching_identities(self):
        starts = {pid: 1 for pid in range(1, 13)}
        cpu_times = {pid: 15 for pid in starts}

        def process(pid):
            if pid == 13:
                raise psutil.NoSuchProcess(pid)
            if pid == 14:
                raise psutil.AccessDenied(pid)
            return SimpleNamespace(
                oneshot=nullcontext,
                create_time=lambda: starts[pid],
                cpu_times=lambda: SimpleNamespace(user=cpu_times[pid], system=3),
                name=lambda: "process-\udcff" if pid == 12 else f"process-{pid}",
                memory_info=lambda: SimpleNamespace(rss=pid * 1024),
            )

        with (
            patch("rc_dashboard.operations.psutil.pids", return_value=list(range(1, 15))) as pids,
            patch("rc_dashboard.operations.psutil.Process", side_effect=process),
            patch("rc_dashboard.operations.time.monotonic", side_effect=[100, 105]),
        ):
            result, previous = read_processes({})
            self.assertEqual(result["by_cpu"], [])
            self.assertEqual([row["pid"] for row in result["by_ram"]], list(range(12, 2, -1)))
            self.assertEqual(result["by_ram"][0]["name"], "process-?")
            self.assertIsNone(result["by_ram"][0]["cpu_percent"])
            self.assertEqual(len(previous), 12)

            cpu_times[1] += 8
            cpu_times[2] += 1
            starts[12] = 2
            pids.return_value.remove(11)
            result, current = read_processes(previous)

        self.assertEqual(len(result["by_cpu"]), 10)
        self.assertEqual(result["by_cpu"][:2], [
            {"pid": 1, "name": "process-1", "cpu_percent": 160.0, "ram_bytes": 1024},
            {"pid": 2, "name": "process-2", "cpu_percent": 20.0, "ram_bytes": 2048},
        ])
        self.assertEqual(result["by_ram"][0]["pid"], 12)
        self.assertIsNone(result["by_ram"][0]["cpu_percent"])
        self.assertNotIn((12, 1), current)
        self.assertNotIn((11, 1), current)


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
        operations = Operations(SimpleNamespace())
        with patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, ""))) as command:
            self.assertEqual(await operations.poweroff(), (True, "", 200))
            self.assertEqual((await operations.poweroff())[2], 409)
        command.assert_awaited_once_with(
            ["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "--no-block", "poweroff"], timeout=8,
        )
