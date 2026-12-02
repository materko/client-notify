"""
- This file lists the notification modules of the app.
- A new module is a package in this directory with a class Module (subclass of core.Module).
- Add the new module to MODULES. The key of the module is the name in the config.
"""

from . import odpad

MODULES = {m.key: m for m in (odpad.Module(),)}
