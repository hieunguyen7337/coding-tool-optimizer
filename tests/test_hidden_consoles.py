#!/usr/bin/env python3
"""A kit script started without a console hides its children's consoles (2026-12-14: agy.EXE windows popped up)."""
import importlib.machinery
import importlib.util
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = ("usage-status", "turn-meter", "kit-update")


def load_script(name):
    path = os.path.join(ROOT, "bin", name)
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_hidden", path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def fake_popen():
    class Fake:
        def __init__(self, *args, **kwargs):
            self.args, self.kwargs = args, kwargs
    return Fake


class HiddenConsoleTests(unittest.TestCase):
    def test_children_get_no_window_only_without_a_console(self):
        for name in SCRIPTS:
            with self.subTest(script=name):
                module = load_script(name)
                with_console = fake_popen()
                self.assertFalse(module.hide_child_consoles(has_console=True, popen=with_console))
                self.assertNotIn("creationflags", with_console(["agy"]).kwargs)

                detached = fake_popen()
                self.assertTrue(module.hide_child_consoles(has_console=False, popen=detached))
                self.assertFalse(module.hide_child_consoles(has_console=False, popen=detached))  # once only
                self.assertEqual(detached(["agy", "usage"]).kwargs["creationflags"], 0x08000000)
                # A child that already chose (its own window, none at all, or a detached start) keeps its flags.
                for flags in (0x00000010, 0x00000008, 0x08000000, 0x08000200):
                    self.assertEqual(detached(["x"], creationflags=flags).kwargs["creationflags"], flags)
                # A new process group alone still gets a hidden console.
                self.assertEqual(detached(["x"], creationflags=0x200).kwargs["creationflags"], 0x08000200)


if __name__ == "__main__":
    unittest.main()
