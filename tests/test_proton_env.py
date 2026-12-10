"""Proton support tests for wine_env.py — run anywhere, no Wine/desktop needed.

These lock in the behaviour that makes the bridge actually work under Proton
(and Lutris/Heroic): the Wine/Proton-relevant environment of the focused
process is captured and forwarded to the supervisor and deploy commands, the
wine loader is resolved against the process's own PATH (not the system one),
and a Proton prefix is derived from STEAM_COMPAT_DATA_PATH when WINEPREFIX is
absent.

    python3 tests/test_proton_env.py
"""

from __future__ import annotations

import os
import shutil
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "stubs"))
sys.path.insert(0, os.path.join(ROOT, "extension"))

import orca  # noqa: E402,F401  (stub, must be imported before wine_bridge)
import gi  # noqa: E402,F401  (stub)

from wine_bridge import wine_env  # noqa: E402


class ForwardEnvTests(unittest.TestCase):
    """Only Wine/Proton-relevant vars are forwarded; LD_PRELOAD never is."""

    def setUp(self):
        # Run against a clean host env so the assertions are deterministic.
        self._patch = mock.patch.dict(os.environ, {}, clear=True)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_wine_core_vars_are_forwarded(self):
        import tempfile

        # Host-existing paths: container-only paths are pruned, so the test
        # build layout must exist on disk like a real Proton install does.
        build = tempfile.mkdtemp(prefix="proton-build-")
        bin_dir = os.path.join(build, "bin")
        lib64 = os.path.join(build, "lib64")
        lib = os.path.join(build, "lib")
        for d in (bin_dir, lib64, lib):
            os.makedirs(d)
        loader = os.path.join(bin_dir, "wine")
        server = os.path.join(bin_dir, "wineserver")
        for f in (loader, server):
            with open(f, "w") as fh:
                fh.write("#!/bin/sh\n")
        try:
            proc_env = {
                "WINEPREFIX": "/compatdata/123/pfx",
                "WINELOADER": loader,
                "WINESERVER": server,
                "WINEDLLPATH": lib64 + ":" + lib,
                "WINEESYNC": "1",
                "WINEFSYNC": "1",
            }
            out = wine_env._forward_env(proc_env)
            for key, value in proc_env.items():
                self.assertEqual(out[key], value, f"{key} should be forwarded")
        finally:
            shutil.rmtree(build, ignore_errors=True)

    def test_steam_compat_vars_are_forwarded(self):
        proc_env = {
            "STEAM_COMPAT_DATA_PATH": "/compatdata/123",
            "STEAM_COMPAT_CLIENT_INSTALL_PATH": "/home/me/.steam",
            "STEAM_COMPAT_APP_ID": "123",
            "STEAM_RUNTIME": "sniper",
            "SteamAppId": "123",
        }
        out = wine_env._forward_env(proc_env)
        for key, value in proc_env.items():
            self.assertEqual(out[key], value, f"{key} should be forwarded")

    def test_runtime_and_display_vars_are_forwarded(self):
        proc_env = {
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "LD_LIBRARY_PATH": "/proton/files/lib64",
            "PATH": "/proton/files/bin:/usr/bin",
            "LANG": "en_US.UTF-8",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        }
        out = wine_env._forward_env(proc_env)
        for key, value in proc_env.items():
            self.assertEqual(out[key], value, f"{key} should be forwarded")

    def test_prefixed_tunables_are_forwarded(self):
        # Any future DXVK_*/VKD3D_*/PROTON_*/WINE_*/GST_*/STEAM_*/LC_* var is
        # forwarded without an explicit allowlist entry.
        proc_env = {
            "DXVK_HUD": "fps",
            "VKD3D_CONFIG": "dxr",
            "PROTON_USE_WINED3D": "1",
            "GST_REGISTRY": "/tmp/gst.reg",
            "LC_TIME": "en_US.UTF-8",
            "STEAM_COMPAT_SOME_FUTURE_VAR": "x",
        }
        out = wine_env._forward_env(proc_env)
        for key, value in proc_env.items():
            self.assertEqual(out[key], value, f"{key} should be forwarded")

    def test_ld_preload_is_never_forwarded(self):
        # LD_PRELOAD is Steam-overlay/anti-cheat glue that must not attach to
        # our native Linux supervisor; the wine child does not need it for
        # prefix operation.
        out = wine_env._forward_env({"LD_PRELOAD": "/lib/gameoverlay.so"})
        self.assertNotIn("LD_PRELOAD", out)

    def test_unrelated_game_vars_are_cloned_verbatim(self):
        # The launch env is a FULL clone of the game's environ: the agent
        # must join the running session under the very variables that
        # session runs under, so unrelated launcher vars pass through too.
        out = wine_env._forward_env({"GAME_CONFIG": "x", "MY_APP_TOKEN": "secret"})
        self.assertEqual(out.get("GAME_CONFIG"), "x")
        self.assertEqual(out.get("MY_APP_TOKEN"), "secret")

    def test_host_essentials_are_injected_only_when_missing(self):
        # Host essentials (display, runtime dir, session bus) are added only
        # when the captured environ lacks them; other host vars are NOT
        # merged into the clone — the game session's env is authoritative.
        with mock.patch.dict(os.environ, {"MY_HOST_VAR": "host",
                                          "DISPLAY": ":1",
                                          "PATH": "/usr/bin"}):
            out = wine_env._forward_env({"WINEPREFIX": "/pfx", "PATH": "/proton/bin"})
        self.assertNotIn("MY_HOST_VAR", out)
        self.assertEqual(out["WINEPREFIX"], "/pfx")
        self.assertEqual(out["PATH"], "/proton/bin")
        self.assertEqual(out["DISPLAY"], ":1")
        out2 = wine_env._forward_env({"DISPLAY": ":0"})
        self.assertEqual(out2["DISPLAY"], ":0")


