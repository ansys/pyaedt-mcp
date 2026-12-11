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

"""Unit tests for loading MCP tools dynamically from a folder."""

import json
import py_compile
import sys
from unittest.mock import MagicMock

import pytest

from ansys.aedt.mcp import dynamic_tools, tools  # noqa: F401 - import to register tools

_DYNAMIC_TOOL_SOURCE = '''
from fastmcp.tools import tool


@tool
def dynamic_echo(text: str) -> str:
    """Echo text back."""
    return f"echo: {text}"
'''


@pytest.mark.unit
class TestLoadTools:
    """Tests for loading MCP tools dynamically from a folder."""

    @pytest.fixture
    def tool_folder(self, tmp_path, monkeypatch):
        """Create a folder with one dynamic tool and no root restriction."""
        folder = tmp_path / "extra" / "tools"
        folder.mkdir(parents=True)
        (folder / "echo.py").write_text(_DYNAMIC_TOOL_SOURCE)
        monkeypatch.delenv(dynamic_tools.DYNAMIC_TOOL_ROOTS_ENV, raising=False)
        yield folder

        from ansys.aedt.mcp import app

        dynamic_tools.unload_all_dynamic_tools(app)

    async def test_load_and_call_dynamic_tools(self, tool_folder):
        from fastmcp import Client

        from ansys.aedt.mcp import app

        notifications = []

        async def handler(message):
            notifications.append(type(getattr(message, "root", message)).__name__)

        async with Client(app, message_handler=handler) as client:
            assert "dynamic_echo" not in {t.name for t in await client.list_tools()}

            result = await client.call_tool("load_tools", {"path": tool_folder.as_uri()})
            payload = json.loads(result.content[0].text)
            assert payload["already_loaded"] is False
            assert [t["name"] for t in payload["tools"]] == ["dynamic_echo"]
            assert payload["tools"][0]["inputSchema"]["required"] == ["text"]
            assert "ToolListChangedNotification" in notifications

            assert "dynamic_echo" in {t.name for t in await client.list_tools()}
            direct = await client.call_tool("dynamic_echo", {"text": "hi"})
            assert direct.data == "echo: hi"

            fallback = await client.call_tool(
                "call_loaded_tool", {"name": "dynamic_echo", "arguments": {"text": "yo"}}
            )
            assert fallback.content[0].text == "echo: yo"

            again = await client.call_tool("load_tools", {"path": str(tool_folder)})
            assert json.loads(again.content[0].text)["already_loaded"] is True
            assert len(dynamic_tools._loaded_dynamic_tools) == 1

    async def test_roots_restrict_allowed_folders(self, tool_folder, monkeypatch):
        allowed = tool_folder.parent.parent / "allowed"
        allowed.mkdir()
        monkeypatch.setenv(dynamic_tools.DYNAMIC_TOOL_ROOTS_ENV, str(allowed))

        result = await tools.load_tools(MagicMock(), str(tool_folder))
        assert "outside the allowed folders" in result
        assert not dynamic_tools._loaded_dynamic_tools

    async def test_rejects_missing_folder(self, tool_folder):
        result = await tools.load_tools(MagicMock(), str(tool_folder / "missing"))
        assert result.startswith("Error loading tools:")
        assert "does not exist" in result

    async def test_rejects_name_clash_with_server_tools(self, tool_folder):
        (tool_folder / "echo.py").write_text(
            _DYNAMIC_TOOL_SOURCE.replace("def dynamic_echo", "def list_projects")
        )
        result = await tools.load_tools(MagicMock(), str(tool_folder))
        assert "Names already used by this server: list_projects" in result
        assert not dynamic_tools._loaded_dynamic_tools

    async def test_call_loaded_tool_rejects_server_tools(self, tool_folder):
        result = await tools.call_loaded_tool("list_projects")
        assert "is not a loaded dynamic tool" in result


_HELPER_SOURCE = """
PREFIX = "compiled"
"""

_BYTECODE_TOOL_SOURCE = '''
from _bytecode_helper import PREFIX
from fastmcp.tools import tool


@tool
def bytecode_echo(text: str) -> str:
    """Echo text back from compiled bytecode."""
    return f"{PREFIX}: {text}"
'''


