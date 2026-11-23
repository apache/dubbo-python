# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.

import pkgutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

import dubbo

# Imports the module named on the command line, and fails if a module of dubbo is imported while it is itself still
# being imported, other than a package by the modules within it: such a cycle imports only in some orders. A module
# whose optional dependency is not installed is left out.
_IMPORT_ALONE = """
import builtins, importlib.util, sys

cycles, real_import = [], builtins.__import__


def importing(name):
    module = sys.modules.get(name)
    return module is not None and getattr(getattr(module, "__spec__", None), "_initializing", False)


def checked_import(name, globals=None, locals=None, fromlist=(), level=0):
    importer = (globals or {}).get("__name__", "")
    if importer.startswith("dubbo"):
        package = (globals or {}).get("__package__") or importer
        target = importlib.util.resolve_name("." * level + name, package) if level else name
        parts = target.split(".")
        names = [".".join(parts[:count]) for count in range(1, len(parts) + 1)]
        names += [f"{target}.{item}" for item in fromlist or ()]
        cycles.extend(
            f"{importer} imports {each}, which is still being imported"
            for each in names
            if each.startswith("dubbo") and importing(each) and not (importer + ".").startswith(each + ".")
        )
    return real_import(name, globals, locals, fromlist, level)


builtins.__import__ = checked_import
try:
    __import__(sys.argv[1])
except ModuleNotFoundError as error:
    if not str(error).startswith("install apache-dubbo["):
        raise
sys.exit("; ".join(dict.fromkeys(cycles)) or 0)
"""


@pytest.mark.parametrize(
    "modules",
    [
        "dubbo.extension, dubbo.config, dubbo",
        "dubbo.config_center, dubbo",
        "dubbo.transport.zookeeper, dubbo",
        "dubbo.config, dubbo",
        "dubbo",
    ],
)
def test_packages_import_in_any_order(modules):
    result = subprocess.run([sys.executable, "-c", f"import {modules}"], capture_output=True, text=True, timeout=10)

    assert result.returncode == 0, result.stderr


# Modules that only POSIX systems import, as ngquic has no UDP socket of its own on Windows.
_POSIX_ONLY = frozenset({"dubbo.transport.http.h3.aio.datagram"})
_MODULES = sorted(
    module.name
    for module in pkgutil.walk_packages(dubbo.__path__, "dubbo.")
    if sys.platform != "win32" or module.name not in _POSIX_ONLY
)


@pytest.mark.parametrize("package", sorted({".".join(module.split(".")[:2]) for module in _MODULES}))
def test_each_module_imports_alone_and_none_imports_one_still_being_imported(package):
    modules = [module for module in _MODULES if f"{module}.".startswith(f"{package}.")]

    def import_alone(module: str) -> str:
        result = subprocess.run(
            [sys.executable, "-c", _IMPORT_ALONE, module], capture_output=True, text=True, timeout=60
        )
        return f"{module}: {result.stderr.strip()}" if result.returncode else ""

    with ThreadPoolExecutor(max_workers=8) as pool:
        failures = [failure for failure in pool.map(import_alone, modules) if failure]

    assert failures == []
