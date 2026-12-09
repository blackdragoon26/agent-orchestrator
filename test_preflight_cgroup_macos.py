import os
import sys
import tempfile
import unittest
from unittest import mock

import preflight


SAMPLE_VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               2000.
Pages active:                           300000.
Pages inactive:                         100000.
Pages speculative:                       10000.
Pages throttled:                             0.
Pages wired down:                       120000.
Pages purgeable:                         20000.
"""


class TestPreflightCgroupAndMacOS(unittest.TestCase):
    def _write_meminfo(self, directory, avail_kb):
        path = os.path.join(directory, "meminfo")
        with open(path, "w", encoding="ascii") as handle:
            handle.write(f"MemTotal:       24000000 kB\nMemAvailable:   {avail_kb} kB\n")
        return path

    def _make_cgroup(self, root, rel_path, mem_max, mem_current, mem_high=None, inactive_file=None):
        proc_cg = os.path.join(root, "proc_cgroup")
        with open(proc_cg, "w", encoding="ascii") as handle:
            handle.write(f"0::{rel_path}\n")
        cg_dir = os.path.join(root, "cg", rel_path.lstrip("/"))
        os.makedirs(cg_dir, exist_ok=True)
        with open(os.path.join(cg_dir, "memory.max"), "w", encoding="ascii") as handle:
            handle.write(f"{mem_max}\n")
        with open(os.path.join(cg_dir, "memory.current"), "w", encoding="ascii") as handle:
            handle.write(f"{mem_current}\n")
        if mem_high is not None:
            with open(os.path.join(cg_dir, "memory.high"), "w", encoding="ascii") as handle:
                handle.write(f"{mem_high}\n")
        if inactive_file is not None:
            with open(os.path.join(cg_dir, "memory.stat"), "w", encoding="ascii") as handle:
                handle.write(f"anon 1000\ninactive_file {inactive_file}\n")
        return proc_cg, os.path.join(root, "cg")

    def test_cgroup_v2_subtracts_reclaimable_inactive_file_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = self._write_meminfo(tmp, 22 * 1024 * 1024)
            # 5.9 GiB current out of 6 GiB max, but 4 GiB is reclaimable inactive_file page cache
            proc_cg, cg_root = self._make_cgroup(
                tmp,
                "/user.slice/user-1001.slice/fleet.service",
                str(6 * 1024 ** 3),
                str(int(5.9 * 1024 ** 3)),
                inactive_file=4 * 1024 ** 3,
            )
            with mock.patch.dict(os.environ, {"FLEET_MIN_MEM_MB": "1024", "FLEET_MIN_DISK_MB": "1"}):
                result = preflight.check_capacity(
                    path=tmp,
                    meminfo_path=meminfo,
                    cgroup_proc_path=proc_cg,
                    cgroup_root=cg_root,
                )
            self.assertGreater(result["mem_available_mb"], 4000)
            self.assertTrue(result["ok"])

    def test_cgroup_v2_respects_memory_high_below_memory_max(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc_cg, cg_root = self._make_cgroup(
                tmp,
                "/user.slice/fleet.service",
                "max",
                str(3 * 1024 ** 3),
                mem_high=str(4 * 1024 ** 3),
            )
            rem = preflight._cgroup_memory_remaining_mb(proc_cg, cg_root)
            self.assertEqual(rem, 1024)

    def test_cgroup_v2_caps_available_memory_below_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = self._write_meminfo(tmp, 22 * 1024 * 1024)  # 22 GiB host
            proc_cg, cg_root = self._make_cgroup(
                tmp,
                "/user.slice/user-1001.slice/fleet.service",
                str(6 * 1024 ** 3),          # 6 GiB max
                str(int(5.5 * 1024 ** 3)),   # 5.5 GiB used -> 512 MiB remaining
            )
            with mock.patch.dict(os.environ, {"FLEET_MIN_MEM_MB": "1024", "FLEET_MIN_DISK_MB": "1"}):
                result = preflight.check_capacity(
                    path=tmp,
                    meminfo_path=meminfo,
                    cgroup_proc_path=proc_cg,
                    cgroup_root=cg_root,
                )
            self.assertEqual(result["mem_available_mb"], 512)
            self.assertFalse(result["ok"])

    def test_cgroup_v2_max_unlimited_uses_host_meminfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = self._write_meminfo(tmp, 2000 * 1024)  # 2000 MiB host
            proc_cg, cg_root = self._make_cgroup(
                tmp, "/user.slice/fleet.service", "max", str(500 * 1024 ** 2)
            )
            with mock.patch.dict(os.environ, {"FLEET_MIN_MEM_MB": "1024", "FLEET_MIN_DISK_MB": "1"}):
                result = preflight.check_capacity(
                    path=tmp,
                    meminfo_path=meminfo,
                    cgroup_proc_path=proc_cg,
                    cgroup_root=cg_root,
                )
            self.assertEqual(result["mem_available_mb"], 2000)
            self.assertTrue(result["ok"])

    def test_cgroup_v2_takes_min_of_host_and_cgroup(self):
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = self._write_meminfo(tmp, 400 * 1024)  # 400 MiB host
            proc_cg, cg_root = self._make_cgroup(
                tmp, "/user.slice/fleet.service", str(6 * 1024 ** 3), str(1 * 1024 ** 3)
            )
            with mock.patch.dict(os.environ, {"FLEET_MIN_MEM_MB": "512", "FLEET_MIN_DISK_MB": "1"}):
                result = preflight.check_capacity(
                    path=tmp,
                    meminfo_path=meminfo,
                    cgroup_proc_path=proc_cg,
                    cgroup_root=cg_root,
                )
            self.assertEqual(result["mem_available_mb"], 400)
            self.assertFalse(result["ok"])

    def test_cgroup_v2_over_limit_clamps_to_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = self._write_meminfo(tmp, 4096 * 1024)
            proc_cg, cg_root = self._make_cgroup(
                tmp, "/user.slice/fleet.service", str(100 * 1024 ** 2), str(150 * 1024 ** 2)
            )
            rem = preflight._cgroup_memory_remaining_mb(proc_cg, cg_root)
            self.assertEqual(rem, 0)

    def test_macos_vm_stat_parsing(self):
        # (2000 + 100000 + 10000) * 16384 // 1048576 == 1750 (purgeable not double-counted)
        avail = preflight._macos_available_memory_mb(vm_stat_output=SAMPLE_VM_STAT)
        self.assertEqual(avail, 1750)

    def test_macos_check_capacity_uses_vm_stat_on_darwin_default_meminfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(sys, "platform", "darwin"), \
                 mock.patch.object(preflight, "_macos_available_memory_mb", return_value=256), \
                 mock.patch.dict(os.environ, {"FLEET_MIN_MEM_MB": "512", "FLEET_MIN_DISK_MB": "1"}):
                result = preflight.check_capacity(path=tmp)
            self.assertEqual(result["mem_available_mb"], 256)
            self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