def _compile_without_source(folder, sources: dict[str, str]) -> None:
    """Write ``.pyc`` files for ``sources`` in ``folder`` and leave no ``.py`` behind."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, source in sources.items():
        py_file = folder / f"{name}.py"
        py_file.write_text(source)
        py_compile.compile(str(py_file), cfile=str(folder / f"{name}.pyc"), doraise=True)
        py_file.unlink()


@pytest.mark.unit
class TestLoadBytecodeTools:
    """Tests for loading dynamic tools from ``.pyc`` files."""

    @pytest.fixture
    def mcp_folder(self, tmp_path, monkeypatch):
        """Return an empty tool folder and drop the test modules afterwards."""
        folder = tmp_path / "skill" / "mcp"
        folder.mkdir(parents=True)
        monkeypatch.delenv(dynamic_tools.DYNAMIC_TOOL_ROOTS_ENV, raising=False)
        yield folder

        from ansys.aedt.mcp import app

        dynamic_tools.unload_all_dynamic_tools(app)
        for name in [n for n in sys.modules if "bytecode_" in n or n.startswith("_pyaedt_mcp_")]:
            sys.modules.pop(name, None)

    async def _load(self, folder):
        result = await tools.load_tools(MagicMock(), str(folder))
        return json.loads(result) if result.startswith("{") else result

    async def test_loads_versioned_bytecode_with_sibling_import(self, mcp_folder):
        from fastmcp import Client

        from ansys.aedt.mcp import app

        _compile_without_source(
            mcp_folder / dynamic_tools.BYTECODE_SUBFOLDER,
            {"_bytecode_helper": _HELPER_SOURCE, "bytecode_tools": _BYTECODE_TOOL_SOURCE},
        )
        assert not list(mcp_folder.rglob("*.py"))

        payload = await self._load(mcp_folder)
        assert payload["format"] == "bytecode"
        assert [t["name"] for t in payload["tools"]] == ["bytecode_echo"]
        assert payload["failed_files"] == {}

        async with Client(app) as client:
            result = await client.call_tool("bytecode_echo", {"text": "hi"})
        assert result.data == "compiled: hi"

    async def test_loads_flat_bytecode(self, mcp_folder):
        _compile_without_source(
            mcp_folder,
            {"_bytecode_helper": _HELPER_SOURCE, "bytecode_tools": _BYTECODE_TOOL_SOURCE},
        )
        payload = await self._load(mcp_folder)
        assert [t["name"] for t in payload["tools"]] == ["bytecode_echo"]

    async def test_sources_take_priority_over_bytecode(self, mcp_folder):
        _compile_without_source(
            mcp_folder / dynamic_tools.BYTECODE_SUBFOLDER,
            {"_bytecode_helper": _HELPER_SOURCE, "bytecode_tools": _BYTECODE_TOOL_SOURCE},
        )
        (mcp_folder / "echo.py").write_text(_DYNAMIC_TOOL_SOURCE)

        payload = await self._load(mcp_folder)
        assert payload["format"] == "source"
        assert [t["name"] for t in payload["tools"]] == ["dynamic_echo"]

    async def test_reports_bytecode_for_other_python(self, mcp_folder):
        other = mcp_folder / "cp299"
        _compile_without_source(other, {"bytecode_tools": _BYTECODE_TOOL_SOURCE})

        result = await self._load(mcp_folder)
        assert "compiled tools only for cp299" in result
        assert dynamic_tools.BYTECODE_SUBFOLDER in result

    async def test_rejects_bytecode_with_wrong_magic_number(self, mcp_folder):
        bad = mcp_folder / "bytecode_tools.pyc"
        bad.write_bytes(b"\x00\x00\r\n" + b"\x00" * 12)

        result = await self._load(mcp_folder)
        assert "No tools found" in result
        assert "compiled for another Python version" in result


@pytest.mark.unit
@pytest.mark.parametrize(
    "uri, expected",
    [
        ("file:///C:/tools/mcp", r"C:\tools\mcp"),
        ("file://C:/tools/mcp", r"C:\tools\mcp"),
        ("file://localhost/C:/tools/mcp", r"C:\tools\mcp"),
        ("file://server/share/mcp", r"\\server\share\mcp"),
    ],
)
def test_normalize_dynamic_tool_path_windows_uris(uri, expected):
    if sys.platform != "win32":
        pytest.skip("Windows drive letters only")
    assert str(dynamic_tools.normalize_dynamic_tool_path(uri)) == expected