class ResolveWineBinTests(unittest.TestCase):
    """Proton's wine loader is found even when WINELOADER is a bare name."""

    def test_absolute_wineloader_is_used_directly(self):
        # Point at this test file as a stand-in "binary" that exists.
        me = os.path.abspath(__file__)
        self.assertEqual(wine_env._resolve_wine_bin({"WINELOADER": me}), me)

    def test_bare_wineloader_resolved_against_proc_path(self):
        # A bare "wine" must be looked up in the process's PATH, NOT the
        # system PATH — the old code fell back to the system wine here and
        # silently broke Proton. Use /bin/sh under the name "wine" via a
        # symlink-free directory we control: resolve "sh" from /bin.
        proc_env = {"WINELOADER": "sh", "PATH": "/bin"}
        resolved = wine_env._resolve_wine_bin(proc_env)
        self.assertTrue(os.path.isabs(resolved))
        self.assertTrue(os.path.exists(resolved))
        self.assertEqual(os.path.basename(resolved), "sh")

    def test_missing_wineloader_falls_back_to_system_wine(self):
        resolved = wine_env._resolve_wine_bin({})
        # Either the system wine or the hard-coded fallback path.
        self.assertTrue(resolved)


class DerivePrefixTests(unittest.TestCase):
    """A Proton prefix is derived from STEAM_COMPAT_DATA_PATH/pfx."""

    def test_wineprefix_wins_when_present(self):
        self.assertEqual(
            wine_env._derive_prefix({"WINEPREFIX": "/explicit/pfx"}, "~/.wine"),
            "/explicit/pfx",
        )

    def test_derived_from_steam_compat_data_path(self):
        import tempfile
        import shutil
        compat = tempfile.mkdtemp(prefix="proton-compat-")
        pfx = os.path.join(compat, "pfx")
        os.makedirs(pfx, exist_ok=True)
        try:
            self.assertEqual(
                wine_env._derive_prefix({"STEAM_COMPAT_DATA_PATH": compat}, "~/.wine"),
                pfx,
            )
        finally:
            shutil.rmtree(compat, ignore_errors=True)

    def test_fallback_when_neither_set(self):
        self.assertEqual(
            os.path.expanduser("~/mywine"),
            wine_env._derive_prefix({}, "~/mywine"),
        )


