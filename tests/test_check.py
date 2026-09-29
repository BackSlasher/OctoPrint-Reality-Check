"""The gate's pass/block verdicts, with OctoPrint faked out:

    python -m unittest discover tests

The plugin package imports OctoPrint, Flask and markupsafe; any the test
environment lacks get a minimal stand-in so _check itself can run.
"""
import html
import logging
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

_ROOT = os.path.join(os.path.dirname(__file__), "..")


def _stub(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)
    return module


def _install_stubs():
    try:
        import flask  # noqa: F401
    except ImportError:
        _stub("flask", jsonify=lambda **kw: kw, abort=lambda code: code)
    try:
        import markupsafe  # noqa: F401
    except ImportError:
        _stub("markupsafe", escape=lambda s: html.escape(str(s)))
    try:
        import octoprint.plugin  # noqa: F401
    except ImportError:
        _stub("octoprint")
        _stub("octoprint.plugin", **{name: type(name, (), {}) for name in (
            "StartupPlugin", "SettingsPlugin", "AssetPlugin", "TemplatePlugin",
            "SimpleApiPlugin", "EventHandlerPlugin")})
        _stub("octoprint.events", Events=type("Events", (), dict(
            PRINT_CANCELLED="PrintCancelled", PRINT_DONE="PrintDone",
            PRINT_FAILED="PrintFailed", CONNECTED="Connected")))
        _stub("octoprint.filemanager",
              FileDestinations=type("FileDestinations", (), dict(LOCAL="local")))
        _stub("octoprint.util", RepeatedTimer=object)


_install_stubs()
sys.path.insert(0, _ROOT)
import octoprint_reality_check as plugin_mod  # noqa: E402
from octoprint_reality_check.firmware import FirmwareState  # noqa: E402

TWO_TOOLS = ("; filament used [mm] = 100.0, 50.0\n"
             "; filament_type = PETG;PLA\n"
             "; nozzle_diameter = 0.4,0.4\n")


class _Settings:
    def __init__(self, values):
        self._values = values

    def get_boolean(self, path):
        return bool(self._values[path[0]])

    def get_int(self, path):
        return self._values[path[0]]


class _GateFixture:
    """Shared helpers. Deliberately not a TestCase: mixing it in gives a
    test class the fixtures without also re-running the other class's tests."""

    def _gcode(self, content):
        f = tempfile.NamedTemporaryFile("w", suffix=".gcode", delete=False)
        f.write(content)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def _plugin(self, filaments=None, nozzles=None, known=True,
                stale_filaments=(), stale_nozzles=(), **settings):
        plugin = plugin_mod.RealityCheckPlugin()
        values = plugin.get_settings_defaults()
        values.update(settings)
        plugin._settings = _Settings(values)
        plugin._logger = logging.getLogger("reality_check_test")
        plugin._identifier = "reality_check"
        plugin._plugin_manager = mock.Mock()
        plugin._printer = mock.Mock()
        firmware = FirmwareState(None, plugin._logger)
        firmware._filaments.update(filaments or {})
        firmware._nozzles.update(nozzles or {})
        firmware._filament_fresh.update(
            {t: t not in stale_filaments for t in (filaments or {})})
        firmware._nozzle_fresh.update(
            {t: t not in stale_nozzles for t in (nozzles or {})})
        if known:
            firmware._cache_time = 1.0
        plugin._firmware = firmware
        return plugin

    def _levels(self, plugin):
        return [c.args[1]["type"]
                for c in plugin._plugin_manager.send_plugin_message.call_args_list]

    @staticmethod
    def _nozzle(diameter=0.4):
        return {"diameter": diameter, "hardened": False, "high_flow": False}


