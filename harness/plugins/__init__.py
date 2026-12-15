"""Plugins: implementations of the core seams that talk to a third-party tool.

Each sub-package is one seam (``tracker``, ``codehost`` …); each module in it is one implementation.
:mod:`harness.core.plugins` maps a configured name to the implementation. A plugin may need
third-party CLIs or packages; the core never imports a plugin at module import time, so a missing
plugin dependency only fails when that plugin is selected.
"""
