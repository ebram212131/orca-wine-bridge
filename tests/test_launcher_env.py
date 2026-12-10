"""Universal launcher support tests for wine_env.py — run anywhere, no Wine/desktop.

These lock in CrossOver (CX_BOTTLE/CX_ROOT) prefix and wine-binary
detection, the parent-process env walk that recovers Wine variables when the
focused process stripped them, launcher identification, and that
Bottles/Heroic/Lutris/Flatpak tunables are forwarded.

    python3 tests/test_launcher_env.py
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "stubs"))
sys.path.insert(0, os.path.join(ROOT, "extension"))

import orca  # noqa: E402,F401  (stub, must be imported before wine_bridge)
import gi  # noqa: E402,F401  (stub)

from wine_bridge import wine_env  # noqa: E402


class CrossoverTests(unittest.TestCase):
    """CrossOver bottles under ~/.cxoffice/<name>/ are detected as prefixes."""

    def test_cx_bottle_derives_prefix_from_cxroot(self):
        import tempfile
        import shutil
        root = tempfile.mkdtemp(prefix="cxroot-")
        bottle = "win98"
        bottle_dir = os.path.join(root, bottle)
        os.makedirs(bottle_dir, exist_ok=True)
        try:
            self.assertEqual(
                wine_env._derive_prefix({"CX_BOTTLE": bottle, "CX_ROOT": root}, "~/.wine"),
                bottle_dir,
            )
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_cx_bottle_default_root_is_home_cxoffice(self):
        import tempfile
        import shutil
        # Point HOME at a temp dir so ~/.cxoffice is controlled.
        home = tempfile.mkdtemp(prefix="cxhome-")
        bottle_dir = os.path.join(home, ".cxoffice", "mybottle")
        os.makedirs(bottle_dir, exist_ok=True)
        try:
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(
                    wine_env._derive_prefix({"CX_BOTTLE": "mybottle"}, "~/.wine"),
                    bottle_dir,
                )
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_cx_absolute_bottle_used_as_is(self):
        import tempfile
        import shutil
        bottle_dir = tempfile.mkdtemp(prefix="cxbottle-")
        try:
            self.assertEqual(
                wine_env._derive_prefix({"CX_BOTTLE": bottle_dir}, "~/.wine"),
                bottle_dir,
            )
        finally:
            shutil.rmtree(bottle_dir, ignore_errors=True)

    def test_cx_marks_wine_process(self):
        with mock.patch.object(wine_env, "_read_proc_environ", return_value={
            "CX_BOTTLE": "win98", "CX_ROOT": "/opt/cxoffice",
        }), mock.patch.object(wine_env, "_read_proc_comm", return_value="cxuihost.exe"), \
                mock.patch.object(wine_env, "_read_proc_cmdline", return_value=[]):
            self.assertTrue(wine_env.is_wine_process(999))

    def test_cx_env_forwarded(self):
        out = wine_env._forward_env({"CX_BOTTLE": "win98", "CX_ROOT": "/opt/cxoffice"})
        self.assertEqual(out["CX_BOTTLE"], "win98")
        self.assertEqual(out["CX_ROOT"], "/opt/cxoffice")


class ParentWalkTests(unittest.TestCase):
    """Wine variables are recovered from an ancestor when the focused pid lacks them."""

    def test_collect_walks_to_parent_with_wine_env(self):
        # pid 100 has no Wine env; its parent pid 99 has WINEPREFIX.
        environ_map = {
            100: {"HOME": "/h", "PATH": "/usr/bin"},
            99: {"WINEPREFIX": "/recovered/pfx", "WINELOADER": "/w/wine"},
        }
        ppid_map = {100: 99, 99: 1}
        with mock.patch.object(wine_env, "_read_proc_environ",
                               side_effect=lambda pid: environ_map.get(pid, {})), \
                mock.patch.object(wine_env, "_read_proc_ppid",
                                  side_effect=lambda pid: ppid_map.get(pid, 0)):
            env = wine_env._collect_wine_env(100)
        self.assertEqual(env.get("WINEPREFIX"), "/recovered/pfx")
        self.assertEqual(env.get("WINELOADER"), "/w/wine")

    def test_collect_returns_focused_env_when_no_ancestor_has_wine(self):
        environ_map = {
            100: {"HOME": "/h"},
            99: {"PATH": "/usr/bin"},
            1: {"HOME": "/root"},
        }
        ppid_map = {100: 99, 99: 1}
        with mock.patch.object(wine_env, "_read_proc_environ",
                               side_effect=lambda pid: environ_map.get(pid, {})), \
                mock.patch.object(wine_env, "_read_proc_ppid",
                                  side_effect=lambda pid: ppid_map.get(pid, 0)):
            env = wine_env._collect_wine_env(100)
        # No Wine markers anywhere up the tree: the focused pid's env is
        # returned as-is so the caller can still derive a default prefix.
        self.assertEqual(env, {"HOME": "/h"})

    def test_collect_caps_walk_and_avoids_loops(self):
        # A pathological tree where ppid points back to itself; must not loop.
        environ_map = {100: {"HOME": "/h"}, 99: {"PATH": "/usr/bin"}}
        ppid_map = {100: 99, 99: 99}  # parent points to itself (loop)
        with mock.patch.object(wine_env, "_read_proc_environ",
                               side_effect=lambda pid: environ_map.get(pid, {})), \
                mock.patch.object(wine_env, "_read_proc_ppid",
                                  side_effect=lambda pid: ppid_map.get(pid, 0)):
            env = wine_env._collect_wine_env(100)
        self.assertEqual(env, {"HOME": "/h"})


class LauncherDetectionTests(unittest.TestCase):
    """The launcher label is best-effort and drives only the status report."""

    def test_proton_detected_from_steam_compat(self):
        self.assertEqual(
            wine_env._detect_launcher({"STEAM_COMPAT_DATA_PATH": "/c/1"}, "/usr/bin/wine"),
            "Proton (Steam)",
        )

    def test_umu_runner_distinguished_from_steam(self):
        # UMU sets STEAM_COMPAT_* like Steam; it must be reported as the UMU
        # runner, not as Steam, when its own UMU_* variables are present.
        self.assertEqual(
            wine_env._detect_launcher(
                {"STEAM_COMPAT_DATA_PATH": "/c/1", "UMU_RUNTIME": "sniper"},
                "/usr/bin/wine",
            ),
            "Proton (UMU)",
        )

    def test_heroic_via_umu_still_reported_as_heroic(self):
        # Heroic runs non-Steam titles through UMU; the launcher wins over
        # the runner, so it shows as Heroic, not Proton (UMU).
        self.assertEqual(
            wine_env._detect_launcher(
                {"HEROIC_GAME": "x", "STEAM_COMPAT_DATA_PATH": "/c/1", "UMU_RUNTIME": "sniper"},
                "/usr/bin/wine",
            ),
            "Heroic",
        )

    def test_epic_games_launcher_detected(self):
        self.assertEqual(
            wine_env._detect_launcher({"EPIC_GAMES_LAUNCHER": "1"}, "/usr/bin/wine"),
            "Epic Games",
        )

    def test_epic_legendary_umu_tunables_forwarded(self):
        out = wine_env._forward_env({
            "EPIC_GAMES_USER": "u",
            "LEGENDARY_CONFIG": "/l",
            "UMU_RUNTIME": "sniper",
            "GAMESCOPE_HDR": "1",
            "MANGOHUD_CONFIG": "fps",
            "GAMEMODE_PRI": "1",
        })
        for k in ("EPIC_GAMES_USER", "LEGENDARY_CONFIG", "UMU_RUNTIME",
                  "GAMESCOPE_HDR", "MANGOHUD_CONFIG", "GAMEMODE_PRI"):
            self.assertIn(k, out, f"{k} should be forwarded")

    def test_crossover_detected_from_cx_bottle(self):
        self.assertEqual(
            wine_env._detect_launcher({"CX_BOTTLE": "win98"}, "/usr/bin/wine"),
            "CrossOver",
        )

    def test_bottles_detected_from_bottle_env(self):
        self.assertEqual(
            wine_env._detect_launcher({"BOTTLE": "gaming"}, "/usr/bin/wine"),
            "Bottles",
        )

    def test_heroic_detected_from_prefix(self):
        self.assertEqual(
            wine_env._detect_launcher({"HEROIC_GAME": "x"}, "/usr/bin/wine"),
            "Heroic",
        )

    def test_lutris_detected_from_prefix(self):
        self.assertEqual(
            wine_env._detect_launcher({"LUTRIS_GAME": "x"}, "/usr/bin/wine"),
            "Lutris",
        )

    def test_flatpak_detected_from_flatpak_id(self):
        self.assertEqual(
            wine_env._detect_launcher({"FLATPAK_ID": "com.usebottles.bottles"}, "/usr/bin/wine"),
            "Flatpak Wine",
        )

    def test_plain_wine_default(self):
        self.assertEqual(
            wine_env._detect_launcher({"WINEPREFIX": "/p"}, "/usr/bin/wine"),
            "Wine",
        )


class ForwardCoverageTests(unittest.TestCase):
    """Bottles/Heroic/Lutris/Flatpak/CX tunables are forwarded."""

    def setUp(self):
        self._patch = mock.patch.dict(os.environ, {}, clear=True)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_all_launcher_tunables_forwarded(self):
        proc_env = {
            "BOTTLE": "gaming",
            "BOTTLE_RUNNER": "soda",
            "HEROIC_DOWNLOADS_PATH": "/h",
            "LUTRIS_GAME": "x",
            "FLATPAK_ID": "com.bottles",
            "FLATPAK_SANDBOX_DIR": "/s",
            "CX_BOTTLE": "win98",
            "CX_DEBUG": "1",
        }
        out = wine_env._forward_env(proc_env)
        for key, value in proc_env.items():
            self.assertEqual(out[key], value, f"{key} should be forwarded")

    def test_ld_preload_still_dropped(self):
        out = wine_env._forward_env({"LD_PRELOAD": "/lib/overlay.so", "BOTTLE": "x"})
        self.assertNotIn("LD_PRELOAD", out)
        self.assertEqual(out["BOTTLE"], "x")


class InspectLauncherTests(unittest.TestCase):
    """inspect_wine_process surfaces the launcher and forwards CX env."""

    def test_crossover_prefix_and_launcher_captured(self):
        import tempfile
        import shutil
        root = tempfile.mkdtemp(prefix="cxroot-")
        bottle_dir = os.path.join(root, "win98")
        os.makedirs(bottle_dir, exist_ok=True)
        fake_cx_wine = os.path.join(root, "bin", "wine")
        os.makedirs(os.path.dirname(fake_cx_wine), exist_ok=True)
        with open(fake_cx_wine, "w") as fh:
            fh.write("#!/bin/sh\n")
        try:
            cx_env = {
                "CX_BOTTLE": "win98",
                "CX_ROOT": root,
                "DISPLAY": ":0",
                "PATH": "/usr/bin",
            }
            with mock.patch.object(wine_env, "_read_proc_environ", return_value=cx_env), \
                    mock.patch.object(wine_env, "_read_proc_ppid", return_value=0):
                info = wine_env.inspect_wine_process(1234)
            assert info is not None
            self.assertEqual(info.wine_prefix, bottle_dir)
            # CrossOver wine binary is found via the well-known candidate list.
            self.assertEqual(info.wine_bin, fake_cx_wine)
            self.assertEqual(info.launcher, "CrossOver")
            # CX vars are forwarded to the supervisor/deploy commands.
            self.assertEqual(info.env["CX_BOTTLE"], "win98")
            self.assertEqual(info.env["CX_ROOT"], root)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_parent_walk_used_when_focused_pid_lacks_wine_env(self):
        import tempfile
        import shutil
        pfx = tempfile.mkdtemp(prefix="parentwalk-pfx-")
        try:
            environ_map = {
                100: {"DISPLAY": ":0", "PATH": "/usr/bin"},  # focused, no wine
                99: {"WINEPREFIX": pfx, "WINELOADER": "/w/wine",
                     "STEAM_COMPAT_DATA_PATH": os.path.dirname(pfx),
                     "STEAM_COMPAT_APP_ID": "7"},
            }
            ppid_map = {100: 99, 99: 1}
            with mock.patch.object(wine_env, "_read_proc_environ",
                                   side_effect=lambda pid: environ_map.get(pid, {})), \
                    mock.patch.object(wine_env, "_read_proc_ppid",
                                      side_effect=lambda pid: ppid_map.get(pid, 0)):
                info = wine_env.inspect_wine_process(100)
            assert info is not None
            self.assertEqual(info.wine_prefix, pfx)
            self.assertEqual(info.launcher, "Proton (Steam)")
            self.assertEqual(info.env["STEAM_COMPAT_APP_ID"], "7")
        finally:
            shutil.rmtree(pfx, ignore_errors=True)


class PtraceFallbackTests(unittest.TestCase):
    """When /proc/<pid>/environ is unreadable (ptrace_scope=1), the prefix and
    loader are recovered from maps, cmdline, and the active Steam compatdata
    scan instead of falling back to ~/.wine."""

    def test_derive_prefix_from_maps_finds_drive_c(self):
        import tempfile
        import shutil
        prefix = tempfile.mkdtemp(prefix="pfx-")
        try:
            sys32 = os.path.join(prefix, "drive_c", "windows", "system32")
            os.makedirs(sys32, exist_ok=True)
            maps = (
                f"7f00 r-xp 0001 01:02 3 {prefix}/drive_c/windows/system32/kernel32.dll\n"
                f"7f10 r-xp 0002 01:02 4 /usr/lib/libc.so.6\n"
            )
            self.assertEqual(wine_env._derive_prefix_from_maps(maps), prefix)
        finally:
            shutil.rmtree(prefix, ignore_errors=True)

    def test_derive_prefix_from_maps_empty_returns_none(self):
        self.assertIsNone(wine_env._derive_prefix_from_maps(""))
        self.assertIsNone(wine_env._derive_prefix_from_maps("7f00 r-xp /usr/lib/libc.so.6\n"))

    def test_wineloader_from_cmdline_picks_wine_argv0(self):
        import tempfile
        import shutil
        d = tempfile.mkdtemp(prefix="wl-")
        fake = os.path.join(d, "wine64-preloader")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\n")
        try:
            self.assertEqual(wine_env._wineloader_from_cmdline([fake, "game.exe"]), fake)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_wineloader_from_cmdline_ignores_non_wine(self):
        self.assertIsNone(wine_env._wineloader_from_cmdline(["/usr/bin/firefox"]))
        self.assertIsNone(wine_env._wineloader_from_cmdline([]))

    def test_inspect_uses_fallback_when_environ_blocked(self):
        """inspect_wine_process still returns a usable info when environ is
        EACCES: it derives the loader from cmdline and writes WINEPREFIX/
        WINELOADER into the launch env explicitly so the supervisor targets
        the recovered prefix."""
        import tempfile
        import shutil
        prefix = tempfile.mkdtemp(prefix="pfx-")
        sys32 = os.path.join(prefix, "drive_c", "windows", "system32")
        os.makedirs(sys32, exist_ok=True)
        fake_wine = os.path.join(prefix, "fake-wine64-preloader")
        with open(fake_wine, "w") as fh:
            fh.write("#!/bin/sh\n")
        try:
            # environ returns {} (simulating EACCES); maps shows the prefix;
            # cmdline shows the wine loader.
            with mock.patch.object(wine_env, "_read_proc_environ", return_value={}), \
                    mock.patch.object(wine_env, "_read_proc_maps",
                                      return_value=f"7f00 r-xp 0001 01:02 3 {prefix}/drive_c/windows/system32/kernel32.dll\n"), \
                    mock.patch.object(wine_env, "_read_proc_cmdline",
                                      return_value=[fake_wine, "game.exe"]), \
                    mock.patch.object(wine_env, "_read_proc_ppid", return_value=0), \
                    mock.patch.object(wine_env, "_environ_readable", return_value=False), \
                    mock.patch.object(wine_env, "_find_active_steam_prefix", return_value=None):
                info = wine_env.inspect_wine_process(1234)
            assert info is not None
            self.assertEqual(info.wine_prefix, prefix)
            self.assertEqual(info.wine_bin, fake_wine)
            # WINEPREFIX/WINELOADER guaranteed in the launch env.
            self.assertEqual(info.env["WINEPREFIX"], prefix)
            self.assertEqual(info.env["WINELOADER"], fake_wine)
        finally:
            shutil.rmtree(prefix, ignore_errors=True)

    def test_steam_library_roots_parses_vdf(self):
        import tempfile
        import shutil
        home = tempfile.mkdtemp(prefix="home-")
        steam = os.path.join(home, ".steam", "steam")
        lib = tempfile.mkdtemp(prefix="lib-")
        os.makedirs(os.path.join(steam, "steamapps"))
        with open(os.path.join(steam, "steamapps", "libraryfolders.vdf"), "w") as fh:
            fh.write(f'"libraryfolders"\n{{\n\t"1"\n\t{{\n\t\t"path"\t\t"{lib}"\n\t}}\n}}\n')
        try:
            with mock.patch.dict(os.environ, {"HOME": home}):
                roots = wine_env._steam_library_roots()
            self.assertIn(os.path.realpath(steam), roots)
            self.assertIn(os.path.realpath(lib), roots)
        finally:
            shutil.rmtree(home, ignore_errors=True)
            shutil.rmtree(lib, ignore_errors=True)


class AncestorMergeTests(unittest.TestCase):
    """WINELOADER/WINEDLLPATH/WINESERVER are recovered from ancestor processes
    when the focused game-exe process lacks them (the real Steam/Proton bug)."""

    def test_merge_fills_wineloader_from_parent(self):
        # Focused pid has WINEPREFIX + STEAM_COMPAT_DATA_PATH but NO WINELOADER;
        # the parent has WINELOADER + WINEDLLPATH. The merge must pull them in.
        environ_map = {
            100: {"WINEPREFIX": "/pfx", "STEAM_COMPAT_DATA_PATH": "/c"},
            99: {"WINELOADER": "/proton/files/bin/wine",
                 "WINEDLLPATH": "/proton/files/lib64/wine",
                 "WINESERVER": "/proton/files/bin/wineserver"},
        }
        ppid_map = {100: 99, 99: 1}
        with mock.patch.object(wine_env, "_read_proc_environ",
                               side_effect=lambda pid: environ_map.get(pid, {})), \
                mock.patch.object(wine_env, "_read_proc_ppid",
                                  side_effect=lambda pid: ppid_map.get(pid, 0)):
            merged = wine_env._merge_ancestor_wine_vars(100, environ_map[100])
        self.assertEqual(merged["WINELOADER"], "/proton/files/bin/wine")
        self.assertEqual(merged["WINEDLLPATH"], "/proton/files/lib64/wine")
        self.assertEqual(merged["WINESERVER"], "/proton/files/bin/wineserver")
        # Original focused vars preserved.
        self.assertEqual(merged["WINEPREFIX"], "/pfx")

    def test_merge_does_not_overwrite_present_vars(self):
        # If the focused process already has WINELOADER, the ancestor's value
        # must NOT clobber it.
        environ_map = {
            100: {"WINEPREFIX": "/pfx", "WINELOADER": "/my-wine"},
            99: {"WINELOADER": "/ancestor-wine"},
        }
        ppid_map = {100: 99, 99: 1}
        with mock.patch.object(wine_env, "_read_proc_environ",
                               side_effect=lambda pid: environ_map.get(pid, {})), \
                mock.patch.object(wine_env, "_read_proc_ppid",
                                  side_effect=lambda pid: ppid_map.get(pid, 0)):
            merged = wine_env._merge_ancestor_wine_vars(100, environ_map[100])
        self.assertEqual(merged["WINELOADER"], "/my-wine")

    def test_merge_walks_multiple_ancestors(self):
        # WINELOADER two levels up; WINEDLLPATH one level up.
        environ_map = {
            100: {"WINEPREFIX": "/pfx"},
            99: {"WINEDLLPATH": "/dll"},
            98: {"WINELOADER": "/loader"},
        }
        ppid_map = {100: 99, 99: 98, 98: 1}
        with mock.patch.object(wine_env, "_read_proc_environ",
                               side_effect=lambda pid: environ_map.get(pid, {})), \
                mock.patch.object(wine_env, "_read_proc_ppid",
                                  side_effect=lambda pid: ppid_map.get(pid, 0)):
            merged = wine_env._merge_ancestor_wine_vars(100, environ_map[100])
        self.assertEqual(merged["WINELOADER"], "/loader")
        self.assertEqual(merged["WINEDLLPATH"], "/dll")

    def test_inspect_uses_ancestor_wineloader_so_not_system_wine(self):
        """End-to-end: the focused game process has STEAM_COMPAT_DATA_PATH but
        no WINELOADER; inspect_wine_process must resolve the Proton wine binary
        from the parent, NOT fall back to /usr/bin/wine."""
        import tempfile
        import shutil
        proton = tempfile.mkdtemp(prefix="proton-")
        wine_bin = os.path.join(proton, "files", "bin", "wine")
        os.makedirs(os.path.dirname(wine_bin), exist_ok=True)
        with open(wine_bin, "w") as fh:
            fh.write("#!/bin/sh\n")
        pfx = tempfile.mkdtemp(prefix="pfx-")
        os.makedirs(proton + "/lib", exist_ok=True)  # real dir: container-path pruning keeps existing paths
        try:
            environ_map = {
                100: {"WINEPREFIX": pfx, "STEAM_COMPAT_DATA_PATH": os.path.dirname(pfx),
                      "DISPLAY": ":0"},
                99: {"WINELOADER": wine_bin, "WINEDLLPATH": proton + "/lib",
                     "PATH": "/usr/bin"},
            }
            ppid_map = {100: 99, 99: 1}
            with mock.patch.object(wine_env, "_read_proc_environ",
                                   side_effect=lambda pid: environ_map.get(pid, {})), \
                    mock.patch.object(wine_env, "_read_proc_ppid",
                                      side_effect=lambda pid: ppid_map.get(pid, 0)), \
                    mock.patch.object(wine_env, "_read_proc_cmdline", return_value=["game.exe"]), \
                    mock.patch.object(wine_env, "_find_proton_wine_in_steam", return_value=None):
                info = wine_env.inspect_wine_process(100)
            assert info is not None
            self.assertEqual(info.wine_bin, wine_bin)
            self.assertEqual(info.env["WINELOADER"], wine_bin)
            self.assertEqual(info.env["WINEDLLPATH"], proton + "/lib")
        finally:
            shutil.rmtree(proton, ignore_errors=True)
            shutil.rmtree(pfx, ignore_errors=True)

    def test_proton_wine_scan_finds_install(self):
        import tempfile
        import shutil
        steam = tempfile.mkdtemp(prefix="steam-")
        proton = os.path.join(steam, "steamapps", "common", "Proton 9")
        wb = os.path.join(proton, "files", "bin", "wine64")
        os.makedirs(os.path.dirname(wb), exist_ok=True)
        with open(wb, "w") as fh:
            fh.write("#!/bin/sh\n")
        try:
            with mock.patch.object(wine_env, "_steam_library_roots", return_value=[steam]):
                self.assertEqual(wine_env._find_proton_wine_in_steam({}), wb)
            # STEAM_COMPAT_TOOL_PATHS wins over the scan.
            tp = tempfile.mkdtemp(prefix="tool-")
            wb2 = os.path.join(tp, "files", "bin", "wine")
            os.makedirs(os.path.dirname(wb2), exist_ok=True)
            with open(wb2, "w") as fh:
                fh.write("#!/bin/sh\n")
            try:
                with mock.patch.object(wine_env, "_steam_library_roots", return_value=[steam]):
                    self.assertEqual(
                        wine_env._find_proton_wine_in_steam({"STEAM_COMPAT_TOOL_PATHS": tp}),
                        wb2,
                    )
            finally:
                shutil.rmtree(tp, ignore_errors=True)
        finally:
            shutil.rmtree(steam, ignore_errors=True)


class WaylandDetectionTests(unittest.TestCase):
    """Pure-Wayland compositor CLIs (hyprctl / swaymsg) yield a focused PID."""

    def test_hyprctl_returns_focused_pid(self):
        import wine_bridge
        fake_out = b'{"pid": 4242, "class": "game.exe", "title": "Game"}\n'
        with mock.patch.object(wine_bridge, "shutil") as sh, \
                mock.patch.object(wine_bridge, "subprocess") as sp:
            sh.which = lambda name: "/usr/bin/hyprctl" if name == "hyprctl" else None
            sp.check_output = lambda *a, **k: fake_out
            pid, cls = wine_bridge._get_wayland_active_window_info()
        self.assertEqual(pid, 4242)
        self.assertEqual(cls, "game.exe")

    def test_swaymsg_finds_focused_leaf(self):
        import wine_bridge
        # A trimmed sway get_tree: root -> workspace (focused=False) ->
        # a focused leaf with a pid.
        tree = (
            b'{"id":1,"focused":false,"nodes":[{"id":2,"focused":false,'
            b'"nodes":[{"id":3,"focused":true,"pid":7788,"app_id":"wineapp",'
            b'"nodes":[],"floating_nodes":[]}]}]}'
        )
        with mock.patch.object(wine_bridge, "shutil") as sh, \
                mock.patch.object(wine_bridge, "subprocess") as sp:
            sh.which = lambda name: "/usr/bin/swaymsg" if name == "swaymsg" else None
            sp.check_output = lambda *a, **k: tree
            pid, cls = wine_bridge._get_wayland_active_window_info()
        self.assertEqual(pid, 7788)
        self.assertEqual(cls, "wineapp")

    def test_no_compositor_cli_returns_zero(self):
        import wine_bridge
        with mock.patch.object(wine_bridge, "shutil") as sh:
            sh.which = lambda name: None
            pid, cls = wine_bridge._get_wayland_active_window_info()
        self.assertEqual((pid, cls), (0, ""))

    def test_sway_find_focused_descends_into_floating_nodes(self):
        import wine_bridge
        node = {"focused": False, "nodes": [], "floating_nodes": [
            {"focused": True, "pid": 99, "app_id": "wine", "nodes": [], "floating_nodes": []},
        ]}
        self.assertEqual(wine_bridge._sway_find_focused(node)["pid"], 99)


if __name__ == "__main__":
    unittest.main(verbosity=2)