class TestCheck(_GateFixture, unittest.TestCase):
    def test_all_verified_passes_in_both_modes(self):
        path = self._gcode(TWO_TOOLS)
        for paranoid in (False, True):
            plugin = self._plugin({0: "PETG", 1: "PLA"},
                                  {0: self._nozzle(), 1: self._nozzle()},
                                  fail_closed=paranoid)
            self.assertTrue(plugin._check(path))
            self.assertEqual(self._levels(plugin), ["success"])

    def test_mismatch_blocks_in_both_modes(self):
        path = self._gcode(TWO_TOOLS)
        for paranoid in (False, True):
            plugin = self._plugin({0: "PETG", 1: "PETG"},
                                  {0: self._nozzle(), 1: self._nozzle()},
                                  fail_closed=paranoid)
            self.assertFalse(plugin._check(path))
            self.assertEqual(self._levels(plugin), ["error"])

    def test_nothing_loaded_in_used_tool_blocks_in_both_modes(self):
        """An explicit "nothing loaded" is an answer, not a gap: the gcode
        extrudes from a tool the printer says is empty, so the print can only
        come out hollow. Distinct from a tool never polled (below), which is
        real uncertainty and still fails open."""
        path = self._gcode(TWO_TOOLS)
        nozzles = {0: self._nozzle(), 1: self._nozzle()}
        for paranoid in (False, True):
            plugin = self._plugin({0: "PETG", 1: None}, nozzles,
                                  fail_closed=paranoid)
            self.assertFalse(plugin._check(path))
            self.assertEqual(self._levels(plugin), ["error"])

    def test_tool_never_polled(self):
        # profile extruder count left at 1: tool 1 has no cached answer
        path = self._gcode(TWO_TOOLS)
        self.assertTrue(self._plugin({0: "PETG"}, {0: self._nozzle()})._check(path))
        self.assertFalse(self._plugin({0: "PETG"}, {0: self._nozzle()},
                                      fail_closed=True)._check(path))

    def test_unused_tool_not_required(self):
        path = self._gcode("; filament used [mm] = 100.0, 0.0\n"
                           "; filament_type = PETG;PLA\n"
                           "; nozzle_diameter = 0.4,0.4\n")
        plugin = self._plugin({0: "PETG"}, {0: self._nozzle()}, fail_closed=True)
        self.assertTrue(plugin._check(path))

    def test_no_printer_answer(self):
        path = self._gcode(TWO_TOOLS)
        self.assertTrue(self._plugin(known=False)._check(path))
        self.assertFalse(self._plugin(known=False, fail_closed=True)._check(path))

    def test_unreadable_file(self):
        self.assertTrue(self._plugin()._check(None))
        self.assertFalse(self._plugin(fail_closed=True)._check(None))

    def test_missing_metadata(self):
        path = self._gcode("G1 X1 Y1\n")
        plugin = self._plugin({0: "PETG"}, {0: self._nozzle()})
        self.assertTrue(plugin._check(path))
        self.assertEqual(self._levels(plugin), ["info"])
        self.assertFalse(self._plugin({0: "PETG"}, {0: self._nozzle()},
                                      fail_closed=True)._check(path))

    def test_checks_disabled_is_not_unverifiable(self):
        path = self._gcode("G1 X1 Y1\n")
        plugin = self._plugin(fail_closed=True, check_filament=False,
                              check_nozzle=False)
        self.assertTrue(plugin._check(path))

    def test_warn_only_lets_paranoid_block_through(self):
        path = self._gcode(TWO_TOOLS)
        plugin = self._plugin(known=False, fail_closed=True, warn_only=True)
        self.assertTrue(plugin._check(path))
        self.assertEqual(self._levels(plugin), ["error"])

    def test_gate_error_fails_open_or_closed(self):
        comm = mock.Mock()
        comm.isSdFileSelected.return_value = False
        comm._currentFile.getFilename.return_value = "/x.gcode"
        for paranoid, expected in ((False, None), (True, (None,))):
            plugin = self._plugin(fail_closed=paranoid)
            plugin._printer.is_cancelling.return_value = False
            plugin._check = mock.Mock(side_effect=RuntimeError("boom"))
            verdict = plugin.gate_queuing(comm, "queuing", "G1 X1", None, "G1",
                                          tags={"source:job"})
            self.assertEqual(verdict, expected)
            self.assertEqual(plugin._printer.cancel_print.called, paranoid)

    def _last_msg(self, plugin):
        return plugin._plugin_manager.send_plugin_message.call_args.args[1]["msg"]

    def test_stale_filament_is_trusted_neither_way(self):
        # the printer was busy (e.g. mid filament swap) and left the latest
        # query unanswered: whether the kept value matches or not, it is
        # unverified - pass with SKIPPED by default, block in paranoid mode
        path = self._gcode(TWO_TOOLS)  # T0 wants PETG
        nozzles = {0: self._nozzle(), 1: self._nozzle()}
        for kept in ("PETG", "PLA"):
            plugin = self._plugin({0: kept, 1: "PLA"}, nozzles, stale_filaments={0})
            self.assertTrue(plugin._check(path))
            self.assertEqual(self._levels(plugin), ["info"])
            self.assertIn("filament (stale", self._last_msg(plugin))
            self.assertFalse(self._plugin({0: kept, 1: "PLA"}, nozzles,
                                          stale_filaments={0},
                                          fail_closed=True)._check(path))

    def test_stale_nozzle_is_trusted_neither_way(self):
        path = self._gcode(TWO_TOOLS)
        filaments = {0: "PETG", 1: "PLA"}
        nozzles = {0: self._nozzle(0.6), 1: self._nozzle()}  # T0 would mismatch
        plugin = self._plugin(filaments, nozzles, stale_nozzles={0})
        self.assertTrue(plugin._check(path))
        self.assertIn("nozzle (stale", self._last_msg(plugin))
        self.assertFalse(self._plugin(filaments, nozzles, stale_nozzles={0},
                                      fail_closed=True)._check(path))

    def test_polling_settles_after_print(self):
        # the printer is still busy finishing right after a print: no
        # immediate refresh, then ~60s of dead ticks (>= 2), then polling
        for event in ("PRINT_DONE", "PRINT_CANCELLED", "PRINT_FAILED"):
            for interval, dead in ((30, 2), (5, 12), (120, 2)):
                plugin = self._plugin(refresh_interval=interval)
                plugin._firmware = mock.Mock()
                plugin.on_event(getattr(plugin_mod.Events, event), {})
                for _ in range(dead):
                    plugin._refresh_tick()
                plugin._firmware.refresh.assert_not_called()
                plugin._refresh_tick()
                plugin._firmware.refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class TestToolchangerGateBehaviour(_GateFixture, unittest.TestCase):
    """On a toolchanger the nozzle can never be queried (the firmware
    fatal-errors while tools are parked).  That is different from a query that
    merely went unanswered: no user action can fix it, so paranoid mode must
    still let the print through rather than blocking it forever."""

    def _toolchanger_plugin(self, **settings):
        plugin = self._plugin({0: "PETG", 1: "PLA"}, {}, **settings)
        plugin._firmware.set_machine_type("Prusa-COREONEINDX")
        return plugin

    def test_passes_with_paranoid_mode_on(self):
        path = self._gcode(TWO_TOOLS)
        plugin = self._toolchanger_plugin(fail_closed=True)
        self.assertTrue(plugin._check(path),
                        "paranoid mode must not block on a check the printer "
                        "can never answer")

    def test_filament_is_still_checked(self):
        path = self._gcode(TWO_TOOLS)
        plugin = self._toolchanger_plugin(fail_closed=True)
        plugin._firmware._filaments[1] = "PETG"       # gcode wants PLA there
        self.assertFalse(plugin._check(path),
                         "suppressing the nozzle query must not suppress the "
                         "filament mismatch")

    def test_reports_unsupported_rather_than_skipped(self):
        path = self._gcode(TWO_TOOLS)
        plugin = self._toolchanger_plugin()
        self.assertTrue(plugin._check(path))
        messages = [c.args[1].get("msg", "")
                    for c in plugin._plugin_manager.send_plugin_message.call_args_list]
        joined = " ".join(messages)
        self.assertIn("not supported by this printer", joined)
        self.assertIn("COREONEINDX", joined)