class IsWineProcessTests(unittest.TestCase):
    """STEAM_COMPAT_DATA_PATH marks a Proton process even without WINEPREFIX."""

    def test_steam_compat_data_path_marks_proton(self):
        with mock.patch.object(wine_env, "_read_proc_environ", return_value={
            "STEAM_COMPAT_DATA_PATH": "/compatdata/1",
            "STEAM_COMPAT_CLIENT_INSTALL_PATH": "/.steam",
        }), mock.patch.object(wine_env, "_read_proc_comm", return_value="game.exe"), \
                mock.patch.object(wine_env, "_read_proc_cmdline", return_value=[]):
            self.assertTrue(wine_env.is_wine_process(999))

    def test_plain_non_wine_process_is_not_wine(self):
        with mock.patch.object(wine_env, "_read_proc_environ", return_value={}), \
                mock.patch.object(wine_env, "_read_proc_comm", return_value="firefox"), \
                mock.patch.object(wine_env, "_read_proc_cmdline", return_value=["/usr/bin/firefox"]):
            self.assertFalse(wine_env.is_wine_process(999))


class InspectWineProcessTests(unittest.TestCase):
    """inspect_wine_process captures the forwarded env and Proton prefix."""

    def test_proton_env_is_captured_and_prefix_derived(self):
        import tempfile
        import shutil
        # Use real on-disk paths so the wine-bin resolver and prefix
        # deriver actually see them (they both guard on os.path.exists / isdir).
        compat = tempfile.mkdtemp(prefix="proton-compat-")
        pfx = os.path.join(compat, "pfx")
        os.makedirs(pfx, exist_ok=True)
        fake_wine = os.path.join(pfx, "fake-wine")
        with open(fake_wine, "w") as fh:
            fh.write("#!/bin/sh\n")
        fake_server = os.path.join(pfx, "fake-wineserver")
        with open(fake_server, "w") as fh:
            fh.write("#!/bin/sh\n")
        lib64 = os.path.join(pfx, "lib64")
        lib = os.path.join(pfx, "lib")
        os.makedirs(lib64, exist_ok=True)
        os.makedirs(lib, exist_ok=True)
        try:
            proton_env = {
                "WINEPREFIX": pfx,
                "WINELOADER": fake_wine,
                "WINESERVER": fake_server,
                "WINEDLLPATH": lib64 + ":" + lib,
                "STEAM_COMPAT_DATA_PATH": compat,
                "STEAM_COMPAT_APP_ID": "42",
                "DISPLAY": ":0",
                "PATH": "/usr/bin",
                "LD_PRELOAD": "/lib/overlay.so",  # must be dropped
                "GAME_SECRET": "nope",  # full clone: stays
            }
            with mock.patch.object(wine_env, "_read_proc_environ", return_value=proton_env):
                info = wine_env.inspect_wine_process(1234)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info.wine_prefix, pfx)
            # The resolver honours WINELOADER because the path exists on disk.
            self.assertEqual(info.wine_bin, fake_wine)
            # The forwarded env carries Proton's loader/server/DLL path...
            self.assertEqual(info.env["WINEDLLPATH"], proton_env["WINEDLLPATH"])
            self.assertEqual(info.env["WINESERVER"], proton_env["WINESERVER"])
            self.assertEqual(info.env["STEAM_COMPAT_APP_ID"], "42")
            self.assertEqual(info.display, ":0")
            # ...and drops LD_PRELOAD while cloning the rest verbatim.
            self.assertNotIn("LD_PRELOAD", info.env)
            self.assertNotIn("WINESERVERSOCKET", info.env)
            self.assertEqual(info.env.get("GAME_SECRET"), "nope")
        finally:
            shutil.rmtree(compat, ignore_errors=True)

    def test_prefix_derived_from_steam_compat_when_wineprefix_missing(self):
        import tempfile
        import shutil
        compat = tempfile.mkdtemp(prefix="proton-compat-")
        pfx = os.path.join(compat, "pfx")
        os.makedirs(pfx, exist_ok=True)
        try:
            with mock.patch.object(wine_env, "_read_proc_environ", return_value={
                "STEAM_COMPAT_DATA_PATH": compat,
                "DISPLAY": ":1",
            }):
                info = wine_env.inspect_wine_process(1234)
            assert info is not None
            self.assertEqual(info.wine_prefix, pfx)
        finally:
            shutil.rmtree(compat, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
