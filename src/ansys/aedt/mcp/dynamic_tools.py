# Copyright (C) 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Load MCP tools dynamically from a folder of Python files.

Functions decorated with ``fastmcp.tools.tool`` in the Python files of a folder
are added to the running server on demand, through the ``load_tools`` and
``call_loaded_tool`` tools defined in ``tools.py``.

A folder can hold Python sources (``.py``) or only compiled bytecode
(``.pyc``). Bytecode can sit directly in the folder or in a subfolder named
after the Python version that compiled it, such as ``cp313`` or ``cp314``, so
that one folder can serve several Python versions.
"""

import contextlib
import hashlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
from types import ModuleType
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from fastmcp import FastMCP
from fastmcp.prompts.base import Prompt
from fastmcp.resources.base import Resource
from fastmcp.resources.template import ResourceTemplate
from fastmcp.server.providers import FileSystemProvider
from fastmcp.server.providers.aggregate import AggregateProvider
from fastmcp.server.providers.filesystem_discovery import extract_components
from fastmcp.server.providers.local_provider import LocalProvider
from fastmcp.tools import Tool, ToolResult

#: Environment variable with the folders, separated by ``os.pathsep``, from
#: which dynamic tools may be loaded. When it is not set, any folder is accepted.
DYNAMIC_TOOL_ROOTS_ENV = "PYAEDT_MCP_DYNAMIC_TOOL_ROOTS"

#: Subfolder that holds the bytecode compiled for the running Python, such as ``cp314``.
BYTECODE_SUBFOLDER = f"cp{sys.version_info.major}{sys.version_info.minor}"

# Dynamic tool folders already loaded, keyed by normalized path.
_loaded_dynamic_tools: dict[str, LocalProvider] = {}


class DynamicToolError(Exception):
    """Raised when dynamic tools cannot be loaded or called."""


def dynamic_tool_roots() -> list[Path]:
    """Return the folders under which dynamic tool folders are accepted.

    An empty list means that any folder is accepted.
    """
    value = os.environ.get(DYNAMIC_TOOL_ROOTS_ENV, "")
    return [_absolute_path(Path(item)) for item in value.split(os.pathsep) if item.strip()]


def _absolute_path(path: Path) -> Path:
    """Return ``path`` absolute and normalized, without following links."""
    return Path(os.path.normpath(path.expanduser().absolute()))


def normalize_dynamic_tool_path(path: str) -> Path:
    """Convert a path or ``file://`` URI to an absolute path without resolving links.

    Folders are often reached through junctions or symlinks, so the path is kept
    as the client sees it and is not resolved to its link target.
    """
    if path.lower().startswith("file:"):
        parsed = urlparse(path)
        netloc = parsed.netloc
        url_path = unquote(parsed.path)
        if len(netloc) == 2 and netloc[1] == ":" and netloc[0].isalpha():
            # ``file://C:/folder`` puts the drive letter in the host part.
            path = url2pathname(f"/{netloc}{url_path}")
        else:
            path = url2pathname(url_path)
            if netloc and netloc.lower() != "localhost":
                path = f"\\\\{netloc}{path}"
    return _absolute_path(Path(path))


def check_dynamic_tool_folder(folder: Path) -> None:
    """Raise ``DynamicToolError`` if ``folder`` cannot be loaded."""
    roots = dynamic_tool_roots()
    if roots and not any(folder.is_relative_to(root) and folder != root for root in roots):
        allowed = ", ".join(str(root) for root in roots)
        raise DynamicToolError(f"Folder {folder} is outside the allowed folders: {allowed}.")
    if not folder.is_dir():
        raise DynamicToolError(f"Folder {folder} does not exist.")


def _has_tool_sources(folder: Path) -> bool:
    """Return whether ``folder`` holds Python source files, as ``FileSystemProvider`` reads them."""
    return any(path.name != "__init__.py" for path in folder.rglob("*.py"))


def _bytecode_files(folder: Path) -> list[Path]:
    """Return the bytecode files directly inside ``folder``, sorted by name."""
    return sorted(path for path in folder.glob("*.pyc") if path.is_file())


def _bytecode_folder(folder: Path) -> Path:
    """Return the folder that holds the bytecode for the running Python.

    Raises
    ------
    DynamicToolError
        If there is no bytecode, or if it was compiled for another Python version.
    """
    versioned = folder / BYTECODE_SUBFOLDER
    if _bytecode_files(versioned):
        return versioned

    if _bytecode_files(folder):
        return folder

    others = sorted(
        child.name
        for child in folder.iterdir()
        if child.is_dir() and child.name.startswith("cp") and _bytecode_files(child)
    )
    if others:
        raise DynamicToolError(
            f"Folder {folder} has compiled tools only for {', '.join(others)}, but this server "
            f"runs Python {sys.version_info.major}.{sys.version_info.minor} and needs "
            f"{BYTECODE_SUBFOLDER}."
        )
    raise DynamicToolError(f"No tools found in {folder}.")


def _check_bytecode_version(file: Path) -> None:
    """Raise ``DynamicToolError`` if ``file`` was not compiled by the running Python."""
    with file.open("rb") as stream:
        magic = stream.read(len(importlib.util.MAGIC_NUMBER))
    if magic != importlib.util.MAGIC_NUMBER:
        raise DynamicToolError(
            f"{file.name} was compiled for another Python version; this server runs "
            f"Python {sys.version_info.major}.{sys.version_info.minor}."
        )


def _import_bytecode(file: Path) -> ModuleType:
    """Import a ``.pyc`` file as a module, without its source.

    The file folder stays on ``sys.path`` while the module runs, so it can
    import sibling ``.pyc`` modules by name. The bare file name is the module
    name unless another module already uses it, as ``FileSystemProvider`` does.
    """
    stem = file.stem
    existing = sys.modules.get(stem)
    if existing is not None and getattr(existing, "__file__", None) != str(file):
        digest = hashlib.sha1(str(file).encode(), usedforsecurity=False).hexdigest()[:12]
        module_name = f"_pyaedt_mcp_{stem}_{digest}"
    else:
        module_name = stem

    parent = str(file.parent)
    path_added = parent not in sys.path
    if path_added:
        sys.path.insert(0, parent)
    try:
        loader = importlib.machinery.SourcelessFileLoader(module_name, str(file))
        spec = importlib.util.spec_from_file_location(module_name, file, loader=loader)
        if spec is None:
            raise ImportError(f"Cannot load spec for {file}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            loader.exec_module(module)
        except BaseException:
            sys.modules.pop(module_name, None)
            raise
        return module
    finally:
        if path_added:
            with contextlib.suppress(ValueError):
                sys.path.remove(parent)


class BytecodeProvider(LocalProvider):
    """Serve the MCP components defined in a folder of ``.pyc`` files.

    This is the bytecode counterpart of ``FileSystemProvider``, which only reads
    ``.py`` files. Files that fail to import are listed in ``failed_files``.

    Parameters
    ----------
    root : Path
        Folder that holds the ``.pyc`` files compiled for the running Python.
    """

    def __init__(self, root: Path) -> None:
        super().__init__(on_duplicate="replace")
        self.root = root
        self._failed_files: dict[Path, str] = {}
        for file in _bytecode_files(root):
            try:
                _check_bytecode_version(file)
                module = _import_bytecode(file)
            except Exception as exc:
                self._failed_files[file] = f"{type(exc).__name__}: {exc}"
                continue
            for component in extract_components(module):
                try:
                    self._add(component)
                except Exception as exc:
                    self._failed_files[file] = f"{type(exc).__name__}: {exc}"

    def _add(self, component: Any) -> None:
        """Register one component according to its type."""
        if isinstance(component, Tool):
            self.add_tool(component)
        elif isinstance(component, ResourceTemplate):
            self.add_template(component)
        elif isinstance(component, Resource):
            self.add_resource(component)
        elif isinstance(component, Prompt):
            self.add_prompt(component)

    @property
    def failed_files(self) -> dict[Path, str]:
        """Bytecode files that failed to import or register."""
        return dict(self._failed_files)


def _create_provider(folder: Path) -> LocalProvider:
    """Return a provider for ``folder``: its sources when present, else its bytecode."""
    if _has_tool_sources(folder):
        return FileSystemProvider(folder)
    return BytecodeProvider(_bytecode_folder(folder))


async def _describe_tools(provider: LocalProvider) -> list[dict[str, Any]]:
    """Return the MCP definitions of the tools served by ``provider``."""
    definitions = []
    for tool in sorted(await provider.list_tools(), key=lambda item: item.name):
        mcp_tool = tool.to_mcp_tool()
        definitions.append(
            {
                "name": mcp_tool.name,
                "description": mcp_tool.description,
                "inputSchema": mcp_tool.input_schema,
            }
        )
    return definitions


async def load_dynamic_tools(app: FastMCP, path: str) -> tuple[dict[str, Any], bool]:
    """Add the tools in a dynamic tool folder to ``app``.

    Parameters
    ----------
    app : FastMCP
        Server that receives the tools.
    path : str
        Absolute path or ``file://`` URI of the dynamic tool folder. The folder
        holds ``.py`` files, or only ``.pyc`` files directly or in a subfolder
        named after the Python version, such as ``cp314``.

    Returns
    -------
    tuple[dict, bool]
        Summary with the folder, the tool definitions, and the files that failed
        to load, and whether new tools were added to ``app``.

    Raises
    ------
    DynamicToolError
        If the folder is not allowed, holds no tools, holds bytecode for another
        Python version, or reuses tool names.
    """
    folder = normalize_dynamic_tool_path(path)
    key = os.path.normcase(str(folder))
    provider = _loaded_dynamic_tools.get(key)
    added = False

    if provider is None:
        check_dynamic_tool_folder(folder)

        candidate = _create_provider(folder)
        new_names = {tool.name for tool in await candidate.list_tools()}
        if not new_names:
            failed = getattr(candidate, "failed_files", {}) or {}
            detail = "; ".join(f"{file.name}: {error}" for file, error in failed.items())
            raise DynamicToolError(
                f"No tools found in {folder}." + (f" Files that failed: {detail}" if detail else "")
            )

        # Include tools hidden by tag filters, such as AEDT-only tools before a
        # connection, so a loaded tool never shadows one that is enabled later.
        existing = {tool.name for tool in await AggregateProvider.list_tools(app)}
        clashes = sorted(new_names & existing)
        if clashes:
            raise DynamicToolError(f"Names already used by this server: {', '.join(clashes)}.")

        # Re-check after the awaits so concurrent calls cannot add it twice.
        provider = _loaded_dynamic_tools.get(key)
        if provider is None:
            provider = candidate
            app.add_provider(provider)
            _loaded_dynamic_tools[key] = provider
            added = True

    failed = getattr(provider, "failed_files", {}) or {}
    summary = {
        "folder": str(folder),
        "format": "bytecode" if isinstance(provider, BytecodeProvider) else "source",
        "already_loaded": not added,
        "tools": await _describe_tools(provider),
        "failed_files": {str(file): str(error) for file, error in failed.items()},
    }
    return summary, added


async def loaded_dynamic_tool_names() -> set[str]:
    """Return the names of every tool added through ``load_dynamic_tools``."""
    names: set[str] = set()
    for provider in _loaded_dynamic_tools.values():
        names.update(tool.name for tool in await provider.list_tools())
    return names


async def call_dynamic_tool(app: FastMCP, name: str, arguments: dict[str, Any]) -> ToolResult:
    """Call a tool added through ``load_dynamic_tools``.

    Raises
    ------
    DynamicToolError
        If ``name`` is not a loaded dynamic tool.
    """
    loaded = await loaded_dynamic_tool_names()
    if name not in loaded:
        available = ", ".join(sorted(loaded)) or "none; call load_tools first"
        raise DynamicToolError(f"{name!r} is not a loaded dynamic tool. Loaded tools: {available}.")
    return await app.call_tool(name, arguments)


def unload_all_dynamic_tools(app: FastMCP) -> None:
    """Remove every loaded dynamic tool folder from ``app``."""
    for provider in _loaded_dynamic_tools.values():
        if provider in app.providers:
            app.providers.remove(provider)
    _loaded_dynamic_tools.clear()