class TestEmptyToolRegression(_GateFixture, unittest.TestCase):
    """The 2026-09-29 incident, as a test: a rug sliced onto extruder 2 while
    the filament sat in tools 3, 4 and 5. It printed for 40 minutes extruding
    nothing, because the printer answers M865 for tool 2 with "nothing loaded"
    and the gate used to treat that as a skip."""

    RUG = ("; filament used [mm] = 0.00, 3679.80, 2318.09, 1892.98, 0.00, 0.00, 0.00, 0.00\n"
           "; filament_type = PLA;PLA;PLA;PLA;PLA;PETG;PLA;PLA\n"
           "; nozzle_diameter = 0.4,0.4,0.4,0.4,0.4,0.4,0.4,0.4\n")

    def test_the_rug_incident_is_blocked(self):
        path = self._gcode(self.RUG)
        # tools 0 and 1 empty, 2/3/4 hold PLA - the machine's real state
        plugin = self._plugin({0: None, 1: None, 2: "PLA", 3: "PLA", 4: "PLA"}, {})
        plugin._firmware.set_machine_type("Prusa-COREONEINDX")
        self.assertFalse(plugin._check(path))
        msgs = " ".join(c.args[1].get("msg", "")
                        for c in plugin._plugin_manager.send_plugin_message.call_args_list)
        self.assertIn("tool 1", msgs)

    def test_the_corrected_slice_passes(self):
        """Same rug re-sliced onto extruders 3, 4 and 5 - what finally printed."""
        fixed = ("; filament used [mm] = 0.00, 0.00, 3679.80, 1892.98, 2318.09, 0.00, 0.00, 0.00\n"
                 "; filament_type = PLA;PLA;PLA;PLA;PLA;PETG;PLA;PLA\n"
                 "; nozzle_diameter = 0.4,0.4,0.4,0.4,0.4,0.4,0.4,0.4\n")
        path = self._gcode(fixed)
        plugin = self._plugin({0: None, 1: None, 2: "PLA", 3: "PLA", 4: "PLA"}, {})
        plugin._firmware.set_machine_type("Prusa-COREONEINDX")
        self.assertTrue(plugin._check(path))
