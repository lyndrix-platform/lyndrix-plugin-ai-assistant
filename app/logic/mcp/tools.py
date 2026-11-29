"""Tool model of the MCP server: what a tool is, how its arguments are checked.

Tools are thin, declarative views on existing API routes (see ``catalog.py``).
A read tool is one ``GET``; a write tool is one mutation that always carries a
``dry_run`` argument defaulting to ``true``.
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any, Callable, Mapping, Optional, Sequence

from .backend import LyndrixApi, api_path

GROUP_READ = "read"
GROUP_WRITE = "write"
GROUPS = (GROUP_READ, GROUP_WRITE)

_JSON_TYPES: dict[str, tuple[type, ...]] = {"string": (str,), "integer": (int,), "boolean": (bool,)}
_PLACEHOLDER = re.compile(r"{(\w+)}")


class ArgumentError(ValueError):
    """The arguments of a ``tools/call`` do not match the tool's input schema."""


def validate_arguments(schema: Mapping[str, Any], arguments: Any) -> dict[str, Any]:
    """``arguments`` checked against ``schema``, with the schema defaults filled in.

    Covers exactly the JSON Schema subset the catalog uses (flat object;
    string / integer / boolean; enum, pattern, length and range limits), so the
    plugin needs no schema library. Unknown arguments are refused, not ignored:
    a misspelt ``dry_run`` must never silently fall back to a default.
    """
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ArgumentError("arguments must be an object")
    properties: Mapping[str, Mapping[str, Any]] = schema.get("properties", {})
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        raise ArgumentError(f"unknown argument(s): {', '.join(unknown)}")
    checked: dict[str, Any] = {}
    for name, spec in properties.items():
        if arguments.get(name) is None:
            if name in schema.get("required", ()):
                raise ArgumentError(f"missing required argument '{name}'")
            if "default" in spec:
                checked[name] = spec["default"]
            continue
        checked[name] = _check_value(name, spec, arguments[name])
    return checked


def _check_value(name: str, spec: Mapping[str, Any], value: Any) -> Any:
    kind = spec.get("type", "string")
    # bool is an int in Python — an integer argument must not accept true/false.
    if not isinstance(value, _JSON_TYPES[kind]) or (kind == "integer" and isinstance(value, bool)):
        raise ArgumentError(f"'{name}' must be of type {kind}")
    if "enum" in spec and value not in spec["enum"]:
        raise ArgumentError(f"'{name}' must be one of {', '.join(map(str, spec['enum']))}")
    if kind == "integer":
        if "minimum" in spec and value < spec["minimum"]:
            raise ArgumentError(f"'{name}' must be >= {spec['minimum']}")
        if "maximum" in spec and value > spec["maximum"]:
            raise ArgumentError(f"'{name}' must be <= {spec['maximum']}")
    if kind == "string":
        if len(value) < spec.get("minLength", 0):
            raise ArgumentError(f"'{name}' must not be empty")
        if "maxLength" in spec and len(value) > spec["maxLength"]:
            raise ArgumentError(f"'{name}' is longer than {spec['maxLength']} characters")
        if "pattern" in spec and not re.search(spec["pattern"], value):
            raise ArgumentError(f"'{name}' has an invalid format (expected {spec['pattern']})")
    return value


class Tool(ABC):
    """One MCP tool.

    ``permissions`` are the Lyndrix permissions of the API route(s) behind the
    tool. They decide whether the tool is listed for a caller and are checked
    again before a call; the route itself enforces them a third time.
    ``plugin_id`` names the plugin that serves the route — the tool is hidden
    while that plugin is not loaded.
    """

    group: str = GROUP_READ

    def __init__(self, name: str, title: str, description: str, *, permissions: Sequence[str] = (),
                 plugin_id: Optional[str] = None, properties: Optional[Mapping[str, Mapping[str, Any]]] = None,
                 required: Sequence[str] = ()) -> None:
        self.name = name
        self.title = title
        self.description = description
        self.permissions = tuple(permissions)
        self.plugin_id = plugin_id
        self.properties: dict[str, Mapping[str, Any]] = dict(properties or {})
        self.required = tuple(required)

    @property
    def read_only(self) -> bool:
        return self.group == GROUP_READ

    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": self.properties, "required": list(self.required),
                "additionalProperties": False}

    def descriptor(self) -> dict[str, Any]:
        """The entry of this tool in a ``tools/list`` result."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema(),
            "annotations": {"title": self.title, "readOnlyHint": self.read_only,
                            "destructiveHint": not self.read_only, "openWorldHint": False},
        }

    @abstractmethod
    async def run(self, args: dict[str, Any], api: LyndrixApi) -> Any:
        """Execute with validated ``args``; the return value becomes the result text."""


Shape = Callable[[Any, dict[str, Any]], Any]


class ApiGetTool(Tool):
    """A read tool backed by exactly one ``GET`` route.

    ``path`` may contain ``{argument}`` placeholders; ``query`` lists the
    arguments passed on as query parameters under the same name. ``shape``
    trims the answer to what an agent needs (the routes serve UIs, too)."""

    def __init__(self, name: str, title: str, description: str, *, path: str, query: Sequence[str] = (),
                 ok: Sequence[int] = (200,), shape: Optional[Shape] = None, **kwargs: Any) -> None:
        super().__init__(name, title, description, **kwargs)
        self.path = path
        self.query = tuple(query)
        self.ok = tuple(ok)
        self.shape = shape

    def _path(self, args: dict[str, Any]) -> str:
        return api_path(self.path, **{key: args[key] for key in _PLACEHOLDER.findall(self.path)})

    async def run(self, args: dict[str, Any], api: LyndrixApi) -> Any:
        params = {key: args[key] for key in self.query if args.get(key) is not None}
        data = await api.call("GET", self._path(args), params=params, ok=self.ok)
        return self.shape(data, args) if self.shape else data


class WriteTool(Tool):
    """A mutation. Every write tool has ``dry_run`` and it defaults to ``true``:
    changing something needs an explicit ``"dry_run": false``.

    ``dry_run_kind`` tells the client what a dry run is for this tool:
    ``check`` — the platform runs the real pipeline in check mode (a job is
    queued, nothing is changed on the targets); ``preview`` — nothing is sent,
    the tool answers with the request it would make and the current state.
    """

    group = GROUP_WRITE
    dry_run_kind: str = "preview"

    DRY_RUN_PROPERTY: Mapping[str, Any] = {
        "type": "boolean", "default": True,
        "description": "true (default) = dry run, nothing is changed. Pass false to really do it.",
    }

    def __init__(self, name: str, title: str, description: str, *,
                 properties: Optional[Mapping[str, Mapping[str, Any]]] = None, **kwargs: Any) -> None:
        super().__init__(name, title, description,
                         properties={**(properties or {}), "dry_run": self.DRY_RUN_PROPERTY}, **kwargs)

    async def run(self, args: dict[str, Any], api: LyndrixApi) -> Any:
        dry_run = bool(args.get("dry_run", True))
        result = await self.perform(args, api, dry_run=dry_run)
        return {"dry_run": dry_run, "dry_run_kind": self.dry_run_kind, "result": result}

    @abstractmethod
    async def perform(self, args: dict[str, Any], api: LyndrixApi, *, dry_run: bool) -> Any:
        """Do it — or, with ``dry_run``, only show what would happen."""
